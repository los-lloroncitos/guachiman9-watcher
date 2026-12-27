"""Integración con Aider y el proxy OpenAI-compatible (4Geeks / modelo local).

Armado del comando de Aider (`--edit-format diff`, sin clave en argumentos), ejecución
controlada con timeout, registro de tokens/costo por llamada y validación del resumen final."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

from . import config, prompts
from .config import AgentError, Config, Deadline, log, now_local, redact, tail
from .git_ops import changed_files
from .postproceso import postprocesar_cambios_aider
from . import trazas

# ---------------------------------------------------------------- LLM: URL y modelos

def normalize_api_base(base: str) -> str:
    """Aider usa litellm, que llama a {base}/chat/completions.

    La API compatible con OpenAI vive bajo /v1, asi que agregamos /v1 si falta.
    Asi da igual que el usuario escriba https://llm.4geeks.ai o https://llm.4geeks.ai/v1.
    """
    base = (base or "").strip().rstrip("/")
    if not base:
        base = "https://llm.4geeks.ai"
    if not re.search(r"/v\d+$", base):
        base += "/v1"
    return base


def models_url(base: str) -> str:
    return normalize_api_base(base) + "/models"


def list_models(cfg: Config) -> int:
    url = models_url(cfg.api_base)
    log(cfg, f"consultando modelos disponibles en {url}")
    headers = {"Accept": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        hint = " (falta OPENAI_API_KEY o no es valida)" if e.code in (401, 403) else ""
        log(cfg, f"el proxy respondio HTTP {e.code}{hint}")
        return 1
    except Exception as e:
        log(cfg, f"no pude consultar el proxy: {redact(str(e))}")
        return 1
    items = data.get("data", data) if isinstance(data, dict) else data
    ids = sorted(str(m.get("id", m)) if isinstance(m, dict) else str(m) for m in (items or []))
    if not ids:
        log(cfg, "el proxy no devolvio modelos")
        return 1
    print(f"\nModelos en {url} (para .env usa AGENT_MODEL=openai/<nombre>):\n")
    for i in ids:
        print(f"  openai/{i}")
    return 0



def aider_cmd(cfg: Config, message_file: str, files: list[str] | None = None) -> list[str]:
    cmd = [
        "aider",
        "--model", cfg.model,
        "--openai-api-base", normalize_api_base(cfg.api_base),
        "--edit-format", cfg.edit_format,  # 'diff' evita reescribir archivos enteros y rutas con prosa
        "--message-file", message_file,
        "--yes-always",            # no pregunta nada: corre sin nadie mirando
        "--no-auto-commits",       # el agente decide cuando commitear (commits WIP apenas hay cambios)
        "--no-dirty-commits",
        "--no-gitignore",          # no toca .gitignore del repo (ignoramos .aider* en .git/info/exclude)
        "--no-show-model-warnings",
        "--no-check-update",
        "--no-show-release-notes",
        "--no-analytics",
        "--no-pretty",
        "--no-stream",
        "--no-detect-urls",
        "--no-suggest-shell-commands",
        "--no-auto-lint",
    ]
    # En intentos de arreglo pasamos --file con los archivos del error y los tocados en la rama:
    # sin esto, Aider en modo no interactivo pide "agregar archivos al chat" y devuelve 0 cambios.
    seen: set[str] = set()
    for rel in files or []:
        rel = rel.strip()
        if not rel or rel in seen:
            continue
        seen.add(rel)
        cmd.extend(["--file", rel])
        if len(seen) >= 15:
            break
    return cmd



def parsear_tokens_aider(output: str) -> str:
    """Extrae las líneas `Tokens: ...` (y `Cost: ...`) del log de Aider para el reporte de corrida.

    Devuelve 'n/d' si Aider no reportó tokens (por ejemplo, proxy sin tabla de costos o corte)."""
    hits: list[str] = []
    for raw in (output or "").splitlines():
        ln = raw.strip()
        if ln.startswith("Tokens:"):
            hits.append(ln.removeprefix("Tokens:").strip())
    if not hits:
        return "n/d"
    return " | ".join(hits[-3:])


def implementar(cfg: Config, issue: dict, message: str, deadline: Deadline, intento: str,
                files: list[str] | None = None, report=None) -> str:
    """Llama a Aider con un mensaje. Devuelve la salida de Aider (sirve como resumen)."""
    if not cfg.model:
        raise AgentError("falta AGENT_MODEL en .env (usa --list-models para ver las opciones)")
    if not cfg.api_key:
        raise AgentError("falta OPENAI_API_KEY en .env")
    os.makedirs(cfg.logs_dir, exist_ok=True)
    stamp = now_local(cfg).strftime("%Y%m%d-%H%M%S")
    msg_file = os.path.join(cfg.logs_dir, f"issue-{issue['number']}-{stamp}-{intento}.md")
    with open(msg_file, "w", encoding="utf-8") as f:
        f.write(message)
    timeout = deadline.budget(cfg.aider_timeout_min)
    extra_info = f", {len(files)} archivo(s) en contexto" if files else ""
    log(cfg, f"paso 3/6 implementar: le pido a Aider ({cfg.model}) que trabaje [{intento}]{extra_info}, "
             f"maximo {int(timeout // 60)} min")
    # La clave va por variable de entorno, no por argumento: asi no aparece en la lista de procesos.
    t0 = time.monotonic()
    # Span 'aider: <intento>' en Phoenix (si las trazas estan apagadas, no cambia nada).
    with trazas.LlamadaAider(cfg, intento, archivos_contexto=len(files or [])) as llamada:
        cmd, env_trazas = llamada.comando_y_entorno(aider_cmd(cfg, msg_file, files=files))
        proc = config.run(cmd, cwd=cfg.repo_dir, timeout=timeout, extra_env={
            "OPENAI_API_KEY": cfg.api_key,
            "AIDER_OPENAI_API_KEY": cfg.api_key,
            "OPENAI_API_BASE": normalize_api_base(cfg.api_base),
            **env_trazas,
        })
        elapsed = time.monotonic() - t0
        out = redact((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else ""))
        llamada.terminar(proc.returncode, tokens_costo=parsear_tokens_aider(out))
    aider_log_path = msg_file.replace(".md", ".aider.log")
    with open(aider_log_path, "w", encoding="utf-8") as f:
        f.write(out)
    if report is not None:
        report.registrar_llamada_aider(
            etapa=intento,
            modelo=cfg.model,
            duracion_s=elapsed,
            tokens_costo=parsear_tokens_aider(out),
            log_file=os.path.basename(aider_log_path),
            prompt_file=os.path.basename(msg_file),
        )
    if proc.returncode == 124:
        raise AgentError("Aider tardo demasiado y lo corte", tail(out, cfg.log_chars))
    if proc.returncode != 0:
        raise AgentError(f"Aider termino con error (codigo {proc.returncode})", tail(out, cfg.log_chars))
    postprocesar_cambios_aider(cfg, report=report)
    changed = changed_files(cfg)
    log(cfg, f"Aider termino [{intento}]: {len(changed)} archivo(s) modificado(s)"
             + (f": {', '.join(changed[:10])}" if changed else ""))
    return out



def implementar_con_reintento_si_no_edita(cfg: Config, issue: dict, message: str, deadline: Deadline,
                                          intento: str, files: list[str] | None = None, report=None) -> str:
    """Llama a Aider y, si no modifico ningun archivo, lo reintenta UNA sola vez.

    Por que: en el PR #295 (ronda 1 de decisiones de Tito) el modelo contesto con un resumen
    en prosa de lo que "habia cambiado", sin ningun bloque SEARCH/REPLACE. Aider no tenia nada
    que aplicar y el log dijo "0 archivo(s) modificado(s)". Muchas veces el modelo si edita
    cuando se le pide explicitamente que use bloques de edicion, asi que el reintento agrega
    esa instruccion al mismo prompt. Si el reintento tampoco edita, devolvemos igual y quien
    llamo decide que hacer (la etapa de decisiones no da la ronda por buena)."""
    out = implementar(cfg, issue, message, deadline, intento, files=files, report=report)
    if changed_files(cfg):
        return out
    if deadline.remaining() <= 60:
        log(cfg, f"Aider [{intento}] no modifico ningun archivo, pero queda muy poco tiempo: no reintento")
        return out
    log(cfg, f"Aider [{intento}] no modifico ningun archivo (quizas solo describio los cambios): "
             f"reintento UNA vez pidiendo que edite con bloques SEARCH/REPLACE")
    if report is not None:
        report.registrar_postproceso(f"Aider [{intento}] no modifico archivos: reintento pidiendo bloques de edicion")
    return implementar(cfg, issue, prompts.con_instruccion_de_editar(message), deadline,
                       f"{intento}-reintento", files=files, report=report)



CODE_LINE_RE = re.compile(
    r"^\s*(?:func\s+|type\s+|var\s+|const\s+|import\s+|package\s+|if\s+|for\s+|return\s+|def\s+|class\s+|//|[\}\)\]]+;?$)"
    r"|:=\s*|\{\s*$"
)
BAD_SUMMARY_MARKERS = (
    "<<<<<<< search", "=======", ">>>>>>> replace",
    "summarizer unexpectedly failed", "traceback (most recent call last)",
)


def es_resumen_valido(text: str) -> bool:
    """Valida que el resumen de Aider sea prosa legible y no codigo crudo, diffs ni errores internos.

    En el PR #287 el summarizer de Aider fallo y dejo `dir := t.TempDir()` en 'Qué cambia para el jugador'.
    Si detectamos marcadores de diff, bloques de codigo o demasiadas lineas de codigo, lo descartamos."""
    cleaned = (text or "").strip()
    if len(cleaned) < 15:
        return False
    low = cleaned.lower()
    if any(m in low for m in BAD_SUMMARY_MARKERS):
        return False
    if "```" in cleaned:
        return False
    non_empty = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not non_empty:
        return False
    # Si la primera linea ya parece codigo (ej. 'dir := t.TempDir()'), no sirve para 'Qué cambia para el jugador'.
    if CODE_LINE_RE.search(non_empty[0]):
        return False
    code_like = sum(1 for ln in non_empty if CODE_LINE_RE.search(ln))
    if code_like / len(non_empty) > 0.30:
        return False
    return True


def resumen_desde_issue(issue: dict) -> str:
    """Construye un resumen limpio de respaldo a partir del titulo y primer parrafo del issue."""
    n = int(issue["number"])
    title = (issue.get("title") or f"issue #{n}").strip()
    body = (issue.get("body") or "").strip()
    para_lines: list[str] = []
    for raw in body.splitlines():
        ln = raw.strip()
        if not ln:
            if para_lines:
                break
            continue
        if ln.startswith("#") or ln.startswith("<!--"):
            if para_lines:
                break
            continue
        ln = re.sub(r"^[-*]\s*(?:\[[ xX]\]\s*)?", "", ln).strip()
        if ln:
            para_lines.append(ln)
            if len(" ".join(para_lines)) >= 240:
                break
    objetivo = " ".join(para_lines)[:260].strip()
    if objetivo:
        return f"Implementa #{n} ({title}): {objetivo}"
    return f"Implementa lo pedido en el issue #{n} ({title})."



def summarize_aider(output: str, issue: dict | None = None) -> str:
    """Extrae la respuesta final de Aider y valida que sea prosa legible (no codigo ni diff).

    Si Aider fallo al resumir ('summarizer unexpectedly failed') o devolvio bloques de codigo/diff,
    cae al resumen armado desde el issue (si se paso `issue`) o devuelve cadena vacia."""
    skip_prefixes = (
        "Tokens:", "Aider v", "Model:", "Git repo:", "Repo-map:", "Applied edit to",
        "Commit ", "Use /help", "Summarizer unexpectedly failed",
    )
    lines = [ln.rstrip() for ln in (output or "").splitlines()]
    lines = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith(skip_prefixes)]
    candidate = tail("\n".join(lines[-40:]), 2500).strip()
    if es_resumen_valido(candidate):
        return candidate
    return resumen_desde_issue(issue) if issue else ""


