"""Ajustes r13.4: issue de formato, alcance de archivos de la spec y puerta antes de cada push.

Este modulo junta los controles nuevos del backlog de enero. Cada control es una funcion
corta con su explicacion, para poder leerlo en clase paso a paso.

1. Issue de formato (gofmt): si el issue pide justamente cambiar espacios, NO revertimos
   los cambios que son solo espacios (ver `es_issue_de_formato`).
2. Archivos probables: si la spec del issue tiene una seccion "Archivos probables", el diff
   solo puede tocar esos archivos (y sus `_test.go` vecinos). Lo que quede afuera se revierte.
3. Puerta antes del push: antes de CUALQUIER push se corre `go vet ./...` y `go test` de los
   paquetes tocados, y se revisa el alcance. Si algo falla, no se pushea.
"""
from __future__ import annotations

import os
import re
import unicodedata

from . import config, temporales
from .config import Config, Deadline, log, redact
from .git_ops import archivos_en_rama_raw, git

# ---------------------------------------------------------------- 1. Issue de formato

LABELS_FORMATO = {"agente:formato", "formato"}


def _nombres_de_labels(issue: dict) -> set[str]:
    """Labels del issue en minusculas. gh los devuelve como [{"name": ...}], pero aceptamos strings."""
    nombres = set()
    for lab in issue.get("labels") or []:
        nombre = lab.get("name", "") if isinstance(lab, dict) else str(lab)
        if nombre.strip():
            nombres.add(nombre.strip().lower())
    return nombres


def motivo_issue_de_formato(issue: dict) -> str:
    """Devuelve por que el issue es de formato, o "" si no lo es.

    Se detecta de dos maneras (cualquiera alcanza):
    - por label: `agente:formato` o `formato`;
    - por titulo: empieza con `chore(style)` o contiene `gofmt` (sin importar mayusculas)."""
    labels = _nombres_de_labels(issue)
    encontrados = sorted(labels & LABELS_FORMATO)
    if encontrados:
        return f"tiene el label '{encontrados[0]}'"
    titulo = (issue.get("title") or "").strip()
    bajo = titulo.lower()
    if bajo.startswith("chore(style)"):
        return "el titulo empieza con 'chore(style)'"
    if "gofmt" in bajo:
        return "el titulo contiene 'gofmt'"
    return ""


def es_issue_de_formato(issue: dict) -> bool:
    return bool(motivo_issue_de_formato(issue))


def marcar_issue_de_formato(cfg: Config, issue: dict) -> bool:
    """Anota en cfg si esta corrida es de un issue de formato, para que las limpiezas de espacios lo lean.

    Por que en cfg: las limpiezas (postproceso y diff minimo) reciben solo cfg, no el issue.
    Se vuelve a calcular en cada issue, asi una corrida de formato no afecta a la siguiente."""
    motivo = motivo_issue_de_formato(issue)
    cfg.issue_de_formato = bool(motivo)
    if motivo:
        log(cfg, f"issue #{issue.get('number')}: es un issue de formato ({motivo}); "
                 f"conservo los cambios que son solo espacios o gofmt")
    return bool(motivo)


def conservar_formato(cfg: Config) -> bool:
    return bool(getattr(cfg, "issue_de_formato", False))


# ---------------------------------------------------------------- 2. Archivos probables

def _sin_acentos(texto: str) -> str:
    """'Archivos probables' y 'Archivos probáblés' se comparan igual (sin tildes, en minusculas)."""
    plano = unicodedata.normalize("NFD", texto or "")
    return "".join(c for c in plano if unicodedata.category(c) != "Mn").lower()


TITULO_SECCION = "archivos probables"
ENCABEZADO_MD_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
LINEA_NEGRITA_RE = re.compile(r"^\s*(?:\*\*|__)\s*(.+?)\s*:?\s*(?:\*\*|__)\s*:?\s*(.*)$")
ITEM_LISTA_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
RUTA_RE = re.compile(r"[A-Za-z0-9_.\-/]+")


