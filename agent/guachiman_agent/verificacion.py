"""Verificación local dentro del contenedor y chequeos de calidad previos a publicar.

Incluye:
- `verificar`: `gofmt -l`, `go vet ./...`, `go test ./...` (con reintento único para tests
  inestables y tolerancia configurable en `AGENT_KNOWN_ENV_FAILURES`), `go build` y smoke test.
- `chequear_alcance_go`: detecta funciones/métodos Go exportados sin llamadas fuera de `*_test.go`.
- `es_cambio_visual`: detecta archivos visuales que requieren capturas con `scripts/pr-shots.sh`."""
from __future__ import annotations

import errno
import os
import re
import shlex

from . import config, temporales
from .config import Config, Deadline, log, redact, tail
from .git_ops import changed_files, git
from .postproceso import archivos_go_tocados, es_ruta_sospechosa

# ---------------------------------------------------------------- Paso 4: verificar

def extraer_fallos_go_test(output: str) -> tuple[list[str], list[str], list[str]]:
    """Extrae de la salida de `go test` los tests concretos (`--- FAIL: TestX`), sus bloques y los paquetes.

    Sirve para dos cosas: identificar tests inestables (flaky) al reintentar, y darle a Aider
    el fallo puntual en vez de un volcado generico lleno de lineas 'ok'."""
    names: list[str] = []
    blocks: list[str] = []
    pkgs: list[str] = []
    seen_names: set[str] = set()
    seen_pkgs: set[str] = set()
    raw_lines = (output or "").splitlines()
    i = 0
    while i < len(raw_lines):
        ln = raw_lines[i]
        m_fail = re.match(r"^\s*--- FAIL:\s+(\S+)", ln)
        if m_fail:
            tname = m_fail.group(1)
            if tname not in seen_names:
                seen_names.add(tname)
                names.append(tname)
            blk = [ln]
            j = i + 1
            while j < len(raw_lines):
                nxt = raw_lines[j]
                if re.match(r"^(\s*--- (?:FAIL|PASS|SKIP):|=== RUN|PASS$|FAIL\t|ok\t|\?\s+|\$ )", nxt):
                    break
                blk.append(nxt)
                j += 1
                if len(blk) >= 40:
                    break
            blocks.append("\n".join(blk).rstrip())
            i = j
            continue
        m_pkg = re.match(r"^FAIL\t(\S+)(?:\s+(.*))?$", ln)
        if m_pkg:
            pkg = m_pkg.group(1)
            if pkg not in seen_pkgs:
                seen_pkgs.add(pkg)
                pkgs.append(ln.strip())
        i += 1
    return names, blocks, pkgs


def extraer_flaky_de_salida(output: str) -> list[str]:
    """Recupera los nombres de tests marcados como flaky por `verificar` en su salida."""
    found: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"^\$ go test \./\.\.\. \(reintento OK; flaky: ([^)]+)\)$", output or "", re.M):
        for item in m.group(1).split(","):
            t = item.strip()
            if t and t not in seen:
                seen.add(t)
                found.append(t)
    return found


def extraer_env_failures_de_salida(output: str) -> list[str]:
    """Recupera tests conocidos de entorno del contenedor anotados por `verificar` (CI decide)."""
    found: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"^\$ go test \./\.\.\. \(entorno contenedor; CI decide: ([^)]+)\)$", output or "", re.M):
        for item in m.group(1).split(","):
            t = item.strip()
            if t and t not in seen:
                seen.add(t)
                found.append(t)
    return found


def _solo_fallos_conocidos_de_entorno(cfg: Config, output: str) -> list[str]:
    """Devuelve los tests fallidos si TODOS pertenecen a AGENT_KNOWN_ENV_FAILURES (y sin fallo de compilacion)."""
    if not cfg.known_env_failures:
        return []
    names, _, pkgs = extraer_fallos_go_test(output)
    if not names:
        return []
    if any("[build failed]" in p or "[setup failed]" in p for p in pkgs):
        return []
    if set(names).issubset(cfg.known_env_failures):
        return names
    return []


