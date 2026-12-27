"""Construcción de prompts para Aider y manejo de decisiones de Samuel.

Separa el "qué pedirle al LLM" del resto del flujo para que sea fácil de leer y ajustar:
- `build_prompt`: prompt inicial del issue (convenciones, reglas de formato/alcance, cableado por área).
- `build_decision_prompt`: prompt para aplicar decisiones vinculantes de Samuel sobre un PR existente.
- `build_fix_prompt`: prompt de corrección con los bloques `--- FAIL: TestX` concretos."""
from __future__ import annotations

import os
import re

from .config import Config, log, tail
from .verificacion import extraer_fallos_go_test

def cargar_decisiones_samuel(cfg: Config, number: int, cli_decisions: list[str] | None = None) -> list[str]:
    """Lee decisiones ya tomadas por Samuel para un issue desde CLI (--decision) y/o archivo.

    Archivo automatico: data/agent/decisiones/issue-<n>.md (una decision por linea o bullet;
    se ignoran titulos '#' y lineas vacias). Permite destrabar issues con 'lo decide Samuel'
    sin editar el issue en GitHub ni empezar de cero."""
    found: list[str] = []
    seen: set[str] = set()
    path = os.path.join(cfg.decisiones_dir, f"issue-{number}.md")
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                for raw in f:
                    ln = raw.strip()
                    if not ln or ln.startswith("#"):
                        continue
                    ln = ln.lstrip("-* ").strip()
                    if ln and ln not in seen:
                        seen.add(ln)
                        found.append(ln)
        except OSError as e:
            log(cfg, f"aviso: no pude leer decisiones de '{path}': {e}")
    for d in cli_decisions or []:
        ln = (d or "").strip()
        if ln and ln not in seen:
            seen.add(ln)
            found.append(ln)
    return found