def _es_titulo_de_seccion(linea: str) -> bool:
    """True si la linea abre OTRA seccion (encabezado markdown o linea en negrita)."""
    return bool(ENCABEZADO_MD_RE.match(linea) or LINEA_NEGRITA_RE.match(linea))


def _titulo_archivos_probables(linea: str) -> tuple[bool, str]:
    """Si la linea es el titulo "Archivos probables", devuelve (True, texto que sigue en la misma linea)."""
    m = ENCABEZADO_MD_RE.match(linea)
    if m:
        titulo = _sin_acentos(m.group(1)).strip(" :*")
        return titulo.startswith(TITULO_SECCION), ""
    m = LINEA_NEGRITA_RE.match(linea)
    if m:
        titulo = _sin_acentos(m.group(1)).strip(" :")
        return titulo.startswith(TITULO_SECCION), m.group(2)
    # Tambien aceptamos "Archivos probables:" como texto simple al principio de la linea.
    plano = _sin_acentos(linea).strip()
    if plano.startswith(TITULO_SECCION + ":"):
        return True, linea.split(":", 1)[1]
    return False, ""


def _normalizar_ruta(ruta: str) -> str:
    ruta = (ruta or "").strip().strip("`'\"(),;:").replace("\\", "/")
    while ruta.startswith("./"):
        ruta = ruta[2:]
    return ruta.lstrip("/")


def _rutas_de_texto(texto: str) -> list[str]:
    """Saca las rutas de un item: primero las que estan entre backticks; si no hay, la primera palabra con pinta de ruta."""
    entre_comillas = re.findall(r"`([^`]+)`", texto or "")
    candidatas = entre_comillas
    if not candidatas:
        # Solo sacamos la negrita con asteriscos: los guiones bajos son parte de nombres como select_car.go.
        limpio = (texto or "").replace("*", "").strip()
        primera = limpio.split()[0] if limpio.split() else ""
        candidatas = [primera] if primera else []
    rutas = []
    for c in candidatas:
        r = _normalizar_ruta(c)
        # Una ruta tiene una barra o una extension; asi no tomamos palabras sueltas como "nuevo".
        if r and RUTA_RE.fullmatch(r) and ("/" in r or "." in r):
            rutas.append(r)
    return rutas


def parsear_archivos_probables(texto: str) -> list[str] | None:
    """Lee la seccion "Archivos probables" de la spec. Devuelve la lista de rutas, o None si no hay seccion.

    Formatos aceptados:
        ## Archivos probables          **Archivos probables**        Archivos probables:
        - `cmd/client/a.go`             - cmd/client/a.go             `a.go`, `b.go`
        * cmd/client/b.go (nuevo)      1. cmd/client/b_test.go
    La seccion termina en la proxima seccion, o tras una linea en blanco que viene despues de la lista."""
    lineas = (texto or "").splitlines()
    for i, linea in enumerate(lineas):
        es_titulo, resto = _titulo_archivos_probables(linea)
        if not es_titulo:
            continue
        rutas: list[str] = []
        if resto.strip():
            rutas += _rutas_de_texto(resto)
        empezo_lista = bool(rutas)
        for siguiente in lineas[i + 1:]:
            if _es_titulo_de_seccion(siguiente):
                break
            if not siguiente.strip():
                if empezo_lista:
                    break
                continue
            m = ITEM_LISTA_RE.match(siguiente)
            if m:
                empezo_lista = True
                rutas += _rutas_de_texto(m.group(1))
                continue
            if empezo_lista and siguiente.startswith((" ", "\t")):
                continue  # continuacion indentada de un item
            if not empezo_lista:
                # Lista sin vinetas: una ruta por linea.
                nuevas = _rutas_de_texto(siguiente)
                if nuevas:
                    rutas += nuevas
                    empezo_lista = True
                    continue
            break
        salida: list[str] = []
        for r in rutas:
            if r not in salida:
                salida.append(r)
        return salida
    return None


def archivos_permitidos_del_issue(issue: dict) -> list[str] | None:
    """Archivos probables de la spec del issue (titulo + cuerpo). None si la spec no tiene la seccion."""
    return parsear_archivos_probables((issue.get("body") or ""))