def verificar(cfg: Config, deadline: Deadline) -> tuple[bool, str]:
    """Verifica usando una carpeta temporal del volumen de datos y la borra al terminar."""
    try:
        with temporales.usar(cfg, prefijo="verificacion-") as carpeta:
            return _verificar(cfg, deadline, carpeta)
    except config.AgentError as e:
        causa = e.__cause__
        if isinstance(causa, OSError) and e.reason.startswith("no pude crear la carpeta temporal del agente"):
            text = f"$ preparar temporales\n{e.reason}"
            if causa.errno == errno.EROFS and not temporales.es_error_de_disco(text):
                text += " (Read-only file system)"
            log(cfg, f"paso 4/6 verificar: {e.reason}")
            return False, redact(text)
        raise
    except OSError as e:
        if e.errno in (errno.EROFS, errno.ENOSPC, errno.EDQUOT):
            text = f"$ preparar verificacion\n{e}"
            log(cfg, f"paso 4/6 verificar: FALLO por un problema de disco: {e}")
            return False, redact(text)
        raise


def _verificar(cfg: Config, deadline: Deadline, carpeta: str) -> tuple[bool, str]:
    """Corre lo mismo que el CI, dentro del contenedor: gofmt -l, go vet, go test y go build.

    - Pasa LIBGL_ALWAYS_SOFTWARE=1 tambien a go test para que tests bajo xvfb rendericen por software.
    - Si `go test ./...` falla, lo reintenta una vez para descartar tests inestables (flaky).
    - Si los unicos fallos pertenecen a AGENT_KNOWN_ENV_FAILURES (ej. TestHeadlessDemoFinishes),
      sigue adelante y deja nota en el PR para que decida el CI.
    - Si AGENT_SMOKE=true y hay xvfb, ademas corre el smoke test (el juego arranca y renderiza).
    Devuelve (ok, salida). La salida se le pasa a Aider si algo falla.
    """
    envgo = {"CGO_ENABLED": "1", "LIBGL_ALWAYS_SOFTWARE": "1"}
    binario = os.path.join(carpeta, "guachiman9-agent-bin")
    hudshot = os.path.join(carpeta, "hudshot")
    gm9 = os.path.join(carpeta, "gm9")
    output = []
    go_files = archivos_go_tocados(cfg)
    if go_files:
        fmt_proc = config.run(["gofmt", "-l", *go_files], cwd=cfg.repo_dir, timeout=60, extra_env=envgo)
        unformatted = [ln.strip() for ln in (fmt_proc.stdout or "").splitlines() if ln.strip()]
        output.append(f"$ gofmt -l\n{fmt_proc.stdout.strip()}")
        if fmt_proc.returncode != 0 or unformatted:
            log(cfg, f"paso 4/6 verificar: FALLO 'gofmt -l' (archivos sin formatear: {', '.join(unformatted[:10])})")
            return False, temporales.resumir_salida(output, cfg.log_chars)

    steps = [
        ("go vet ./...", ["go", "vet", "./..."]),
        ("go test ./...", ["go", "test", "./..."]),
        ("go build ./cmd/client", ["go", "build", "-o", binario, "./cmd/client"]),
    ]
    for name, cmd in steps:
        proc = config.run(cmd, cwd=cfg.repo_dir, timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        text = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 and name == "go test ./..." and not temporales.es_error_de_disco(text):
            # Reintento unico para tests inestables (flaky).
            flaky_names, _, _ = extraer_fallos_go_test(text)
            etiqueta = ", ".join(flaky_names) if flaky_names else "go test"
            log(cfg, f"paso 4/6 verificar: '{name}' fallo ({etiqueta}); reintento una vez para descartar test inestable (flaky)")
            retry = config.run(cmd, cwd=cfg.repo_dir, timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
            retry_text = (retry.stdout or "") + (retry.stderr or "")
            if retry.returncode == 0:
                log(cfg, f"paso 4/6 verificar: '{name}' paso en el reintento; marco como inestable (flaky): {etiqueta}")
                output.append(f"$ go test ./... (reintento OK; flaky: {etiqueta})\n{retry_text.strip()}")
                continue
            final_text = retry_text.strip() or text.strip()
            known_only = _solo_fallos_conocidos_de_entorno(cfg, final_text)
            if known_only:
                klist = ", ".join(known_only)
                log(cfg, f"paso 4/6 verificar: solo fallaron test(s) conocidos de entorno del contenedor ({klist}); "
                         f"no mando a borrador por eso, el CI decide")
                output.append(f"$ go test ./... (entorno contenedor; CI decide: {klist})\n{final_text}")
                continue
            output.append(f"$ {name}\n{final_text}")
            log(cfg, f"paso 4/6 verificar: FALLO '{name}' tambien en el reintento (codigo {retry.returncode})")
            return False, temporales.resumir_salida(output, cfg.log_chars)
        output.append(f"$ {name}\n{text.strip()}")
        if proc.returncode != 0:
            log(cfg, f"paso 4/6 verificar: FALLO '{name}' (codigo {proc.returncode})")
            return False, temporales.resumir_salida(output, cfg.log_chars)
    if cfg.smoke_enabled and os.path.exists("/usr/bin/xvfb-run") and os.path.exists(os.path.join(cfg.repo_dir, "scripts/ci-smoke.sh")):
        proc = config.run(["go", "build", "-o", hudshot, "./cmd/hudshot"], cwd=cfg.repo_dir,
                   timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        if proc.returncode != 0:
            text = (proc.stdout or "") + (proc.stderr or "")
            if temporales.es_error_de_disco(text):
                output.append(f"$ go build ./cmd/hudshot\n{text.strip()}")
                log(cfg, "paso 4/6 verificar: FALLO 'go build ./cmd/hudshot' por un problema de disco")
                return False, temporales.resumir_salida(output, cfg.log_chars)
        if proc.returncode == 0:
            copia = config.run(["cp", binario, gm9])
            if copia.returncode != 0:
                text = (copia.stdout or "") + (copia.stderr or "")
                if temporales.es_error_de_disco(text):
                    output.append(f"$ cp gm9\n{text.strip()}")
                    log(cfg, "paso 4/6 verificar: FALLO al copiar el binario para el smoke test")
                    return False, temporales.resumir_salida(output, cfg.log_chars)
            # El script del repo usa /tmp/gm9 y /tmp/hudshot en GitHub Actions.
            # Ejecutamos una copia adaptada sin modificar archivos del repo.
            with open(os.path.join(cfg.repo_dir, "scripts/ci-smoke.sh"), encoding="utf-8") as f:
                script = f.read()
            script, cambios = re.subn(r"/tmp/(gm9|hudshot)(?![\w./-])",
                                      lambda m: shlex.quote(os.path.join(carpeta, m.group(1))), script)
            salida = os.path.join(carpeta, "agent-smoke")
            cmd = (["bash", "-c", script, "scripts/ci-smoke.sh", salida] if cambios
                   else ["bash", "scripts/ci-smoke.sh", salida])
            proc = config.run(cmd, cwd=cfg.repo_dir,
                       timeout=deadline.budget(cfg.test_timeout_min),
                       extra_env={**envgo, "LIBGL_ALWAYS_SOFTWARE": "1"})
            if proc.returncode != 0:
                text = (proc.stdout or "") + (proc.stderr or "")
                text = temporales.compactar_errores(text)
                output.append(f"$ bash scripts/ci-smoke.sh\n{text.strip()}")
                if temporales.es_error_de_disco(text):
                    log(cfg, "paso 4/6 verificar: FALLO el smoke test por un problema de disco del contenedor")
                else:
                    log(cfg, "paso 4/6 verificar: FALLO el smoke test (el juego no arranca o no renderiza)")
                return False, temporales.resumir_salida(output, cfg.log_chars)
            output.append("$ bash scripts/ci-smoke.sh\nok")
    log(cfg, "paso 4/6 verificar: OK (go vet, go test, go build" + (" y smoke test" if any("ci-smoke" in o for o in output) else "") + ")")
    return True, redact("\n\n".join(output))


def paso_fallido_de_salida(output: str) -> str:
    """Detecta que paso de verificacion fallo mirando el ultimo encabezado `$ <comando>`."""
    found = ""
    for ln in (output or "").splitlines():
        if ln.startswith("$ "):
            found = ln[2:].strip()
    return found or "verificacion local"


ERROR_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_\-/])([A-Za-z0-9_\-]+(?:/[A-Za-z0-9_.\-]+)*\.(?:go|json|md|yml|yaml|sh|cpp|cc|c|h|mod|sum))(?::\d+)?"
)


