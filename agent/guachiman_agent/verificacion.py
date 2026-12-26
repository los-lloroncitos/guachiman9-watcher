"""Verificación local dentro del contenedor y chequeos de calidad previos a publicar.

Incluye:
- `verificar`: `gofmt -l`, `go vet ./...`, `go test ./...` (con reintento único para tests
  inestables y tolerancia configurable en `AGENT_KNOWN_ENV_FAILURES`), `go build` y smoke test.
- `chequear_alcance_go`: detecta funciones/métodos Go exportados sin llamadas fuera de `*_test.go`.
- `es_cambio_visual`: detecta archivos visuales que requieren capturas con `scripts/pr-shots.sh`."""
from __future__ import annotations

import os
import re

from . import config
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
    """Corre lo mismo que el CI, dentro del contenedor: gofmt -l, go vet, go test y go build.

    - Pasa LIBGL_ALWAYS_SOFTWARE=1 tambien a go test para que tests bajo xvfb rendericen por software.
    - Si `go test ./...` falla, lo reintenta una vez para descartar tests inestables (flaky).
    - Si los unicos fallos pertenecen a AGENT_KNOWN_ENV_FAILURES (ej. TestHeadlessDemoFinishes),
      sigue adelante y deja nota en el PR para que decida el CI.
    - Si AGENT_SMOKE=true y hay xvfb, ademas corre el smoke test (el juego arranca y renderiza).
    Devuelve (ok, salida). La salida se le pasa a Aider si algo falla.
    """
    envgo = {"CGO_ENABLED": "1", "LIBGL_ALWAYS_SOFTWARE": "1"}
    output = []
    go_files = archivos_go_tocados(cfg)
    if go_files:
        fmt_proc = config.run(["gofmt", "-l", *go_files], cwd=cfg.repo_dir, timeout=60, extra_env=envgo)
        unformatted = [ln.strip() for ln in (fmt_proc.stdout or "").splitlines() if ln.strip()]
        output.append(f"$ gofmt -l\n{fmt_proc.stdout.strip()}")
        if fmt_proc.returncode != 0 or unformatted:
            log(cfg, f"paso 4/6 verificar: FALLO 'gofmt -l' (archivos sin formatear: {', '.join(unformatted[:10])})")
            return False, redact(tail("\n\n".join(output), cfg.log_chars))

    steps = [
        ("go vet ./...", ["go", "vet", "./..."]),
        ("go test ./...", ["go", "test", "./..."]),
        ("go build ./cmd/client", ["go", "build", "-o", "/tmp/guachiman9-agent-bin", "./cmd/client"]),
    ]
    for name, cmd in steps:
        proc = config.run(cmd, cwd=cfg.repo_dir, timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        text = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 and name == "go test ./...":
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
            return False, redact(tail("\n\n".join(output), cfg.log_chars))
        output.append(f"$ {name}\n{text.strip()}")
        if proc.returncode != 0:
            log(cfg, f"paso 4/6 verificar: FALLO '{name}' (codigo {proc.returncode})")
            return False, redact(tail("\n\n".join(output), cfg.log_chars))
    if cfg.smoke_enabled and os.path.exists("/usr/bin/xvfb-run") and os.path.exists(os.path.join(cfg.repo_dir, "scripts/ci-smoke.sh")):
        proc = config.run(["go", "build", "-o", "/tmp/hudshot", "./cmd/hudshot"], cwd=cfg.repo_dir,
                   timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        if proc.returncode == 0:
            config.run(["cp", "/tmp/guachiman9-agent-bin", "/tmp/gm9"])
            proc = config.run(["bash", "scripts/ci-smoke.sh", "/tmp/agent-smoke"], cwd=cfg.repo_dir,
                       timeout=deadline.budget(cfg.test_timeout_min),
                       extra_env={**envgo, "LIBGL_ALWAYS_SOFTWARE": "1"})
            if proc.returncode != 0:
                text = (proc.stdout or "") + (proc.stderr or "")
                output.append(f"$ bash scripts/ci-smoke.sh\n{text.strip()}")
                log(cfg, "paso 4/6 verificar: FALLO el smoke test (el juego no arranca o no renderiza)")
                return False, redact(tail("\n\n".join(output), cfg.log_chars))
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


def chequear_alcance_go(cfg: Config) -> list[dict]:
    """Detecta funciones o metodos Go exportados nuevos en la rama sin llamadas fuera de `*_test.go`.

    En el PR #284 Aider agrego `MusicEnabled` y `MusicTrackEnabled`, pero nadie los llamaba en
    el juego: los tests pasaban y el CI estaba en verde, pero el issue no se cumplia. Si pasa eso,
    mandamos el PR a borrador explicando que simbolos quedaron sin cablear."""
    diff_proc = git(cfg, "diff", "-U0", f"origin/{cfg.base_branch}...HEAD", "--", "*.go", check=False)
    if not diff_proc.stdout:
        return []
    added_by_file: dict[str, list[str]] = {}
    removed_by_file: dict[str, set[str]] = {}
    cur_file = ""
    for ln in diff_proc.stdout.splitlines():
        if ln.startswith("+++ b/"):
            cur_file = ln[6:].strip()
            continue
        if not cur_file or cur_file.endswith("_test.go"):
            continue
        if ln.startswith("+") and not ln.startswith("+++"):
            m = GO_EXPORTED_FUNC_RE.match(ln[1:])
            if m:
                name = m.group(1)
                if name not in GO_STANDARD_METHODS:
                    added_by_file.setdefault(cur_file, [])
                    if name not in added_by_file[cur_file]:
                        added_by_file[cur_file].append(name)
        elif ln.startswith("-") and not ln.startswith("---"):
            m = GO_EXPORTED_FUNC_RE.match(ln[1:])
            if m:
                removed_by_file.setdefault(cur_file, set()).add(m.group(1))

    nuevos: list[tuple[str, str]] = []
    for fpath, names in added_by_file.items():
        removed = removed_by_file.get(fpath, set())
        for name in names:
            if name not in removed:
                nuevos.append((name, fpath))
    if not nuevos:
        return []

    # Recorremos todos los .go de produccion (no *_test.go) buscando al menos un uso fuera de su declaracion.
    prod_files: list[str] = []
    for root, dirs, files in os.walk(cfg.repo_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "vendor", "node_modules")]
        for fn in files:
            if fn.endswith(".go") and not fn.endswith("_test.go"):
                prod_files.append(os.path.join(root, fn))

    sin_uso: list[dict] = []
    for name, decl_file in nuevos:
        word_re = re.compile(rf"\b{re.escape(name)}\b")
        decl_re = re.compile(rf"^\s*func\s+(?:\([^)]*\)\s+)?{re.escape(name)}\s*(?:\[[^\]]*\])?\s*\(")
        used = False
        for full in prod_files:
            try:
                with open(full, encoding="utf-8", errors="ignore") as f:
                    for raw_ln in f:
                        code_ln = raw_ln.split("//", 1)[0]
                        if not code_ln.strip() or decl_re.match(code_ln):
                            continue
                        if word_re.search(code_ln):
                            used = True
                            break
            except OSError:
                continue
            if used:
                break
        if not used:
            sin_uso.append({"name": name, "file": decl_file})
    if sin_uso:
        detalle = ", ".join(f"{x['name']} ({x['file']})" for x in sin_uso[:8])
        log(cfg, f"alcance: encontre {len(sin_uso)} funcion(es)/metodo(s) exportados sin uso fuera de tests: {detalle}")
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