def _test_vecino_permitido(ruta: str, permitidos: list[str]) -> bool:
    """Un `x_test.go` se permite si la spec lista `x.go` en la misma carpeta (o una carpeta que lo contiene)."""
    if not ruta.endswith("_test.go"):
        return False
    carpeta = os.path.dirname(ruta)
    base = os.path.basename(ruta)[: -len("_test.go")] + ".go"
    for p in permitidos:
        if p.endswith("/"):
            if ruta.startswith(p):
                return True
            continue
        if os.path.dirname(p) == carpeta and os.path.basename(p) in (base, os.path.basename(ruta)):
            return True
        # Si la spec lista la carpeta sin barra final.
        if p and "." not in os.path.basename(p) and ruta.startswith(p.rstrip("/") + "/"):
            return True
    return False


def ruta_permitida(ruta: str, permitidos: list[str]) -> bool:
    ruta = _normalizar_ruta(ruta)
    for p in permitidos:
        if ruta == p:
            return True
        if p.endswith("/") and ruta.startswith(p):
            return True
        if p and "." not in os.path.basename(p) and ruta.startswith(p + "/"):
            return True
    return _test_vecino_permitido(ruta, permitidos)


def archivos_fuera_de_alcance(cfg: Config, issue: dict) -> tuple[list[str] | None, list[str]]:
    """Compara el diff de la rama con "Archivos probables".

    Devuelve (permitidos, fuera). permitidos es None si la spec no tiene la seccion: ahi no se controla."""
    permitidos = archivos_permitidos_del_issue(issue)
    if permitidos is None:
        return None, []
    fuera = []
    for rel in archivos_en_rama_raw(cfg):
        norm = _normalizar_ruta(rel)
        if not norm or os.path.basename(norm).startswith(".aider"):
            continue
        if not ruta_permitida(norm, permitidos) and norm not in fuera:
            fuera.append(norm)
    return permitidos, fuera


def _existia_en_base(cfg: Config, rel: str) -> bool:
    return git(cfg, "cat-file", "-e", f"origin/{cfg.base_branch}:{rel}", check=False).returncode == 0


def revertir_fuera_de_alcance(cfg: Config, fuera: list[str]) -> list[str]:
    """Devuelve a como estaban en la base los archivos fuera de alcance (o los borra si eran nuevos).

    No movemos la rama ni reescribimos commits: si el cambio ya estaba commiteado, el proximo
    commit guarda la reversion como un commit nuevo (el agente nunca hace push forzado)."""
    revertidos = []
    for rel in fuera:
        if _existia_en_base(cfg, rel):
            git(cfg, "checkout", f"origin/{cfg.base_branch}", "--", rel, check=False)
        else:
            git(cfg, "rm", "-q", "--cached", "--ignore-unmatch", "--", rel, check=False)
            full = os.path.join(cfg.repo_dir, rel)
            if os.path.isfile(full) or os.path.islink(full):
                try:
                    os.remove(full)
                except OSError as e:
                    log(cfg, f"alcance de archivos: no pude borrar '{rel}': {e}")
                    continue
        revertidos.append(rel)
    if revertidos:
        log(cfg, "alcance de archivos: reverti los cambios fuera de 'Archivos probables' en: " + ", ".join(revertidos))
    return revertidos


def nota_fuera_de_alcance(fuera: list[str], permitidos: list[str]) -> str:
    return ("alcance de archivos: el diff toca archivos que no estan en 'Archivos probables' de la spec: "
            + ", ".join(f"`{f}`" for f in fuera)
            + ". Permitidos: " + (", ".join(f"`{p}`" for p in permitidos) or "(ninguno)")
            + " (y sus _test.go vecinos)")


# ---------------------------------------------------------------- 3. Puerta antes del push