def archivos_en_salida(output: str, repo_dir: str) -> list[str]:
    """Extrae rutas de archivos mencionadas en la salida de go vet/test/build que existan en el repo."""
    found: list[str] = []
    seen: set[str] = set()
    for m in ERROR_FILE_RE.finditer(output or ""):
        rel = m.group(1).lstrip("./")
        if rel in seen or es_ruta_sospechosa(rel):
            continue
        if os.path.isfile(os.path.join(repo_dir, rel)):
            seen.add(rel)
            found.append(rel)
    return found


def archivos_modificados_en_rama(cfg: Config) -> list[str]:
    """Archivos tocados por el agente (sin commitear + commits propios de la rama)."""
    candidates = list(changed_files(cfg))
    diff_proc = git(cfg, "diff", "--name-only", f"origin/{cfg.base_branch}...HEAD", check=False)
    for ln in diff_proc.stdout.splitlines():
        rel = ln.strip()
        if rel:
            candidates.append(rel)
    out: list[str] = []
    seen: set[str] = set()
    for rel in candidates:
        if rel in seen or os.path.basename(rel).startswith(".aider") or es_ruta_sospechosa(rel):
            continue
        if os.path.isfile(os.path.join(cfg.repo_dir, rel)):
            seen.add(rel)
            out.append(rel)
    return out