def read_conventions(repo_dir: str, limit: int = 5000) -> str:
    """Lee las convenciones del repo si existen, para que Aider respete el estilo del proyecto."""
    parts = []
    for name in ("CONTRIBUTING.md", "AGENTS.md", ".github/pull_request_template.md", "README.md"):
        path = os.path.join(repo_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            continue
        if text:
            parts.append(f"--- {name} ---\n{text[:limit]}")
    return "\n\n".join(parts)


OPEN_DECISION_RE = re.compile(
    r"(lo decide\s+samuel|samuel\s+(?:defini[oó]|decide|elija|elige|define|confirma)"
    r"|a\s+definir(?:\s+por\s+samuel)?|pendiente\s+de\s+decisi[oó]n|decisi[oó]n\s+de\s+samuel)",
    re.I,
)


def detectar_decisiones_abiertas(issue: dict) -> list[str]:
    """Detecta en el issue decisiones que quedaron reservadas para Samuel (ej. defaults a definir).

    Asi evitamos que el agente invente una decision de producto que le corresponde a Samuel:
    se lo advertimos en el prompt para que deje un TODO y mantenemos el PR en borrador."""
    found: list[str] = []
    seen: set[str] = set()
    text = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
    for raw in text.splitlines():
        ln = raw.strip().lstrip("-* ").strip()
        ln = re.sub(r"^\[[ xX]\]\s*", "", ln)
        if not ln or not OPEN_DECISION_RE.search(ln):
            continue
        if ln not in seen:
            seen.add(ln)
            found.append(ln[:220])
        if len(found) >= 5:
            break
    return found


# Mapeo heuristico de area (prefijo/labels/titulo del issue) -> punto real de cableado en el juego.
# Evita que Aider agregue solo una API en pkg/ sin conectarla donde produce efecto in-game (como paso en #284/#287).
AREA_WIRING_HINTS: dict[str, list[str]] = {
    "audio": ["cmd/client/audio", "cmd/client/music_scene.go"],
    "ui": ["cmd/client/screens"],
    "hud": ["cmd/client/screens"],
    "look": ["cmd/client/screens", "cmd/client/look.go"],
    "gameplay": ["cmd/client/screens", "cmd/client/main.go"],
    "pause": ["cmd/client/pause"],
    "weapon": ["cmd/client/weapon", "cmd/client/screens"],
    "fx": ["cmd/client/postfx.go", "cmd/client/screens"],
    "anim": ["cmd/client/screens"],
}


def sugerir_puntos_de_cableado(issue: dict, repo_dir: str = "") -> list[str]:
    """Deduce donde debe cablearse el cambio en el juego segun el prefijo/labels/titulo del issue."""
    areas: list[str] = []
    title = (issue.get("title") or "").strip()
    m = re.match(r"^[a-z0-9_-]+\(([^)]+)\)", title, re.I)
    if m:
        for part in re.split(r"[,/\s]+", m.group(1).lower()):
            if part in AREA_WIRING_HINTS and part not in areas:
                areas.append(part)
    for lab in issue.get("labels") or []:
        name = (lab.get("name") or "").lower()
        if name in AREA_WIRING_HINTS and name not in areas:
            areas.append(name)
    low = title.lower()
    if any(w in low for w in ("música", "musica", "radio", "sonido", "audio")) and "audio" not in areas:
        areas.append("audio")
    if any(w in low for w in ("hud", "cartel", "banner", "menú", "menu", "pantalla")) and "ui" not in areas:
        areas.append("ui")

    paths: list[str] = []
    for area in areas:
        for p in AREA_WIRING_HINTS[area]:
            if p not in paths:
                paths.append(p)
    # Si el repo existe en disco con cmd/client, filtramos a las rutas que existan de verdad.
    if repo_dir and os.path.isdir(os.path.join(repo_dir, "cmd/client")):
        existing = [p for p in paths if os.path.exists(os.path.join(repo_dir, p))]
        if existing:
            return existing
    return paths


def build_prompt(cfg: Config, issue: dict, decisions: list[str] | None = None) -> str:
    n = issue["number"]
    comments = issue.get("comments") or []
    decisions = list(decisions or [])
    open_decisions = [] if decisions else detectar_decisiones_abiertas(issue)
    wiring_points = sugerir_puntos_de_cableado(issue, cfg.repo_dir)
    lines = [
        f"Resolve GitHub issue #{n} of the repository {cfg.repo} (a Go game using raylib-go).",
        "",
        f"# Issue #{n}: {issue.get('title', '')}",
        "",
        (issue.get("body") or "(sin descripcion)").strip()[:8000],
    ]
    if comments:
        lines += ["", "## Comments on the issue"]
        for c in comments[-15:]:
            author = (c.get("author") or {}).get("login", "?")
            lines.append(f"- {author}: {(c.get('body') or '').strip()[:2000]}")
    if decisions:
        lines += [
            "",
            "## Binding decisions from Samuel (MUST apply these)",
            "Samuel has already made the following binding decision(s). Apply them directly in code, docs, and tests, "
            "remove any related `TODO(Samuel)` comments, and do NOT leave them unresolved:",
            *[f"- {d}" for d in decisions],
        ]
    elif open_decisions:
        lines += [
            "",
            "## Open decisions reserved for Samuel (DO NOT decide these yourself)",
            "The issue explicitly reserves the following decision(s) for Samuel. Do NOT invent a final default or value; "
            "leave a clear `// TODO(Samuel): ...` comment in code/docs and mention it in your summary:",
            *[f"- {d}" for d in open_decisions],
        ]
    if wiring_points:
        lines += [
            "",
            "## Wiring requirement (in-game effect)",
            "This issue asks for an in-game effect. Do NOT stop at adding helper/API functions or flags in `pkg/`. "
            "You MUST wire the change at the real point of use in the game ("
            + ", ".join(f"`{p}`" for p in wiring_points)
            + ") so the effect actually works end-to-end when playing, and cover the wired behavior with tests.",
        ]
    conv = read_conventions(cfg.repo_dir)
    if conv:
        lines += ["", "## Repository conventions (follow them)", conv]
    lines += [
        "",
        "## Rules",
        "- Make the smallest change that solves the issue; keep the existing code style and language.",
        "- Do NOT reformat untouched lines or files, and preserve each file's original line endings (CRLF stays CRLF, LF stays LF).",
        "- Only touch files and functions strictly needed for the issue; strictly respect any 'Fuera de alcance' / 'Out of scope' section.",
        "- Do NOT loosen existing validations, error checks, or tests unless the issue explicitly asks for it.",
        "- Every new exported Go function or method you add should be used by production code (not only from *_test.go). If a helper ends up unused, DELETE it; never force existing, working code to call it.",
        "- Format touched Go files with standard `gofmt` style.",
        "- Never choose defaults or product values that the issue says Samuel decides ('lo decide Samuel', 'a definir', etc.) unless Samuel's binding decisions are given above; otherwise leave a TODO(Samuel) and report it.",
        "- Add or update Go tests when it makes sense.",
        "- The code must compile and `go test ./...` must pass (CGO is enabled, raylib build deps are installed).",
        "- Do not modify .github/workflows, go.mod/go.sum unless strictly necessary, and do not add binary files.",
        "- Do not run git commands that push, and do not touch the main branch.",
        "- When done, reply with a short plain-text summary (in Spanish, NO raw code or diffs) of what you changed and why.",
    ]
    return "\n".join(lines)


def build_decision_prompt(cfg: Config, issue: dict, decisions: list[str], files: list[str]) -> str:
    """Arma el prompt para aplicar decisiones de Samuel sobre una rama/PR que ya existe."""
    n = issue["number"]
    title = (issue.get("title") or "").strip()
    wiring_points = sugerir_puntos_de_cableado(issue, cfg.repo_dir)
    lines = [
        f"Continue working on the existing branch for GitHub issue #{n}: {title}.",
        "Samuel has provided binding decisions to finalize this PR. Apply them directly in the repository files, "
        "remove any related `TODO(Samuel)` comments, update docs/tests, and make sure the change is wired end-to-end.",
        "",
        "## Binding decisions from Samuel (MUST apply these)",
        *[f"- {d}" for d in decisions],
    ]
    if wiring_points:
        lines += [
            "",
            "## Wiring requirement (in-game effect)",
            "Ensure the behavior is wired at the actual point of use in the game ("
            + ", ".join(f"`{p}`" for p in wiring_points)
            + "), not only in `pkg/` helpers, and add/update tests verifying the wired behavior.",
        ]
    if files:
        lines += ["", "## Files added to chat", *[f"- `{f}`" for f in files]]
    lines += [
        "",
        "## Rules",
        "- Do NOT reformat untouched lines or change original line endings (CRLF stays CRLF, LF stays LF).",
        "- Do NOT loosen existing validations or unrelated tests.",
        "- The relevant files are already added to the chat; edit them directly.",
        "- Reply with a short plain-text summary in Spanish (NO raw code or diffs) of what you changed.",
    ]
    return "\n".join(lines)



def build_fix_prompt(cfg: Config, issue: dict, failed_step: str, output: str, files: list[str]) -> str:
    """Arma el prompt de correccion con contexto del issue, paso fallido, fallos concretos y archivos."""
    n = issue["number"]
    title = (issue.get("title") or "").strip()
    body = (issue.get("body") or "").strip()[:1500]
    _, fail_blocks, fail_pkgs = extraer_fallos_go_test(output or "")
    lines = [
        f"The verification step `{failed_step}` failed for issue #{n}: {title}.",
        "Fix the code directly in the repository files so that `go vet ./...`, `go test ./...`, "
        "and `go build ./cmd/client` pass.",
        "Do not delete or weaken tests just to make them pass unless the issue explicitly changes that behavior.",
        "Do not reformat untouched lines or change original line endings (CRLF/LF).",
        "The relevant files are already added to the chat; edit them directly instead of asking to add files.",
    ]
    if body:
        lines += ["", "## Issue summary", body]
    if files:
        lines += ["", "## Files added to chat", *[f"- `{f}`" for f in files]]
    if fail_pkgs or fail_blocks:
        lines += ["", "## Concrete test failures"]
        if fail_pkgs:
            lines += ["Failing package(s):", *[f"- `{p}`" for p in fail_pkgs]]
        if fail_blocks:
            lines += ["", "```", "\n\n".join(fail_blocks)[:4000], "```"]
    lines += [
        "",
        f"## Failing output (`{failed_step}`)",
        "```",
        tail(output or "(sin salida)", cfg.log_chars).strip(),
        "```",
    ]
    return "\n".join(lines)




def build_wiring_prompt(cfg: Config, issue: dict, unused: list[dict], files: list[str],
                        decisions: list[str] | None = None) -> str:
    """Prompt para cablear simbolos sin uso SOLO cuando el issue o una decision pide usarlos.

    Por que es estricto: en el PR #287 el pedido de cableado hizo que Aider conectara
    TracksForScene (muerta) dentro de initMusic, reemplazando un filtro que funcionaba.
    Por eso prohibimos reemplazar llamadas existentes y permitimos borrar si no hay lugar seguro."""
    n = issue["number"]
    wiring_points = sugerir_puntos_de_cableado(issue, cfg.repo_dir)
    lines = [
        f"The implementation for issue #{n} ({(issue.get('title') or '').strip()}) compiles and passes tests, "
        "but some NEW exported Go symbols are never used by the game outside *_test.go files.",
        "The issue or Samuel's decisions explicitly ask for these symbols to be used, so wire them in.",
        "",
        "## Symbols that must be used",
        *[f"- {x['name']} declared in {x['file']}" for x in unused],
        "",
        "## What to do",
        "- Add the missing call so the symbol is used by production code that the game actually runs.",
        "- NEVER replace, remove or bypass an existing call or code path that already works. "
        "Only ADD the new usage; keep every existing call exactly as it is.",
        "- Do not make dead code call other dead code: a call from another unused new symbol does not count.",
        "- If the only way to use the symbol would be to replace working code, do NOT wire it; leave the working code untouched.",
        "- Do not just add tests or comments that mention the symbol.",
        "- Do NOT reformat untouched lines or change original line endings (CRLF/LF).",
        "- Keep go vet ./..., go test ./... and go build ./cmd/client passing.",
    ]
    if wiring_points:
        lines.append("- Likely wiring points for this issue: " + ", ".join(wiring_points) + ".")
    if decisions:
        lines += ["", "## Binding decisions from Samuel (MUST keep these applied)", *[f"- {d}" for d in decisions]]
    if files:
        lines += ["", "## Files added to chat", *[f"- {f}" for f in files]]
    lines += ["", "Reply with a short plain-text summary in Spanish (NO raw code or diffs) of what you changed."]
    return "\n".join(lines)


def build_delete_unused_prompt(cfg: Config, issue: dict, unused: list[dict], files: list[str],
                               decisions: list[str] | None = None) -> str:
    """Prompt de respaldo: borrar simbolos nuevos sin uso cuando el borrado automatico no alcanzo.

    La regla por defecto es borrar, no cablear: un simbolo nuevo que nadie usa es codigo muerto."""
    n = issue["number"]
    lines = [
        f"The implementation for issue #{n} ({(issue.get('title') or '').strip()}) compiles and passes tests, "
        "but some NEW Go symbols introduced by this branch are never used by production code.",
        "Unused new code is dead code. DELETE it. Do NOT make existing code call it.",
        "",
        "## Unused new symbols to delete",
        *[f"- {x['name']} declared in {x['file']}" for x in unused],
        "",
        "## What to do",
        "- Delete each unused symbol, plus new helpers, struct fields, variables and tests that only exist for it.",
        "- Do NOT add calls to these symbols from existing code, and do NOT replace any existing call with them.",
        "- Do NOT delete or modify code that already existed on the base branch and is used.",
        "- Remove imports that become unused.",
        "- Do NOT reformat untouched lines or change original line endings (CRLF/LF).",
        "- Keep go vet ./..., go test ./... and go build ./cmd/client passing.",
    ]
    if decisions:
        lines += ["", "## Binding decisions from Samuel (MUST keep these applied)", *[f"- {d}" for d in decisions]]
    if files:
        lines += ["", "## Files added to chat", *[f"- {f}" for f in files]]
    lines += ["", "Reply with a short plain-text summary in Spanish (NO raw code or diffs) of what you changed."]
    return "\n".join(lines)


# r13.2: instruccion extra para cuando Aider respondio solo con prosa y no edito nada.
INSTRUCCION_EDITAR_ARCHIVOS = """

## IMPORTANT: you must edit the files now
Your previous reply did not modify any file: you only described the changes in prose.
This time you MUST apply every requested change by editing the repository files with
SEARCH/REPLACE edit blocks (the diff edit format), one block per change.
Do NOT just describe, list or summarize the changes. Do NOT answer with a plan.
If a decision needs a new file, create it with an edit block too.
"""


def con_instruccion_de_editar(message: str) -> str:
    """Devuelve el mismo prompt con la instruccion extra que exige bloques de edicion."""
    return message.rstrip() + "\n" + INSTRUCCION_EDITAR_ARCHIVOS
