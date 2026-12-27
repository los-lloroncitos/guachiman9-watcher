"""Cola de decisiones de Tito en Upstash Redis (API REST), para que el feedback llegue solo al agente.

Flujo que resuelve este modulo:
  Tito revisa un PR del agente -> le pasa decisiones a Notis -> Notis las encola con
  tools/encolar_decisiones.py -> el servicio de polling del agente (cada 15 min) lee la cola
  y corre lo mismo que `--issue N --decision "..."` -> el vigilante ve el commit nuevo y
  vuelve a pedir revision a Tito.

Por que Upstash por HTTPS: la Mac mini no abre puertos ni necesita un servidor propio;
alcanza con salir a internet con urllib (solo biblioteca estandar).

Claves en Redis:
  g9:decisiones:<issue>   lista de entradas JSON {issue, pr, sha_revisado, decisiones[], autor, creado}
  g9:decisiones:indice    conjunto con los issues que tienen (o tuvieron) entradas pendientes
  g9:rondas:<pr>          contador de rondas automaticas ya corridas para ese PR
  g9:descartes            lista con las entradas descartadas y el motivo (registro de descartes)
"""
from __future__ import annotations

import datetime as dt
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
CLAVE_DESCARTES = "g9:descartes"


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


# ---------------------------------------------------------------- Procesar una entrada

def procesar_entrada(cfg: Config, cliente, entrada: dict, lock) -> str:
    """Decide que hacer con UNA entrada. Devuelve 'corrida', 'descartada', 'tope' o 'pendiente'."""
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

    tope = int(getattr(cfg, "max_rondas_auto", 3))
    hechas = rondas_corridas(cliente, pr)
    if hechas >= tope:
        log(cfg, f"cola: {etiqueta}: ya hubo {hechas} rondas automaticas (tope {tope}); "
                 f"NO corro otra, pongo '{LABEL_FAIL}' en el issue y espero a una persona")
        github.set_labels(cfg, n, [LABEL_FAIL], [], dry_run=False)
        registrar_descarte(cfg, cliente, entrada, f"tope de {tope} rondas automaticas alcanzado")
        return "tope"

    # Reservamos la ronda ANTES de correr: si el contenedor se corta a mitad, igual cuenta
    # y el tope sigue protegiendo contra loops infinitos.
    ronda = int(cliente.comando("INCR", f"{PREFIJO_RONDAS}{pr}") or (hechas + 1))
    log(cfg, f"cola: {etiqueta}: aplico {len(decisiones)} decision(es) de {entrada.get('autor') or 'tito'} "
             f"(ronda automatica {ronda} de {tope})")
    if lock is not None:
        lock.anotar_issue(n)

    # El reporte de la corrida lee esto para contar que vino de la cola y que ronda es.
    cfg.origen_corrida = {"origen": "cola", "pr": pr, "sha_revisado": sha, "ronda": ronda, "tope": tope,
                          "autor": entrada.get("autor") or "tito"}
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

    if not termino:
        log(cfg, f"cola: {etiqueta}: la corrida no llego a ejecutarse; la entrada queda en la cola")
        return "pendiente"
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
    for entrada in entradas:
        try:
            resultado = procesar_entrada(cfg, cliente, entrada, lock)
        except Interrupted:
            raise
        except ErrorCola as e:
            log(cfg, f"cola: error de Upstash procesando una entrada ({e}); la dejo para el proximo ciclo")
            return False
        if resultado == "corrida":
            return True
    return False