def archivos_para_fix(cfg: Config, output: str, max_files: int = 15) -> list[str]:
    """Archivos que le pasamos a Aider con --file al pedirle arreglar un fallo.

    Priorizamos los que aparecen en el error (vet/test/build) y sumamos los que el agente
    ya toco en la rama, asi Aider puede editarlos de una sin pedir agregarlos al chat.
    """
    merged: list[str] = []
    seen: set[str] = set()
    for rel in archivos_en_salida(output, cfg.repo_dir) + archivos_modificados_en_rama(cfg):
        if rel not in seen:
            seen.add(rel)
            merged.append(rel)
        if len(merged) >= max_files:
            break
    return merged



GO_STANDARD_METHODS = {
    "String", "Error", "MarshalJSON", "UnmarshalJSON", "MarshalText", "UnmarshalText",
    "ServeHTTP", "Read", "Write", "Close", "Len", "Less", "Swap", "Format", "GoString",
    "Scan", "Value",
}
GO_EXPORTED_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Z][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\("
)
# Cualquier funcion o metodo (exportado o no): sirve para saber DENTRO de que funcion esta cada uso.
GO_ANY_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\("
)
GO_EXPORTED_TYPE_RE = re.compile(r"^type\s+([A-Z][A-Za-z0-9_]*)\b")
GO_EXPORTED_VALUE_RE = re.compile(r"^(?:var|const)\s+([A-Z][A-Za-z0-9_]*)\b")
GO_GROUP_ITEM_RE = re.compile(r"^\s+([A-Z][A-Za-z0-9_]*)\b")
GO_GROUP_START_RE = re.compile(r"^(?:var|const|type)\s*\(\s*$")
# Funciones que Go ejecuta solo: lo que usan cuenta como uso real aunque nadie las llame.
GO_ENTRYPOINTS = {"init", "main"}


def quitar_comentarios_go(texto: str) -> list[str]:
    """Devuelve las lineas del archivo sin comentarios (// y /* */), respetando strings.

    Por que: un simbolo mencionado solo en un comentario (por ejemplo `// TODO: usar MusicEnabled`)
    no es un uso real. Los strings se conservan porque ahi puede haber llaves que confunden
    el conteo de bloques, y porque un nombre dentro de un string tampoco deberia contar... pero
    eso es raro en Go y preferimos no complicar el analizador."""
    out: list[str] = []
    en_bloque = False
    for linea in texto.split("\n"):
        res: list[str] = []
        i = 0
        comilla = ""
        while i < len(linea):
            c = linea[i]
            if en_bloque:
                if linea.startswith("*/", i):
                    en_bloque = False
                    i += 2
                    continue
                i += 1
                continue
            if comilla:
                res.append(c)
                if c == "\\" and comilla != "`" and i + 1 < len(linea):
                    res.append(linea[i + 1])
                    i += 2
                    continue
                if c == comilla:
                    comilla = ""
                i += 1
                continue
            if linea.startswith("//", i):
                break
            if linea.startswith("/*", i):
                en_bloque = True
                i += 2
                continue
            if c in ('"', "'", '`'):
                comilla = c
            res.append(c)
            i += 1
        out.append("".join(res))
    return out


def _declaraciones_exportadas(lineas: list[str]) -> list[tuple[str, str]]:
    """Simbolos exportados declarados en estas lineas: (nombre, tipo) con tipo func/type/var."""
    encontrados: list[tuple[str, str]] = []
    grupo = ""
    for ln in lineas:
        if GO_GROUP_START_RE.match(ln):
            grupo = ln.split()[0]
            continue
        if grupo:
            if ln.startswith(")"):
                grupo = ""
                continue
            m = GO_GROUP_ITEM_RE.match(ln)
            if m:
                encontrados.append((m.group(1), "type" if grupo == "type" else "var"))
            continue
        m = GO_EXPORTED_FUNC_RE.match(ln)
        if m:
            encontrados.append((m.group(1), "func"))
            continue
        m = GO_EXPORTED_TYPE_RE.match(ln)
        if m:
            encontrados.append((m.group(1), "type"))
            continue
        m = GO_EXPORTED_VALUE_RE.match(ln)
        if m:
            encontrados.append((m.group(1), "var"))
    return encontrados


def simbolos_go_nuevos(cfg: Config) -> tuple[list[dict], set[tuple[str, str]]]:
    """Busca en el diff de la rama los simbolos Go exportados nuevos (funciones, metodos, tipos, vars, consts).

    Devuelve (exportados_nuevos, funciones_nuevas). `funciones_nuevas` incluye tambien las NO
    exportadas, porque un helper nuevo sin uso tampoco cuenta como cableado."""
    diff_proc = git(cfg, "diff", "-U0", f"origin/{cfg.base_branch}...HEAD", "--", "*.go", check=False)
    agregadas: dict[str, list[str]] = {}
    quitadas: dict[str, list[str]] = {}
    cur = ""
    for ln in (diff_proc.stdout or "").splitlines():
        if ln.startswith("+++ "):
            cur = ln[6:].strip() if ln.startswith("+++ b/") else ""
            continue
        if not cur or cur.endswith("_test.go"):
            continue
        if ln.startswith("+"):
            agregadas.setdefault(cur, []).append(ln[1:])
        elif ln.startswith("-") and not ln.startswith("---"):
            quitadas.setdefault(cur, []).append(ln[1:])

    nuevos: list[dict] = []
    funciones_nuevas: set[tuple[str, str]] = set()
    for fpath, lineas in agregadas.items():
        antes = quitar_comentarios_go("\n".join(quitadas.get(fpath, [])))
        nombres_antes = {n for n, _ in _declaraciones_exportadas(antes)}
        funcs_antes = {m.group(1) for ln in antes for m in [GO_ANY_FUNC_RE.match(ln)] if m}
        despues = quitar_comentarios_go("\n".join(lineas))
        for ln in despues:
            m = GO_ANY_FUNC_RE.match(ln)
            if m and m.group(1) not in funcs_antes:
                funciones_nuevas.add((fpath, m.group(1)))
        vistos: set[str] = set()
        for nombre, tipo in _declaraciones_exportadas(despues):
            if nombre in nombres_antes or nombre in vistos:
                continue
            if tipo == "func" and nombre in GO_STANDARD_METHODS:
                continue
            vistos.add(nombre)
            nuevos.append({"name": nombre, "file": fpath, "kind": tipo})
    return nuevos, funciones_nuevas


def _funciones_del_archivo(lineas: list[str]) -> list[tuple[int, int, str]]:
    """Ubica cada funcion del archivo: (linea_inicio, linea_fin, nombre), contando llaves."""
    funcs: list[tuple[int, int, str]] = []
    i = 0
    while i < len(lineas):
        m = GO_ANY_FUNC_RE.match(lineas[i])
        if not m:
            i += 1
            continue
        profundidad = 0
        abierto = False
        j = i
        while j < len(lineas):
            profundidad += lineas[j].count("{") - lineas[j].count("}")
            if "{" in lineas[j]:
                abierto = True
            if abierto and profundidad <= 0:
                break
            if not abierto and j > i and GO_ANY_FUNC_RE.match(lineas[j]):
                break  # declaracion sin cuerpo (por ejemplo, en una interfaz)
            j += 1
        funcs.append((i, j, m.group(1)))
        i = j + 1
    return funcs


def _archivos_go_produccion(repo_dir: str) -> list[str]:
    out: list[str] = []
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "vendor", "node_modules")]
        for fn in files:
            if fn.endswith(".go") and not fn.endswith("_test.go"):
                out.append(os.path.relpath(os.path.join(root, fn), repo_dir))
    return sorted(out)


