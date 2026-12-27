"""Cola de decisiones de Tito en Upstash Redis (API REST), para que el feedback llegue solo al agente.

Flujo que resuelve este modulo:
  Tito revisa un PR del agente -> le pasa decisiones a Notis -> Notis las encola con
  tools/encolar_decisiones.py -> el servicio de polling del agente (cada 15 min) lee la cola
  y corre lo mismo que `--issue N --decision "..."` -> el vigilante ve el commit nuevo y
  vuelve a pedir revision a Tito.

Por que Upstash por HTTPS: la Mac mini no abre puertos ni necesita un servidor propio;
alcanza con salir a internet con urllib (solo biblioteca estandar).

Claves en Redis:
  g9:decisiones:<issue>   lista de entradas JSON {issue, pr, sha_revisado, decisiones[], autor, creado,
                          aprobado_samuel?}
  g9:decisiones:indice    conjunto con los issues que tienen (o tuvieron) entradas pendientes
  g9:rondas:<pr>          contador de rondas automaticas ya corridas para ese PR
  g9:rondas_hist:<pr>     lista con cuantas decisiones tuvo cada ronda automatica de ese PR
                          (JSON {ronda, decisiones, sha_revisado, creado}); sirve para medir progreso
  g9:descartes            lista con las entradas descartadas y el motivo (registro de descartes)
  g9:sincambios:<pr>      (r13.2) JSON {huella, veces}: cuantas corridas seguidas de la MISMA entrada
                          terminaron sin que Aider editara ningun archivo

Topes de rondas (r12), por numero de ronda N que le tocaria a la entrada:
  N <= blando (3)              corre sola
  blando < N <= duro (6)       corre sola solo si hay progreso (menos decisiones que la ronda anterior)
                               o si Samuel la aprobo (aprobado_samuel=true); si no, queda PAUSADA
  N > duro (6)                 agente:fallo y la entrada se descarta
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import urllib.error
import urllib.request

from . import candado, checkpoints, config, etapas, github
from .checkpoints import Interrupted
from .config import AgentError, Config, LABEL_FAIL, log, now_local, redact

PREFIJO_COLA = "g9:decisiones:"
CLAVE_INDICE = "g9:decisiones:indice"
PREFIJO_RONDAS = "g9:rondas:"
PREFIJO_HISTORIAL = "g9:rondas_hist:"
CLAVE_DESCARTES = "g9:descartes"
PREFIJO_SIN_CAMBIOS = "g9:sincambios:"
# r13.2: tras esta cantidad de corridas seguidas sin cambios para la misma entrada, se pausa.
MAX_CORRIDAS_SIN_CAMBIOS = 2

# Resultados posibles de decidir_ronda (ver esa funcion).
AUTO = "auto"                    # dentro del tope blando
AUTO_PROGRESO = "auto_progreso"  # pasado el blando, pero Tito pidio menos cosas que la vez anterior
AUTO_APROBADO = "auto_aprobado"  # pasado el blando, sin progreso, pero Samuel dio el OK
PAUSA = "pausa"                  # pasado el blando, sin progreso ni OK: espera a Samuel
TOPE_DURO = "tope_duro"          # pasado el duro: agente:fallo


class ErrorCola(Exception):
    """Fallo hablando con Upstash. Nunca incluye el token en el mensaje."""


# ---------------------------------------------------------------- Cliente REST minimo

class ClienteUpstash:
    """Cliente minimo de la API REST de Upstash: cada comando es un POST con un array JSON.

    Ejemplo: ["LRANGE", "g9:decisiones:185", "0", "-1"] -> {"result": [...]}"""

    def __init__(self, url: str, token: str, timeout: float = 20) -> None:
        self.url = url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def comando(self, *args) -> object:
        datos = json.dumps([str(a) for a in args]).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=datos, method="POST",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                cuerpo = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            # El codigo HTTP alcanza para diagnosticar (401 = token mal, 404 = URL mal).
            raise ErrorCola(f"Upstash respondio HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ErrorCola(f"no pude conectar con Upstash: {redact(str(getattr(e, 'reason', e)))[:200]}") from None
        except ValueError:
            raise ErrorCola("Upstash devolvio una respuesta que no es JSON") from None
        if isinstance(cuerpo, dict) and cuerpo.get("error"):
            raise ErrorCola(f"Upstash devolvio un error: {redact(str(cuerpo['error']))[:200]}")
        return cuerpo.get("result") if isinstance(cuerpo, dict) else None


def cliente_desde_config(cfg: Config) -> ClienteUpstash | None:
    """Devuelve el cliente si hay credenciales; si faltan, la cola queda apagada (sin romper nada)."""
    url = getattr(cfg, "upstash_url", "")
    token = getattr(cfg, "upstash_token", "")
    if not url or not token:
        return None
    return ClienteUpstash(url, token)


# ---------------------------------------------------------------- Lectura de la cola

def leer_entradas(cliente) -> list[dict]:
    """Lee todas las entradas pendientes. Cada entrada guarda su texto crudo (`_crudo`)
    porque para borrarla de la lista Redis necesita exactamente el mismo string."""
    issues = cliente.comando("SMEMBERS", CLAVE_INDICE) or []
    entradas: list[dict] = []
    for issue in sorted(issues, key=lambda x: int(x) if str(x).isdigit() else 0):
        clave = f"{PREFIJO_COLA}{issue}"
        for crudo in cliente.comando("LRANGE", clave, "0", "-1") or []:
            try:
                dato = json.loads(crudo)
                if not isinstance(dato, dict):
                    raise ValueError("no es un objeto")
            except (TypeError, ValueError):
                dato = {"_invalida": True}
            dato["_crudo"] = crudo
            dato["_clave"] = clave
            dato.setdefault("issue", int(issue) if str(issue).isdigit() else issue)
            entradas.append(dato)
    # Orden de llegada: primero lo mas viejo.
    entradas.sort(key=lambda e: str(e.get("creado") or ""))
    return entradas


def quitar_entrada(cliente, entrada: dict) -> None:
    """Saca UNA copia de la entrada de su lista (LREM con count=1)."""
    cliente.comando("LREM", entrada["_clave"], "1", entrada["_crudo"])


def registrar_descarte(cfg: Config, cliente, entrada: dict, motivo: str) -> None:
    """Deja la entrada descartada en el registro de descartes (Redis y archivo local) y la saca de la cola."""
    limpia = {k: v for k, v in entrada.items() if not k.startswith("_")}
    registro = {"descartado": now_local(cfg).isoformat(timespec="seconds"), "motivo": motivo, "entrada": limpia}
    texto = json.dumps(registro, ensure_ascii=False)
    try:
        cliente.comando("RPUSH", CLAVE_DESCARTES, texto)
    except ErrorCola as e:
        log(cfg, f"cola: no pude anotar el descarte en Redis ({e}); queda en el archivo local")
    try:
        os.makedirs(cfg.agent_dir, exist_ok=True)
        with open(os.path.join(cfg.agent_dir, "cola_descartes.jsonl"), "a", encoding="utf-8") as f:
            f.write(texto + "\n")
    except OSError as e:
        log(cfg, f"cola: no pude escribir el registro local de descartes: {e}")
    quitar_entrada(cliente, entrada)


# ---------------------------------------------------------------- Validaciones

def mismo_sha(revisado: str, actual: str) -> bool:
    """Compara SHAs aunque uno venga abreviado (Tito suele mandar 7 caracteres)."""
    a, b = (revisado or "").strip().lower(), (actual or "").strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def estado_pr(cfg: Config, pr: int) -> dict | None:
    """Estado y SHA del head actual del PR. None si no se pudo consultar."""
    try:
        return github.gh_json(["pr", "view", str(pr), "-R", cfg.repo, "--json", "state,headRefOid,number"])
    except AgentError as e:
        log(cfg, f"cola: no pude consultar el PR #{pr}: {e.reason}")
        return None


def rondas_corridas(cliente, pr: int) -> int:
    valor = cliente.comando("GET", f"{PREFIJO_RONDAS}{pr}")
    try:
        return int(valor or 0)
    except (TypeError, ValueError):
        return 0


def marcar_reemplazadas(entradas: list[dict]) -> None:
    """Si hay varias entradas para el mismo issue, solo vale la mas nueva: las anteriores
    son feedback viejo que Tito ya reemplazo con una revision posterior."""
    ultima_por_issue: dict = {}
    for e in entradas:
        if not e.get("_invalida"):
            ultima_por_issue[e.get("issue")] = e  # la lista viene ordenada por fecha
    for e in entradas:
        if not e.get("_invalida") and ultima_por_issue.get(e.get("issue")) is not e:
            e["_vieja"] = True


# ---------------------------------------------------------------- Topes de rondas (blando y duro)

def topes_de_rondas(cfg: Config) -> tuple[int, int]:
    """Devuelve (tope blando, tope duro). Si la config es vieja y solo tiene max_rondas_auto, ese es el blando."""
    blando = int(getattr(cfg, "rondas_blando", getattr(cfg, "max_rondas_auto", 3)))
    duro = int(getattr(cfg, "rondas_duro", 6))
    return blando, max(duro, blando)


def leer_historial(cliente, pr: int) -> list[dict]:
    """Historial de rondas automaticas del PR: una entrada por ronda, con cuantas decisiones tuvo."""
    historial: list[dict] = []
    for crudo in cliente.comando("LRANGE", f"{PREFIJO_HISTORIAL}{pr}", "0", "-1") or []:
        try:
            dato = json.loads(crudo)
        except (TypeError, ValueError):
            continue
        if isinstance(dato, dict):
            historial.append(dato)
    return historial


def anotar_historial(cliente, pr: int, ronda: int, entrada: dict, cantidad: int) -> None:
    """Guarda cuantas decisiones tuvo esta ronda, para comparar con la proxima y ver si hubo progreso."""
    dato = {"ronda": ronda, "decisiones": cantidad,
            "sha_revisado": str(entrada.get("sha_revisado") or ""), "creado": str(entrada.get("creado") or "")}
    cliente.comando("RPUSH", f"{PREFIJO_HISTORIAL}{pr}", json.dumps(dato, ensure_ascii=False))


def decisiones_ronda_anterior(historial: list[dict], entrada: dict) -> int | None:
    """Cuantas decisiones tuvo la ronda anterior del PR. None si no hay historial (por ejemplo,
    rondas corridas antes de r12): sin dato no podemos afirmar que hubo progreso.

    Si la ultima ronda anotada es esta misma entrada (se corto a mitad y se retoma), la salteamos:
    comparar una entrada consigo misma nunca mostraria progreso."""
    creado = str(entrada.get("creado") or "")
    sha = str(entrada.get("sha_revisado") or "")
    previas = [h for h in historial
               if not (creado and str(h.get("creado") or "") == creado
                       and mismo_sha(str(h.get("sha_revisado") or ""), sha))]
    if not previas:
        return None
    try:
        return int(previas[-1].get("decisiones"))
    except (TypeError, ValueError):
        return None


def aprobado_por_samuel(entrada: dict) -> bool:
    """True si la entrada trae el OK explicito de Samuel (flag --aprobado-samuel al encolar)."""
    valor = entrada.get("aprobado_samuel")
    if isinstance(valor, str):
        return valor.strip().lower() in ("true", "1", "si", "sí")
    return bool(valor)


def decidir_ronda(ronda: int, blando: int, duro: int, cantidad: int,
                  anterior: int | None, aprobado: bool) -> str:
    """Regla de los dos topes, sin efectos secundarios (facil de probar y de explicar en clase).

    ronda     numero de ronda que le tocaria a esta entrada (rondas ya corridas + 1)
    cantidad  cuantas decisiones trae esta entrada
    anterior  cuantas decisiones tuvo la ronda anterior (None si no se sabe)
    aprobado  si Samuel dio el OK explicito para pasar el tope blando
    """
    if ronda > duro:
        return TOPE_DURO
    if ronda <= blando:
        return AUTO
    # Entre el blando y el duro solo seguimos solos si hay una razon: progreso o OK de Samuel.
    if aprobado:
        return AUTO_APROBADO
    if anterior is not None and cantidad < anterior:
        return AUTO_PROGRESO
    return PAUSA


def huella_entrada(entrada: dict) -> str:
    """Identificador estable de una entrada (hash de su texto crudo), para avisar la pausa una sola vez."""
    return hashlib.sha256(str(entrada.get("_crudo") or "").encode("utf-8")).hexdigest()[:16]


def _archivo_pausas_avisadas(cfg: Config) -> str:
    return os.path.join(cfg.agent_dir, "cola_pausas_avisadas.json")


def pausa_ya_avisada(cfg: Config, huella: str) -> bool:
    try:
        with open(_archivo_pausas_avisadas(cfg), encoding="utf-8") as f:
            return huella in (json.load(f) or [])
    except (OSError, ValueError):
        return False


def anotar_pausa(cfg: Config, entrada: dict, huella: str, ronda: int, blando: int, duro: int,
                 cantidad: int, anterior: int | None) -> None:
    """Deja la pausa registrada: en un reporte Markdown en data/agent/runs/ y en la lista de avisadas.

    Por que un reporte: la pausa no corre nada, asi que no hay reporte de corrida; este archivo
    cumple ese papel y Samuel (o Notis) puede ver que entrada espera su OK."""
    n, pr = entrada.get("issue"), entrada.get("pr")
    cuando = now_local(cfg)
    anterior_txt = "sin dato (rondas anteriores a r12)" if anterior is None else str(anterior)
    decisiones = [str(d) for d in (entrada.get("decisiones") or [])]
    lineas = [
        f"# Pausa de la cola de decisiones — Issue #{n} / PR #{pr}",
        "",
        f"- **Cuándo:** {cuando.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"- **Ronda que le tocaría:** {ronda} (tope blando {blando}, tope duro {duro})",
        f"- **SHA revisado:** `{str(entrada.get('sha_revisado') or '')[:7]}`",
        f"- **Decisiones de esta entrada:** {cantidad} (ronda anterior: {anterior_txt})",
        "- **Motivo:** pausado: ronda " + str(ronda) + " supera el tope blando sin progreso; espera OK de Samuel",
        "- **Qué hacer:** si Samuel está de acuerdo, volver a encolar estas decisiones con `--aprobado-samuel`.",
        "",
        "## Decisiones en espera",
        "",
    ] + [f"{i}. {d}" for i, d in enumerate(decisiones, 1)] + [""]
    try:
        os.makedirs(cfg.runs_dir, exist_ok=True)
        nombre = f"pausa-cola-issue-{n}-pr-{pr}-ronda-{ronda}-{cuando.strftime('%Y%m%d-%H%M%S')}.md"
        with open(os.path.join(cfg.runs_dir, nombre), "w", encoding="utf-8") as f:
            f.write("\n".join(lineas))
    except OSError as e:
        log(cfg, f"cola: no pude escribir el reporte de la pausa: {e}")
    try:
        os.makedirs(cfg.agent_dir, exist_ok=True)
        try:
            with open(_archivo_pausas_avisadas(cfg), encoding="utf-8") as f:
                avisadas = list(json.load(f) or [])
        except (OSError, ValueError):
            avisadas = []
        avisadas.append(huella)
        with open(_archivo_pausas_avisadas(cfg), "w", encoding="utf-8") as f:
            json.dump(avisadas[-200:], f)  # solo guardamos las ultimas: alcanza para no repetir avisos
    except OSError as e:
        log(cfg, f"cola: no pude anotar la pausa avisada: {e}")


# ---------------------------------------------------------------- Rondas sin cambios (r13.2)

def leer_sin_cambios(cliente, pr: int) -> dict:
    """Cuantas corridas seguidas sin cambios lleva la entrada anotada para este PR."""
    crudo = cliente.comando("GET", f"{PREFIJO_SIN_CAMBIOS}{pr}")
    try:
        dato = json.loads(crudo) if crudo else {}
    except (TypeError, ValueError):
        dato = {}
    return dato if isinstance(dato, dict) else {}


def corridas_sin_cambios(cliente, pr: int, huella: str) -> int:
    """Corridas seguidas sin cambios de ESTA entrada. Si la anotada es otra entrada, cuenta 0."""
    dato = leer_sin_cambios(cliente, pr)
    if dato.get("huella") != huella:
        return 0
    try:
        return int(dato.get("veces") or 0)
    except (TypeError, ValueError):
        return 0


def anotar_sin_cambios(cliente, pr: int, huella: str, veces: int) -> None:
    cliente.comando("SET", f"{PREFIJO_SIN_CAMBIOS}{pr}", json.dumps({"huella": huella, "veces": veces}))


def borrar_sin_cambios(cliente, pr: int) -> None:
    cliente.comando("DEL", f"{PREFIJO_SIN_CAMBIOS}{pr}")


def devolver_ronda(cliente, pr: int, ronda: int) -> None:
    """Deshace la reserva de la ronda: la corrida no aplico nada, asi que no debe contar.

    Por que: la ronda se reserva con INCR ANTES de correr. Si Aider no edito nada, gastarla
    acercaria el PR al tope sin haber avanzado (en #295 se gasto asi la ronda 1)."""
    cliente.comando("DECR", f"{PREFIJO_RONDAS}{pr}")
    # Sacamos tambien la anotacion del historial de esa ronda, para no falsear la medida de progreso.
    hist = cliente.comando("LRANGE", f"{PREFIJO_HISTORIAL}{pr}", "0", "-1") or []
    if hist:
        try:
            ultimo = json.loads(hist[-1])
        except (TypeError, ValueError):
            ultimo = {}
        if isinstance(ultimo, dict) and ultimo.get("ronda") == ronda:
            cliente.comando("RPOP", f"{PREFIJO_HISTORIAL}{pr}")


def anotar_pausa_sin_cambios(cfg: Config, entrada: dict, huella: str, veces: int) -> None:
    """Reporte Markdown de la pausa por corridas sin cambios, con el mismo formato que la pausa del tope blando."""
    n, pr = entrada.get("issue"), entrada.get("pr")
    cuando = now_local(cfg)
    autor = entrada.get("autor") or "tito"
    decisiones = [str(d) for d in (entrada.get("decisiones") or [])]
    lineas = [
        f"# Pausa de la cola de decisiones — Issue #{n} / PR #{pr}",
        "",
        f"- **Cuándo:** {cuando.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"- **Autor de las decisiones:** {autor}",
        f"- **SHA revisado:** `{str(entrada.get('sha_revisado') or '')[:7]}`",
        f"- **Corridas seguidas sin cambios:** {veces}",
        "- **Motivo:** pausado: Aider no modificó ningún archivo (ni al reintentar pidiendo bloques "
        "SEARCH/REPLACE) en " + str(veces) + " corridas seguidas. La ronda no se contó y el PR no se tocó.",
        "- **Qué hacer:** revisar el log de Aider de esas corridas. Para reintentar, volver a encolar estas "
        "decisiones (la entrada nueva reemplaza a esta y arranca la cuenta de cero).",
        "",
        "## Decisiones en espera",
        "",
    ] + [f"{i}. {d}" for i, d in enumerate(decisiones, 1)] + [""]
    try:
        os.makedirs(cfg.runs_dir, exist_ok=True)
        nombre = f"pausa-cola-issue-{n}-pr-{pr}-sin-cambios-{cuando.strftime('%Y%m%d-%H%M%S')}.md"
        with open(os.path.join(cfg.runs_dir, nombre), "w", encoding="utf-8") as f:
            f.write("\n".join(lineas))
    except OSError as e:
        log(cfg, f"cola: no pude escribir el reporte de la pausa por falta de cambios: {e}")
    # Misma lista de avisadas que la pausa del tope blando, con un sufijo para no confundirlas.
    try:
        os.makedirs(cfg.agent_dir, exist_ok=True)
        try:
            with open(_archivo_pausas_avisadas(cfg), encoding="utf-8") as f:
                avisadas = list(json.load(f) or [])
        except (OSError, ValueError):
            avisadas = []
        avisadas.append(f"{huella}:sin-cambios")
        with open(_archivo_pausas_avisadas(cfg), "w", encoding="utf-8") as f:
            json.dump(avisadas[-200:], f)
    except OSError as e:
        log(cfg, f"cola: no pude anotar la pausa avisada: {e}")


# ---------------------------------------------------------------- Procesar una entrada

def procesar_entrada(cfg: Config, cliente, entrada: dict, lock) -> str:
    """Decide que hacer con UNA entrada. Devuelve 'corrida', 'descartada', 'tope', 'pausada' o 'pendiente'."""
    if entrada.get("_invalida"):
        log(cfg, f"cola: descarto una entrada ilegible en {entrada['_clave']}")
        registrar_descarte(cfg, cliente, entrada, "entrada ilegible")
        return "descartada"

    n, pr = int(entrada.get("issue") or 0), int(entrada.get("pr") or 0)
    decisiones = [str(d).strip() for d in (entrada.get("decisiones") or []) if str(d).strip()]
    sha = str(entrada.get("sha_revisado") or "")
    etiqueta = f"issue #{n} / PR #{pr} @ {sha or '?'}"

    if entrada.get("_vieja"):
        log(cfg, f"cola: {etiqueta}: hay una entrada mas nueva para el mismo issue; descarto esta (feedback viejo)")
        registrar_descarte(cfg, cliente, entrada, "reemplazada por una entrada mas nueva")
        return "descartada"
    if not n or not pr or not decisiones:
        log(cfg, f"cola: {etiqueta}: entrada incompleta (falta issue, PR o decisiones); la descarto")
        registrar_descarte(cfg, cliente, entrada, "entrada incompleta")
        return "descartada"

    info = estado_pr(cfg, pr)
    if info is None:
        log(cfg, f"cola: {etiqueta}: no pude verificar el PR; la dejo para el proximo ciclo")
        return "pendiente"
    if (info.get("state") or "").upper() != "OPEN":
        log(cfg, f"cola: {etiqueta}: el PR ya no esta abierto ({info.get('state')}); descarto la entrada")
        registrar_descarte(cfg, cliente, entrada, f"PR {info.get('state')}")
        return "descartada"
    head = str(info.get("headRefOid") or "")
    if not mismo_sha(sha, head):
        log(cfg, f"cola: {etiqueta}: el head actual del PR es {head[:7]}, distinto del revisado; "
                 f"descarto la entrada (Tito revisara el commit nuevo)")
        registrar_descarte(cfg, cliente, entrada, f"SHA viejo: head actual {head[:7]}")
        return "descartada"

    blando, duro = topes_de_rondas(cfg)
    hechas = rondas_corridas(cliente, pr)
    proxima = hechas + 1
    anterior = decisiones_ronda_anterior(leer_historial(cliente, pr), entrada)
    decision = decidir_ronda(proxima, blando, duro, len(decisiones), anterior, aprobado_por_samuel(entrada))

    if decision == TOPE_DURO:
        log(cfg, f"cola: {etiqueta}: ya hubo {hechas} rondas automaticas (tope duro {duro}); "
                 f"NO corro otra, pongo '{LABEL_FAIL}' en el issue y espero a una persona")
        github.set_labels(cfg, n, [LABEL_FAIL], [], dry_run=False)
        registrar_descarte(cfg, cliente, entrada, f"tope duro de {duro} rondas automaticas alcanzado")
        return "tope"

    # r13.2: si esta misma entrada ya tuvo MAX_CORRIDAS_SIN_CAMBIOS corridas seguidas sin ediciones,
    # la pausamos igual que la pausa del tope blando: no corre, no falla y avisa una sola vez.
    huella = huella_entrada(entrada)
    vacias = corridas_sin_cambios(cliente, pr, huella)
    if vacias >= MAX_CORRIDAS_SIN_CAMBIOS:
        if not pausa_ya_avisada(cfg, f"{huella}:sin-cambios"):
            log(cfg, f"cola: {etiqueta}: pausado: {vacias} corridas seguidas sin que Aider modificara archivos; "
                     f"la entrada queda en la cola y espera revision (para reintentar, reencolar las decisiones)")
            anotar_pausa_sin_cambios(cfg, entrada, huella, vacias)
        return "pausada"

    if decision == PAUSA:
        # No fallamos ni descartamos: la entrada queda en la cola esperando el OK de Samuel.
        # Avisamos una sola vez por entrada para no llenar el log cada 15 minutos.
        huella = huella_entrada(entrada)
        if not pausa_ya_avisada(cfg, huella):
            anterior_txt = "sin dato" if anterior is None else str(anterior)
            log(cfg, f"cola: {etiqueta}: pausado: ronda {proxima} supera el tope blando sin progreso; "
                     f"espera OK de Samuel (tope blando {blando}, duro {duro}; {len(decisiones)} decision(es), "
                     f"la ronda anterior tuvo {anterior_txt}). Para seguir: reencolar con --aprobado-samuel")
            anotar_pausa(cfg, entrada, huella, proxima, blando, duro, len(decisiones), anterior)
        return "pausada"

    # Reservamos la ronda ANTES de correr: si el contenedor se corta a mitad, igual cuenta
    # y el tope sigue protegiendo contra loops infinitos.
    ronda = int(cliente.comando("INCR", f"{PREFIJO_RONDAS}{pr}") or proxima)
    anotar_historial(cliente, pr, ronda, entrada, len(decisiones))
    motivo_auto = {AUTO: f"dentro del tope blando {blando}",
                   AUTO_PROGRESO: f"supera el tope blando {blando} pero hay progreso: "
                                  f"{len(decisiones)} decision(es) contra {anterior} de la ronda anterior",
                   AUTO_APROBADO: f"supera el tope blando {blando} con OK de Samuel"}[decision]
    log(cfg, f"cola: {etiqueta}: aplico {len(decisiones)} decision(es) de {entrada.get('autor') or 'tito'} "
             f"(ronda automatica {ronda}; tope blando {blando}, duro {duro}; {motivo_auto})")
    if lock is not None:
        lock.anotar_issue(n)

    # El reporte de la corrida lee esto para contar que vino de la cola y que ronda es.
    cfg.origen_corrida = {"origen": "cola", "pr": pr, "sha_revisado": sha, "ronda": ronda, "tope": blando, "duro": duro, "motivo_auto": motivo_auto,
                          "autor": entrada.get("autor") or "tito"}
    cfg.resultado_corrida = ""
    try:
        github.ensure_labels(cfg, False)
        from .pipeline import _procesar_issue_puntual
        termino = _procesar_issue_puntual(cfg, n, decisiones)
    except Interrupted:
        # Corte pedido: la entrada queda en la cola para retomarla despues.
        log(cfg, f"cola: {etiqueta}: corte durante la ronda {ronda}; la entrada queda en la cola")
        raise
    except Exception as e:
        log(cfg, f"cola: {etiqueta}: error inesperado en la ronda {ronda}: {redact(repr(e))[:300]}; "
                 f"la entrada queda en la cola")
        return "pendiente"
    finally:
        cfg.origen_corrida = None

    if getattr(cfg, "resultado_corrida", "") == "decisiones_sin_cambios":
        # Paso 1: la ronda no aplico nada, asi que devolvemos la ronda reservada.
        devolver_ronda(cliente, pr, ronda)
        # Paso 2: contamos esta corrida vacia para esta entrada.
        vacias = corridas_sin_cambios(cliente, pr, huella) + 1
        anotar_sin_cambios(cliente, pr, huella, vacias)
        # Paso 3: la entrada NO sale de la cola; una corrida posterior la reintenta.
        if vacias >= MAX_CORRIDAS_SIN_CAMBIOS:
            log(cfg, f"cola: {etiqueta}: Aider tampoco modifico archivos en la corrida sin cambios numero {vacias}; "
                     f"la ronda {ronda} no cuenta, la entrada queda en la cola y desde ahora queda PAUSADA")
            if not pausa_ya_avisada(cfg, f"{huella}:sin-cambios"):
                anotar_pausa_sin_cambios(cfg, entrada, huella, vacias)
            return "pausada"
        log(cfg, f"cola: {etiqueta}: Aider no modifico ningun archivo (corrida sin cambios {vacias} de "
                 f"{MAX_CORRIDAS_SIN_CAMBIOS}); la ronda {ronda} no cuenta y la entrada queda en la cola para reintentar")
        # "corrida" solo significa que este ciclo ya hizo un trabajo pesado: termina aca y reintenta en el proximo.
        return "corrida"

    if not termino:
        log(cfg, f"cola: {etiqueta}: la corrida no llego a ejecutarse; la entrada queda en la cola")
        return "pendiente"
    if vacias:
        borrar_sin_cambios(cliente, pr)  # la ronda aplico cambios: la cuenta de corridas vacias vuelve a cero
    quitar_entrada(cliente, entrada)
    log(cfg, f"cola: {etiqueta}: ronda {ronda} terminada; saque la entrada de la cola")
    return "corrida"


def procesar_cola(cfg: Config, lock=None, cliente=None) -> bool:
    """Paso del ciclo de polling: atiende la cola de decisiones ANTES de buscar issues nuevos.

    Devuelve True si corrio una ronda (el ciclo termina ahi: un solo trabajo pesado por ciclo)."""
    if cliente is None:
        cliente = cliente_desde_config(cfg)
    if cliente is None:
        log(cfg, "cola de decisiones desactivada: faltan UPSTASH_REDIS_REST_URL o UPSTASH_REDIS_REST_TOKEN")
        return False
    try:
        entradas = leer_entradas(cliente)
    except ErrorCola as e:
        log(cfg, f"cola: no pude leer la cola de decisiones ({e}); sigo con el ciclo normal")
        return False
    if not entradas:
        log(cfg, "cola: no hay decisiones pendientes de Tito")
        return False

    log(cfg, f"cola: hay {len(entradas)} entrada(s) de decisiones pendientes")
    marcar_reemplazadas(entradas)
    pausadas = 0
    for entrada in entradas:
        try:
            resultado = procesar_entrada(cfg, cliente, entrada, lock)
        except Interrupted:
            raise
        except ErrorCola as e:
            log(cfg, f"cola: error de Upstash procesando una entrada ({e}); la dejo para el proximo ciclo")
            return False
        if resultado == "pausada":
            pausadas += 1
        if resultado == "corrida":
            return True
    # Las entradas pausadas no frenan el ciclo: seguimos con los issues nuevos como siempre.
    if pausadas:
        log(cfg, f"cola: {pausadas} entrada(s) pausada(s) esperando OK de Samuel; sigo con el ciclo normal")
    return False