def paquetes_go_tocados(cfg: Config) -> list[str]:
    """Carpetas (paquetes Go) de los .go que cambio la rama, como rutas `./carpeta` para `go test`."""
    paquetes = []
    for rel in archivos_en_rama_raw(cfg):
        if not rel.endswith(".go"):
            continue
        carpeta = os.path.dirname(rel.replace("\\", "/"))
        pkg = "./" + carpeta if carpeta else "."
        # Si se borro la carpeta entera, no hay paquete que testear.
        if carpeta and not os.path.isdir(os.path.join(cfg.repo_dir, carpeta)):
            continue
        if pkg not in paquetes:
            paquetes.append(pkg)
    return sorted(paquetes)


def verificar_antes_de_push(cfg: Config, deadline: Deadline) -> tuple[bool, str]:
    """Puerta final: `go vet ./...` y `go test` de los paquetes tocados. Devuelve (ok, salida)."""
    envgo = {"CGO_ENABLED": "1", "LIBGL_ALWAYS_SOFTWARE": "1"}
    salida = []
    comandos = [("go vet ./...", ["go", "vet", "./..."])]
    try:
        paquetes = paquetes_go_tocados(cfg)
    except OSError as e:
        log(cfg, f"puerta antes del push: no pude listar los archivos tocados por un problema del entorno: {e}")
        return False, redact(f"$ git status\n{e}")
    if paquetes:
        comandos.append(("go test " + " ".join(paquetes), ["go", "test", *paquetes]))
    else:
        log(cfg, "puerta antes del push: el diff no toca archivos .go; solo corro go vet ./...")
    for nombre, cmd in comandos:
        try:
            proc = config.run(cmd, cwd=cfg.repo_dir, timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        except OSError as e:
            texto = f"$ {nombre}\n{e}"
            log(cfg, f"puerta antes del push: FALLO '{nombre}' por un problema del entorno: {e}")
            return False, redact(texto)
        texto = ((proc.stdout or "") + (proc.stderr or "")).strip()
        salida.append(f"$ {nombre}\n{texto}")
        if proc.returncode != 0:
            log(cfg, f"puerta antes del push: FALLO '{nombre}' (codigo {proc.returncode}); NO se pushea")
            return False, redact(temporales.resumir_salida(salida, cfg.log_chars))
    log(cfg, "puerta antes del push: OK (" + " y ".join(n for n, _ in comandos) + ")")
    return True, redact("\n\n".join(salida))


# ---------------------------------------------------------------- Integracion con las etapas

def controlar_alcance_de_archivos(run) -> tuple[bool, str]:
    """Control de "Archivos probables" despues de verificar. Devuelve (ok, detalle).

    Si hay archivos fuera de alcance, los revierte y deja el detalle para que Aider lo corrija
    en el proximo intento de arreglo (si queda alguno)."""
    cfg = run.cfg
    permitidos, fuera = archivos_fuera_de_alcance(cfg, run.issue)
    if permitidos is None:
        if not getattr(run, "alcance_sin_seccion_avisado", False):
            log(cfg, f"alcance de archivos: el issue #{run.n} no tiene seccion 'Archivos probables'; no controlo que archivos toca")
            run.alcance_sin_seccion_avisado = True
        return True, ""
    if not fuera:
        log(cfg, "alcance de archivos: OK, el diff solo toca los 'Archivos probables' (" + ", ".join(permitidos) + ")")
        return True, ""
    nota = nota_fuera_de_alcance(fuera, permitidos)
    log(cfg, nota)
    run.report.registrar_postproceso(nota)
    previos = list(getattr(run, "fuera_de_alcance", []) or [])
    run.fuera_de_alcance = previos + [f for f in fuera if f not in previos]
    revertir_fuera_de_alcance(cfg, fuera)
    detalle = (nota + "\nEsos cambios se revirtieron. Hace el trabajo usando SOLO estos archivos: "
               + ", ".join(permitidos) + " (y sus _test.go vecinos).")
    return False, detalle


def puerta_antes_del_push(run) -> tuple[bool, str]:
    """Ultimo control antes de pushear: alcance de archivos, `go vet ./...` y `go test` de lo tocado.

    Por que otra vez si ya verificamos: entre la verificacion y el push corren la limpieza de
    simbolos sin uso, el gofmt final y, en la etapa de terminar, el diff minimo. Esta puerta
    garantiza que lo que se sube paso los controles, aunque un paso posterior lo haya roto."""
    cfg = run.cfg
    ok_alcance, detalle = controlar_alcance_de_archivos(run)
    if not ok_alcance:
        return False, detalle
    return verificar_antes_de_push(cfg, run.deadline)


def agregar_nota_al_cuerpo_del_pr(cfg, pr_num: int, nota: str) -> None:
    """Agrega la nota al final del cuerpo del PR, sin repetirla si ya estaba."""
    import os
    import tempfile
    from . import github
    try:
        info = github.gh_json(["pr", "view", str(pr_num), "-R", cfg.repo, "--json", "body"]) or {}
        body = info.get("body") or ""
        if nota in body:
            return
        nuevo = body.rstrip() + "\n\n" + nota + "\n"
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write(nuevo)
            ruta = f.name
        try:
            github.gh_ok(cfg, ["pr", "edit", str(pr_num), "-R", cfg.repo, "--body-file", ruta],
                         f"agregar nota al cuerpo del PR #{pr_num}")
        finally:
            os.unlink(ruta)
        log(cfg, f"deje en el cuerpo del PR #{pr_num} la nota de por que no se subieron cambios")
    except Exception as e:
        log(cfg, f"aviso: no pude dejar la nota en el PR #{pr_num}: {redact(str(e))[:160]}")


def no_publicar_por_verificacion(run) -> None:
    """Salida cuando la verificacion sigue fallando despues de los intentos de arreglo: NO se pushea.

    Se comporta como el camino de "verificacion fallida" de antes (queda registrado el motivo,
    el issue recibe agente:fallo y se le saca agente:en-curso), pero sin subir codigo roto.
    - Primera apertura: no hay push ni PR nuevo.
    - Ronda de decisiones: el PR queda como estaba en GitHub; los commits locales quedan en el
      clon del issue para revisarlos.
    Si ya existe un PR de esta rama, le agregamos una nota con el motivo."""
    from . import github
    from .checkpoints import save_checkpoint
    from .config import LABEL_DOING, LABEL_FAIL
    cfg = run.cfg
    motivo = (run.failure or {}).get("reason") or "la verificacion local fallo"
    fuera = list(getattr(run, "fuera_de_alcance", []) or [])
    log(cfg, f"issue #{run.n}: {motivo}. NO hago push ni abro/actualizo el PR con este codigo")
    if run.branch:
        try:
            existente = github.buscar_pr_de_rama(cfg, run.branch)
        except Exception as e:
            log(cfg, f"aviso: no pude buscar el PR de la rama {run.branch}: {redact(str(e))[:160]}")
            existente = None
        if existente and existente.get("number"):
            run.pr = existente
            nota = [f"🤖 **El agente local no subio cambios en esta ronda:** {motivo}."]
            if fuera:
                nota.append("Archivos fuera de 'Archivos probables': " + ", ".join(f"`{f}`" for f in fuera) + ".")
            nota.append("El PR queda como estaba en GitHub.")
            # Nota en el CUERPO del PR (no comentario): el equipo trabaja con AGENT_COMMENTS=false.
            agregar_nota_al_cuerpo_del_pr(cfg, int(existente["number"]), "\n\n".join(nota))
    github.set_labels(cfg, run.n, [LABEL_FAIL], [LABEL_DOING], run.dry_run)
    github.comment_issue(cfg, run.n, "\n".join([
        "🤖 **El agente local no publico este issue porque la verificacion fallo.**",
        "",
        f"Motivo: {motivo}.",
        "",
        f"No se hizo push. Le puse `{LABEL_FAIL}`.",
    ]), run.dry_run)
    run.cp["status"] = "failed"
    run.cp["failure_reason"] = motivo
    run.result = "verificacion_fallida_sin_push"
    run.report.registrar_postproceso(f"no se publico: {motivo}. Sin push.")
    save_checkpoint(cfg, run.cp, run.dry_run)