def chequear_alcance_go(cfg: Config) -> list[dict]:
    """Detecta simbolos Go exportados nuevos que el juego no usa fuera de `*_test.go`.

    Caso real (PR #287, issue #195): Aider agrego `MusicEnabled` y `TracksForScene`, cada uno
    como funcion de paquete + metodo, y los tests pasaban. `TracksForScene` no lo llamaba nadie,
    pero `MusicEnabled` SI aparecia usado... dentro del cuerpo de `TracksForScene`. Un uso desde
    otro simbolo nuevo que tampoco se usa no es cableado: es codigo muerto que se llama entre si.

    Por eso armamos un grafo: cada uso de un simbolo nuevo queda anotado con la funcion donde
    aparece. Un simbolo esta cableado si lo usa codigo que ya existia (o `init`/`main`, o una
    variable de paquete), o si lo usa una funcion nueva que a su vez esta cableada. El resto
    queda sin uso y se devuelve para mandarlo a Aider o dejar el PR en borrador."""
    nuevos, funciones_nuevas = simbolos_go_nuevos(cfg)
    if not nuevos:
        return []

    # 1. Leer todas las funciones de produccion y marcar cuales son nuevas en esta rama.
    cuerpos: list[dict] = []   # cada funcion: archivo, nombre, lineas, nueva?
    nivel_paquete: list[tuple[str, str]] = []  # (archivo, linea) fuera de funciones
    for rel in _archivos_go_produccion(cfg.repo_dir):
        try:
            with open(os.path.join(cfg.repo_dir, rel), encoding="utf-8", errors="ignore") as f:
                lineas = quitar_comentarios_go(f.read())
        except OSError:
            continue
        rangos = _funciones_del_archivo(lineas)
        dentro: set[int] = set()
        for ini, fin, nombre in rangos:
            dentro.update(range(ini, fin + 1))
            cuerpos.append({
                "file": rel, "name": nombre, "ini": ini,
                "lineas": lineas[ini:fin + 1],
                "nueva": (rel, nombre) in funciones_nuevas and nombre not in GO_ENTRYPOINTS,
            })
        for k, ln in enumerate(lineas):
            if k not in dentro:
                nivel_paquete.append((rel, ln))

    def es_declaracion_propia(ln: str, nombre: str) -> bool:
        """La linea declara `nombre` (no cuenta como uso)."""
        m = GO_ANY_FUNC_RE.match(ln)
        if m and m.group(1) == nombre:
            return True
        return any(n == nombre for n, _ in _declaraciones_exportadas([ln]))

    # 2. Para cada simbolo nuevo, juntar desde donde se lo usa.
    nombres_nuevos = {s["name"] for s in nuevos}
    usos: dict[str, list[int | None]] = {n: [] for n in nombres_nuevos}  # None = codigo previo/paquete
    for nombre in nombres_nuevos:
        word_re = re.compile(rf"\b{re.escape(nombre)}\b")
        for idx, fn in enumerate(cuerpos):
            for k, ln in enumerate(fn["lineas"]):
                if not word_re.search(ln):
                    continue
                if k == 0 and es_declaracion_propia(ln, nombre):
                    # Sacar solo el nombre declarado: en `func A() { B() }` el uso de B si cuenta.
                    resto = word_re.sub("", ln, count=1)
                    if not word_re.search(resto):
                        continue
                usos[nombre].append(idx if fn["nueva"] else None)
        for _, ln in nivel_paquete:
            if word_re.search(ln) and not es_declaracion_propia(ln, nombre):
                usos[nombre].append(None)

    # 3. Propagar: un simbolo esta vivo si lo usa codigo previo o una funcion nueva viva.
    #    Una funcion nueva esta viva si alguno de sus nombres (ella misma) esta vivo.
    vivos: set[str] = set()
    cambio = True
    while cambio:
        cambio = False
        for nombre in nombres_nuevos - vivos:
            for origen in usos[nombre]:
                if origen is None:
                    vivos.add(nombre)
                    break
                duenio = cuerpos[origen]["name"]
                if duenio != nombre and duenio in vivos:
                    vivos.add(nombre)
                    break
            if nombre in vivos:
                cambio = True

    sin_uso = [{"name": s["name"], "file": s["file"], "kind": s["kind"]} for s in nuevos if s["name"] not in vivos]
    if sin_uso:
        detalle = ", ".join(f"{x['name']} ({x['file']})" for x in sin_uso[:8])
        log(cfg, f"alcance: encontre {len(sin_uso)} simbolo(s) Go exportado(s) nuevo(s) sin uso real fuera de tests: {detalle}")
    return sin_uso


VISUAL_ASSET_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".glsl", ".fs", ".vs", ".frag", ".vert", ".ttf", ".otf")
VISUAL_PATH_RE = re.compile(r"(?:^|/)(?:cmd/client/screens/|assets/(?:sprites|textures|ui|fonts|shaders)/|[^/]*(?:render|shader|sprite|hud|banner|overlay|particle|camera)[^/]*\.go$)", re.I)


def es_cambio_visual(files: list[str]) -> list[str]:
    """Devuelve los archivos de la rama que indican un cambio visual (requiere capturas con scripts/pr-shots.sh)."""
    visual: list[str] = []
    for rel in files or []:
        norm = rel.replace("\\", "/").lstrip("./")
        if norm.endswith("_test.go"):
            continue
        if norm.startswith("cmd/client/screens/") or VISUAL_PATH_RE.search(norm):
            visual.append(norm)
        elif norm.startswith("assets/") and norm.lower().endswith(VISUAL_ASSET_EXTS):
            visual.append(norm)
    return visual


CODE_LINE_RE = re.compile(
    r"^\s*(?:func\s+|type\s+|var\s+|const\s+|import\s+|package\s+|if\s+|for\s+|return\s+|def\s+|class\s+|//|[\}\)\]]+;?$)"
    r"|:=\s*|\{\s*$"
)
BAD_SUMMARY_MARKERS = (
    "<<<<<<< search", "=======", ">>>>>>> replace",
    "summarizer unexpectedly failed", "traceback (most recent call last)",
)




def resumir_checks_verificacion(output: str, ok: bool) -> list[dict]:
    """Convierte la salida de `verificar` en una lista de checks (nombre, resultado, detalle) para el reporte."""
    checks: list[dict] = []
    headers = re.findall(r"^\$ (.+)$", output or "", re.M)
    for idx, hdr in enumerate(headers):
        is_last = idx == len(headers) - 1
        if "(reintento OK; flaky:" in hdr:
            checks.append({"check": "go test ./...", "resultado": "OK (flaky)", "detalle": hdr})
        elif "(entorno contenedor; CI decide:" in hdr:
            checks.append({"check": "go test ./...", "resultado": "entorno contenedor (CI decide)", "detalle": hdr})
        elif is_last and not ok:
            checks.append({"check": hdr.strip(), "resultado": "FALLO", "detalle": ""})
        else:
            checks.append({"check": hdr.strip(), "resultado": "OK", "detalle": ""})
    return checks

