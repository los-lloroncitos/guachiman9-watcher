#!/usr/bin/env python3
"""guachiman9 agente de issues.

Un agente de codigo que corre en Docker en la Mac mini y usa Aider (un asistente
de programacion de terminal) conectado al proxy LLM de 4Geeks.

El ciclo, en una frase: busca un issue marcado con `agente`, crea una rama
`agente/<n>-<slug>`, le pide a Aider que lo resuelva, verifica con `go test`,
abre un PR y vigila su CI. Tito lo revisa despues.

Cada paso del ciclo es una funcion con el mismo nombre que el paso
(buscar_issue, preparar_rama, implementar, verificar, abrir_pr, vigilar_ci),
para que se pueda leer el codigo siguiendo el flujo.

Solo usa la biblioteca estandar de Python (Aider, gh, git y go son programas externos).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

# Labels que usa el agente como "semaforo" para no tomar dos veces el mismo issue.
LABEL_TODO = "agente"
LABEL_DOING = "agente:en-curso"
LABEL_PR = "agente:pr-abierto"
LABEL_FAIL = "agente:fallo"
LABEL_DEFS = {
    LABEL_TODO: ("5319E7", "Issue para que lo desarrolle el agente local"),
    LABEL_DOING: ("FBCA04", "El agente local lo esta desarrollando"),
    LABEL_PR: ("0E8A16", "El agente local abrio un PR para este issue"),
    LABEL_FAIL: ("B60205", "El agente local no pudo resolverlo"),
}

BRANCH_PREFIX = "agente/"
GIT_NAME = "guachiman9-agente"
GIT_EMAIL = "guachiman9-agente@users.noreply.github.com"

# Archivos que Aider deja en el repo y que nunca deben entrar en un commit.
AIDER_JUNK = [":(exclude).aider*", ":(exclude)**/.aider*"]

FAIL_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "error"}
OK_CONCLUSIONS = {"success", "neutral", "skipped"}

CONV_RE = re.compile(
    r"^(feat|fix|docs|chore|refactor|test|perf|assets|style|ci|build|audio|look"
    r"|enhancement|feature|bug|bugfix|hotfix|ui|gameplay|fx|anim|tech-debt)(\([^)]+\))?!?:\s*",
    re.I,
)


class AgentError(Exception):
    """Falla esperable de un paso. `log` guarda la salida que explica por que."""

    def __init__(self, reason: str, log_text: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.log_text = log_text


class SafetyError(AgentError):
    """Algo iba a violar una regla de seguridad (tocar main, force-push, otra rama)."""


# ---------------------------------------------------------------- Configuracion

def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name) or default)
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    raw = env(name)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "si")


class Config:
    def __init__(self) -> None:
        self.repo = env("REPO", "los-lloroncitos/guachiman9")
        self.poll_minutes = float(env("POLL_MINUTES", "15") or 15)
        self.active_hours = env("ACTIVE_HOURS", "09-24")
        self.tz_name = env("TZ_NAME", "America/Argentina/Buenos_Aires")
        self.data_dir = env("DATA_DIR", "/data")
        # LLM: proxy de 4Geeks (compatible con OpenAI).
        self.api_base = env("OPENAI_API_BASE", "https://llm.4geeks.ai").rstrip("/")
        self.api_key = env("OPENAI_API_KEY")
        self.model = env("AGENT_MODEL")
        # Formato de edicion para Aider. Usamos 'diff' (bloques SEARCH/REPLACE) por defecto:
        # con prefijos de proxy (openai/online/openrouter/...), Aider no reconoce el modelo
        # y cae en 'whole', donde el modelo reescribe archivos enteros y cualquier prosa antes
        # de un bloque de codigo puede interpretarse como nombre de archivo. Con 'diff' edita
        # solo los fragmentos necesarios, evita nombres basura y gasta menos tokens.
        self.edit_format = env("AGENT_EDIT_FORMAT", "diff")
        # Limites de costo: cuantos issues por dia y cuanto tiempo como maximo por issue.
        self.max_issues_per_day = env_int("MAX_ISSUES_PER_DAY", 3)
        self.issue_timeout_min = env_int("ISSUE_TIMEOUT_MINUTES", 45)
        self.aider_timeout_min = env_int("AIDER_TIMEOUT_MINUTES", 15)
        self.test_timeout_min = env_int("TEST_TIMEOUT_MINUTES", 10)
        self.max_fix_iterations = env_int("MAX_FIX_ITERATIONS", 2)
        self.max_ci_attempts = env_int("MAX_CI_ATTEMPTS", 2)
        self.ci_wait_min = env_int("CI_WAIT_MINUTES", 20)
        self.log_chars = env_int("AGENT_LOG_CHARS", 6000)
        # Smoke test local (xvfb) antes de abrir el PR, igual que el workflow "Smoke test" del CI.
        self.smoke_enabled = env_bool("AGENT_SMOKE", True)
        self.base_branch = env("BASE_BRANCH", "main")
        # Regla del equipo: no acumular mas de 5 PRs abiertos sin revisar/mergear.
        self.max_open_prs = env_int("MAX_OPEN_PRS", 5)
        # Regla del equipo: no dejar comentarios en GitHub por defecto; el estado se
        # comunica con labels y con el cuerpo del PR. Si alguien los quiere, AGENT_COMMENTS=true.
        self.comments_enabled = env_bool("AGENT_COMMENTS", False)
        # Tests que fallan solo por el entorno headless del contenedor (no en CI ni en local):
        # si son los UNICOS fallos de go test, no mandan el PR a borrador; se anota en el PR y el CI decide.
        raw_known = env("AGENT_KNOWN_ENV_FAILURES", "TestHeadlessDemoFinishes")
        self.known_env_failures: set[str] = {t.strip() for t in raw_known.split(",") if t.strip()}

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)

    @property
    def agent_dir(self) -> str:
        return os.path.join(self.data_dir, "agent")

    @property
    def repo_dir(self) -> str:
        return os.path.join(self.agent_dir, "repo")

    @property
    def state_path(self) -> str:
        return os.path.join(self.agent_dir, "state.json")

    @property
    def logs_dir(self) -> str:
        return os.path.join(self.agent_dir, "logs")

    @property
    def decisiones_dir(self) -> str:
        return os.path.join(self.agent_dir, "decisiones")


def now_local(cfg: Config) -> dt.datetime:
    return dt.datetime.now(cfg.tz)


def redact(text: str) -> str:
    """Saca secretos de cualquier texto antes de loguearlo o comentarlo en GitHub."""
    if not text:
        return text
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "AIDER_OPENAI_API_KEY"):
        val = os.environ.get(name, "")
        if val and len(val) >= 6:
            text = text.replace(val, "***")
    # Tokens de GitHub y claves tipo sk-... aunque vengan de otro lado.
    text = re.sub(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})", "***", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}", "***", text)
    text = re.sub(r"(https://)[^/@\s]+@", r"\1***@", text)  # credenciales en URLs
    return text


def log(cfg: Config, msg: str) -> None:
    """Imprime y ademas guarda en data/agent/logs/agente-AAAAMMDD.log.

    Con `docker compose run --rm` el contenedor se borra al terminar y sus logs de Docker tambien;
    el archivo queda en el volumen para revisar despues que paso.
    """
    now = now_local(cfg)
    line = f"[{now.strftime('%Y-%m-%d %H:%M:%S %Z')}] {redact(msg)}"
    print(line, flush=True)
    try:
        os.makedirs(cfg.logs_dir, exist_ok=True)
        with open(os.path.join(cfg.logs_dir, f"agente-{now.strftime('%Y%m%d')}.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass  # loguear nunca debe tirar abajo al agente


def tail(text: str, chars: int) -> str:
    text = text or ""
    return text if len(text) <= chars else "...\n" + text[-chars:]


def parse_active_hours(spec: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", spec or "")
    if not m:
        return 0, 24
    return int(m.group(1)), int(m.group(2))


def in_active_hours(cfg: Config, when: dt.datetime | None = None) -> bool:
    start, end = parse_active_hours(cfg.active_hours)
    h = (when or now_local(cfg)).hour
    if start == end or (start == 0 and end >= 24):
        return True
    if start < end:
        return start <= h < end
    return h >= start or h < end  # rango que cruza medianoche


# ---------------------------------------------------------------- Procesos externos

class Deadline:
    """Reloj del issue: cada comando recibe como maximo el tiempo que le queda al issue.

    Asi un Aider colgado no puede pasarse del timeout por issue."""

    def __init__(self, minutes: float) -> None:
        self.end = time.monotonic() + minutes * 60

    def remaining(self) -> float:
        return self.end - time.monotonic()

    def budget(self, step_minutes: float) -> float:
        left = self.remaining()
        if left <= 5:
            raise AgentError(f"se agoto el tiempo maximo por issue")
        return min(left, step_minutes * 60)


def run(cmd: list[str], cwd: str | None = None, timeout: float = 600,
        extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Ejecuta un programa y devuelve el resultado (sin lanzar excepcion si falla).

    Si se pasa del tiempo, mata todo el grupo de procesos: Aider y `go test` lanzan hijos.
    """
    envp = dict(os.environ)
    if extra_env:
        envp.update(extra_env)
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=envp, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", start_new_session=True,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"no encuentro el programa {cmd[0]}")
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return subprocess.CompletedProcess(cmd, 124, out or "", (err or "") + f"\n[timeout tras {int(timeout)} s]")


def git(cfg: Config, *args: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
    proc = run(["git", *args], cwd=cfg.repo_dir, timeout=timeout)
    if check and proc.returncode != 0:
        raise AgentError(f"git {args[0]} fallo", redact((proc.stderr or proc.stdout).strip()))
    return proc


def gh_json(args: list[str], timeout: float = 90):
    proc = run(["gh", *args], timeout=timeout)
    if proc.returncode != 0:
        raise AgentError(f"gh {' '.join(args[:2])} fallo", redact(proc.stderr.strip()[:500]))
    return json.loads(proc.stdout or "null")


def gh_ok(cfg: Config, args: list[str], what: str, timeout: float = 90) -> bool:
    """Comando de gh que puede fallar sin romper todo (por ejemplo, labels sin permiso)."""
    proc = run(["gh", *args], timeout=timeout)
    if proc.returncode != 0:
        log(cfg, f"aviso: no pude {what}: {redact(proc.stderr.strip()[:200])}")
        return False
    return True


# ---------------------------------------------------------------- Estado

def load_state(cfg: Config) -> dict:
    try:
        with open(cfg.state_path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"days": {}, "watching": [], "current": None}


def save_state(cfg: Config, state: dict) -> None:
    os.makedirs(cfg.agent_dir, exist_ok=True)
    tmp = cfg.state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, cfg.state_path)


def issues_today(cfg: Config, state: dict) -> int:
    return int((state.get("days") or {}).get(now_local(cfg).strftime("%Y-%m-%d"), 0))


def count_issue_today(cfg: Config, state: dict) -> None:
    day = now_local(cfg).strftime("%Y-%m-%d")
    days = state.setdefault("days", {})
    days[day] = int(days.get(day, 0)) + 1
    # Guardamos solo los ultimos dias.
    for old in sorted(days)[:-7]:
        days.pop(old, None)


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


# ---------------------------------------------------------------- Labels

def ensure_labels(cfg: Config, dry_run: bool) -> None:
    """Crea los labels del agente si faltan. Si el token no puede, seguimos igual."""
    if dry_run:
        return
    try:
        existing = {l["name"] for l in gh_json(["label", "list", "-R", cfg.repo, "--limit", "200", "--json", "name"]) or []}
    except AgentError as e:
        log(cfg, f"aviso: no pude listar labels ({e.reason}); sigo sin crearlos")
        return
    for name, (color, desc) in LABEL_DEFS.items():
        if name not in existing:
            if gh_ok(cfg, ["label", "create", name, "-R", cfg.repo, "--color", color, "--description", desc], f"crear el label {name}"):
                log(cfg, f"cree el label '{name}'")


def set_labels(cfg: Config, number: int, add: list[str], remove: list[str], dry_run: bool) -> None:
    if dry_run:
        log(cfg, f"[dry-run] no cambio labels del issue #{number} (agregar {add or '-'}, quitar {remove or '-'})")
        return
    for lab in add:
        gh_ok(cfg, ["issue", "edit", str(number), "-R", cfg.repo, "--add-label", lab], f"agregar '{lab}' al issue #{number}")
    for lab in remove:
        gh_ok(cfg, ["issue", "edit", str(number), "-R", cfg.repo, "--remove-label", lab], f"quitar '{lab}' del issue #{number}")


def comment_issue(cfg: Config, number: int, body: str, dry_run: bool) -> None:
    body = redact(body)
    if not cfg.comments_enabled:
        log(cfg, f"[sin comentarios] AGENT_COMMENTS=false: no comento en el issue #{number} (el estado queda en labels/PR)")
        return
    if dry_run:
        log(cfg, f"[dry-run] no comento en el issue #{number}. Comentario que hubiera dejado:\n{body}")
        return
    gh_ok(cfg, ["issue", "comment", str(number), "-R", cfg.repo, "--body", body], f"comentar en el issue #{number}")


def comment_pr(cfg: Config, number: int, body: str, dry_run: bool) -> None:
    body = redact(body)
    if not cfg.comments_enabled:
        log(cfg, f"[sin comentarios] AGENT_COMMENTS=false: no comento en el PR #{number} (el estado queda en el PR/labels)")
        return
    if dry_run:
        log(cfg, f"[dry-run] no comento en el PR #{number}. Comentario que hubiera dejado:\n{body}")
        return
    gh_ok(cfg, ["pr", "comment", str(number), "-R", cfg.repo, "--body", body], f"comentar en el PR #{number}")



# ---------------------------------------------------------------- Checkpoints por issue
#
# Un checkpoint es la "foto" del avance de un issue: que etapas ya se completaron, en que rama
# y cuantas veces se intento. Se guarda en data/agent/state/issue-<n>.json despues de CADA etapa.
# Si el contenedor se corta, la proxima corrida lee ese archivo y sigue desde ahi en vez de
# empezar de cero (y gastar tokens de nuevo).

# Orden de las etapas. Sirve para saber "hasta donde llego" y para narrarlo en el resumen.
STAGES = ["claimed", "cloned", "branch_ready", "aider_done", "committed", "tests_run",
          "pushed", "pr_opened", "ci_checked", "done"]
# Estados finales: un checkpoint terminado ya no se retoma.
FINAL_STATUSES = {"done", "failed", "sin_cambios"}


class Interrupted(BaseException):
    """El proceso recibio SIGTERM/SIGINT (por ejemplo `docker stop` o Ctrl+C).

    Hereda de BaseException (como KeyboardInterrupt) para que un `except Exception` cualquiera
    no la trague sin querer: tiene que llegar hasta el manejador que guarda el trabajo."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"recibi la senal {signal.Signals(signum).name}")
        self.signum = signum


# Estado global minimo para las senales: si estamos "rescatando" trabajo, una segunda senal
# no debe cortar el rescate a la mitad.
_SIGNALS = {"rescue": False}


def _on_signal(signum: int, _frame) -> None:
    if _SIGNALS["rescue"]:
        return
    raise Interrupted(signum)


def install_signal_handlers() -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass  # por ejemplo, si no estamos en el hilo principal


def checkpoints_dir(cfg: Config) -> str:
    return os.path.join(cfg.agent_dir, "state")


def checkpoint_path(cfg: Config, number: int, dry_run: bool = False) -> str:
    # El dry-run usa su propio archivo: asi una prueba local nunca hace que una corrida real
    # crea que ya hizo etapas que en realidad no publico (push/PR).
    suffix = ".dry" if dry_run else ""
    return os.path.join(checkpoints_dir(cfg), f"issue-{number}{suffix}.json")


def write_json_atomic(path: str, data: dict) -> None:
    """Escribe a un temporal y lo renombra: si nos cortan a mitad de escritura,
    el archivo anterior queda intacto (rename es atomico en el mismo disco)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_checkpoint(cfg: Config, number: int, dry_run: bool = False) -> dict | None:
    try:
        with open(checkpoint_path(cfg, number, dry_run), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_checkpoint(cfg: Config, cp: dict, dry_run: bool = False) -> None:
    cp["updated"] = now_local(cfg).isoformat(timespec="seconds")
    try:
        write_json_atomic(checkpoint_path(cfg, int(cp["issue"]), dry_run), cp)
    except OSError as e:
        log(cfg, f"aviso: no pude guardar el checkpoint del issue #{cp.get('issue')}: {e}")


def new_checkpoint(cfg: Config, issue: dict) -> dict:
    return {
        "issue": int(issue["number"]),
        "title": issue.get("title", ""),
        "branch": "",
        "attempts": 0,
        "status": "in_progress",
        "stages": {},
        "created": now_local(cfg).isoformat(timespec="seconds"),
    }


def mark_stage(cfg: Config, cp: dict, stage: str, dry_run: bool = False, **info) -> None:
    """Anota una etapa completada (con hora) y guarda el checkpoint en el acto."""
    cp.setdefault("stages", {})[stage] = now_local(cfg).isoformat(timespec="seconds")
    cp.update(info)
    save_checkpoint(cfg, cp, dry_run)
    log(cfg, f"checkpoint: etapa '{stage}' guardada ({os.path.relpath(checkpoint_path(cfg, int(cp['issue']), dry_run), cfg.data_dir)})")


def stage_done(cp: dict, stage: str) -> bool:
    return stage in (cp.get("stages") or {})


def ultima_etapa(cp: dict | None) -> str:
    done = [s for s in STAGES if cp and s in (cp.get("stages") or {})]
    return done[-1] if done else "ninguna"


def discard_checkpoint(cfg: Config, number: int, dry_run: bool = False) -> None:
    try:
        os.remove(checkpoint_path(cfg, number, dry_run))
        log(cfg, f"--restart: borre el checkpoint del issue #{number}")
    except FileNotFoundError:
        pass


def list_checkpoints(cfg: Config, dry_run: bool = False) -> list[dict]:
    out = []
    try:
        names = sorted(os.listdir(checkpoints_dir(cfg)))
    except FileNotFoundError:
        return out
    for name in names:
        m = re.fullmatch(r"issue-(\d+)(\.dry)?\.json", name)
        if not m or bool(m.group(2)) != dry_run:
            continue
        cp = load_checkpoint(cfg, int(m.group(1)), dry_run)
        if cp:
            out.append(cp)
    return out


def issue_log_files(cfg: Config, number: int) -> list[str]:
    """Nombres de los prompts y logs de Aider de este issue, para citarlos en el PR."""
    try:
        names = sorted(os.listdir(cfg.logs_dir))
    except FileNotFoundError:
        return []
    return [n for n in names if n.startswith(f"issue-{number}-")]

# ---------------------------------------------------------------- Paso 1: buscar_issue

def open_agent_branches(cfg: Config) -> dict[int, list[str]]:
    """PRs abiertos cuya rama empieza con agente/<n>-, agrupados por numero de issue."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,headRefName"]) or []
    found: dict[int, list[str]] = {}
    for pr in prs:
        m = re.match(r"^agente/(\d+)-", pr.get("headRefName") or "")
        if m:
            found.setdefault(int(m.group(1)), []).append(pr["headRefName"])
    return found


def contar_prs_abiertos(cfg: Config) -> int:
    """Cuenta los PRs abiertos en el repo para respetar el tope del equipo (MAX_OPEN_PRS, default 5).

    En los-lloroncitos/guachiman9 el agente usa la cuenta de Samuel y la regla del equipo limita
    los PRs abiertos simultaneos para no saturar las revisiones de Tito. Contamos todos los PRs
    abiertos del repo (en la practica, los de la cuenta del autor) antes de tomar un issue nuevo."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,author,headRefName"]) or []
    return len(prs)


def es_retomable(cfg: Config, number: int, dry_run: bool = False) -> bool:
    """Un issue esta 'a medias' si tiene un checkpoint sin terminar.

    Antes, un issue con `agente:en-curso` quedaba trabado para siempre si el contenedor
    se cortaba. Ahora, si hay checkpoint, lo retomamos desde la ultima etapa guardada.
    Tambien es retomable un checkpoint que quedo en 'failed' pero SIN etapa 'done' ni PR
    abierto (por ejemplo si fallo durante el rescate antes de poder commitear o abrir PR)."""
    cp = load_checkpoint(cfg, number, dry_run)
    if not cp or not cp.get("stages"):
        return False
    status = cp.get("status")
    if status in ("done", "sin_cambios"):
        return False
    if status == "failed" and (stage_done(cp, "done") or cp.get("pr")):
        return False
    return True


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


def buscar_issue(cfg: Config, only: int | None = None, dry_run: bool = False,
                 restart: bool = False, decisions: list[str] | None = None) -> dict | None:
    """Elige UN issue, con prioridad para los que quedaron a medias (retomables).

    Candidato nuevo: abierto, con label `agente`, sin `agente:en-curso`/`agente:pr-abierto`
    y sin un PR abierto desde una rama agente/<n>-*.
    Retomable: tiene checkpoint sin terminar (y no un PR ya abierto), aunque tenga `agente:en-curso`.
    Con `only`, toma ese issue puntual (salvo que ya tenga `agente:pr-abierto` y su checkpoint este terminado)."""
    issues = gh_json(["issue", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                      "--json", "number,title,labels,createdAt"]) or []
    with_pr = open_agent_branches(cfg)
    retomables, nuevos = [], []
    for it in issues:
        n = int(it["number"])
        labels = {l["name"] for l in it.get("labels") or []}
        if only is not None:
            if n != only:
                continue
        elif LABEL_TODO not in labels:
            continue

        if not restart and es_retomable(cfg, n, dry_run):
            cp = load_checkpoint(cfg, n, dry_run) or {}
            if LABEL_PR in labels and cp.get("pr"):
                log(cfg, f"issue #{n}: ya tiene PR y su checkpoint esta terminado, lo salteo")
                continue
            log(cfg, f"issue #{n}: quedo a medias en un intento anterior (checkpoint en "
                     f"'{ultima_etapa(cp)}'); lo retomo desde ahi")
            it = {**it, "_resume": True}
            retomables.append(it)
            continue

        if only is None and LABEL_FAIL in labels and not restart:
            # Si fallo, no lo reintentamos solos: alguien tiene que revisar y sacar el label.
            log(cfg, f"issue #{n}: tiene '{LABEL_FAIL}', espero a que alguien lo revise y saque ese label")
            continue
        if LABEL_DOING in labels and not restart:
            log(cfg, f"issue #{n}: tiene '{LABEL_DOING}' pero no hay checkpoint para retomar; "
                     f"lo salteo (usa --issue {n} --restart para empezarlo de cero)")
            continue
        if only is not None and not restart:
            decs = cargar_decisiones_samuel(cfg, n, decisions)
            if decs and n in with_pr:
                branch = with_pr[n][0]
                log(cfg, f"issue #{n}: ya tiene PR abierto en rama '{branch}' y hay {len(decs)} decision(es) de Samuel; "
                         f"continuo sobre ese PR para aplicarlas")
                retomables.append({**it, "_resume": True, "_continue_branch": branch})
                continue
        if LABEL_PR in labels and not restart:
            log(cfg, f"issue #{n}: ya tiene '{LABEL_PR}', lo salteo")
            continue
        if n in with_pr and not restart:
            log(cfg, f"issue #{n}: ya hay un PR abierto desde {with_pr[n][0]}, lo salteo")
            continue
        nuevos.append(it)

    # Primero lo que quedo a medias: terminar cuesta menos que empezar de cero.
    grupo = retomables or nuevos
    if only is not None and not grupo:
        if not any(int(i["number"]) == only for i in issues):
            log(cfg, f"el issue #{only} no existe o no esta abierto")
        return None
    if not grupo:
        return None
    # El mas viejo primero: orden de llegada.
    grupo.sort(key=lambda i: (i.get("createdAt") or "", int(i["number"])))
    chosen = grupo[0]
    log(cfg, f"paso 1/6 buscar_issue: elegi el issue #{chosen['number']} '{chosen.get('title', '')}' "
             f"({len(grupo)} candidato(s){', retomando' if chosen.get('_resume') else ''})")
    full = gh_json(["issue", "view", str(chosen["number"]), "-R", cfg.repo,
                    "--json", "number,title,body,labels,comments,url"])
    if chosen.get("_resume"):
        full["_resume"] = True
    if chosen.get("_continue_branch"):
        full["_continue_branch"] = chosen["_continue_branch"]
    return full


# ---------------------------------------------------------------- Paso 2: preparar_rama

def slugify(title: str, max_len: int = 40) -> str:
    t = CONV_RE.sub("", title or "")
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode("ascii").lower()
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    t = t[:max_len].rstrip("-")
    return t or "issue"


def branch_name(number: int, title: str) -> str:
    return f"{BRANCH_PREFIX}{number}-{slugify(title)}"


def assert_agent_branch(branch: str) -> None:
    """Regla de seguridad: solo trabajamos y pusheamos ramas con prefijo agente/."""
    if not branch.startswith(BRANCH_PREFIX) or branch in ("main", "master") or ".." in branch:
        raise SafetyError(f"la rama '{branch}' no es una rama del agente; no la toco")


AIDER_EXCLUDE_PATTERNS = [
    ".aider*",
    ".aider.chat.history.md",
    ".aider.input.history",
    ".aider.tags.cache.v4/",
]


def ensure_git_exclude(cfg: Config) -> None:
    """Agrega los archivos temporales de Aider a .git/info/exclude del clon.

    Usamos .git/info/exclude en vez de .gitignore para no ensuciar el diff del repo
    y garantizar que .aider* nunca entre en un commit."""
    git_dir = os.path.join(cfg.repo_dir, ".git")
    if not os.path.isdir(git_dir):
        return
    info_dir = os.path.join(git_dir, "info")
    exclude_path = os.path.join(info_dir, "exclude")
    try:
        os.makedirs(info_dir, exist_ok=True)
        existing = ""
        if os.path.exists(exclude_path):
            with open(exclude_path, encoding="utf-8") as f:
                existing = f.read()
        existing_lines = {ln.strip() for ln in existing.splitlines()}
        missing = [p for p in AIDER_EXCLUDE_PATTERNS if p not in existing_lines]
        if missing:
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            with open(exclude_path, "a", encoding="utf-8") as f:
                f.write(prefix + "\n".join(missing) + "\n")
    except OSError as e:
        log(cfg, f"aviso: no pude actualizar .git/info/exclude: {e}")


def ensure_clone(cfg: Config) -> None:
    os.makedirs(cfg.agent_dir, exist_ok=True)
    url = f"https://github.com/{cfg.repo}.git"
    if not os.path.isdir(os.path.join(cfg.repo_dir, ".git")):
        log(cfg, f"clono {cfg.repo} en {cfg.repo_dir}")
        # El helper de credenciales tiene que estar ya en el clone: si no, git pide usuario y falla sin TTY.
        proc = run(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                    "clone", url, cfg.repo_dir], timeout=900)
        if proc.returncode != 0:
            raise AgentError("no pude clonar el repo", redact(proc.stderr.strip()))
    # Identidad y credenciales: idempotente para no fallar si ya habia multiples valores
    # de credential.helper de corridas anteriores (error: cannot overwrite multiple values).
    git(cfg, "config", "--replace-all", "user.name", GIT_NAME)
    git(cfg, "config", "--replace-all", "user.email", GIT_EMAIL)
    git(cfg, "config", "--unset-all", "credential.helper", check=False)
    git(cfg, "config", "--add", "credential.helper", "")
    git(cfg, "config", "--add", "credential.helper", "!gh auth git-credential")
    git(cfg, "config", "--replace-all", "core.quotepath", "false")
    git(cfg, "remote", "set-url", "origin", url)
    ensure_git_exclude(cfg)


def rama_local_existe(cfg: Config, branch: str) -> bool:
    return git(cfg, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0


def rama_remota_existe(cfg: Config, branch: str) -> bool:
    return git(cfg, "ls-remote", "--exit-code", "--heads", "origin", branch, check=False).returncode == 0


def preparar_rama(cfg: Config, issue: dict, resume: bool = False, saved_branch: str = "") -> str:
    """Deja lista la rama agente/<n>-<slug>.

    - Desde cero: trae el ultimo main y crea la rama ahi (o sigue sobre la remota si ya existe).
    - Retomando (`resume`): NO descarta nada. Si la rama existe local, se para en ella y conserva
      cambios sin commitear; si solo existe en GitHub, la trae; si no existe, la crea desde main.
    """
    number = int(issue["number"])
    branch = saved_branch or branch_name(number, issue.get("title", ""))
    assert_agent_branch(branch)
    ensure_clone(cfg)
    git(cfg, "fetch", "--prune", "origin", timeout=600)

    if resume:
        if rama_local_existe(cfg, branch):
            # Sin --force ni reset sobre trabajo existente: conservamos lo que Aider dejo.
            git(cfg, "checkout", branch)
            if not hay_trabajo(cfg):
                # Todavia no habia cambios ni commits: la ponemos al dia con el ultimo main.
                git(cfg, "reset", "--hard", f"origin/{cfg.base_branch}")
                log(cfg, f"paso 2/6 preparar_rama: retomo la rama local {branch} actualizada al ultimo {cfg.base_branch}")
            elif not changed_files(cfg):
                # Hay commits propios y el arbol esta limpio: traemos cambios nuevos de main si hace falta.
                anc = git(cfg, "merge-base", "--is-ancestor", f"origin/{cfg.base_branch}", "HEAD", check=False)
                if anc.returncode != 0:
                    m = git(cfg, "merge", "--no-edit", f"origin/{cfg.base_branch}", check=False)
                    if m.returncode != 0:
                        git(cfg, "merge", "--abort", check=False)
                        log(cfg, f"paso 2/6 preparar_rama: retomo {branch} tal como quedo (merge con {cfg.base_branch} tuvo conflicto; sigo igual)")
                    else:
                        log(cfg, f"paso 2/6 preparar_rama: retomo {branch} y la actualice con el ultimo {cfg.base_branch}")
                else:
                    log(cfg, f"paso 2/6 preparar_rama: retomo la rama local {branch} tal como quedo")
            else:
                log(cfg, f"paso 2/6 preparar_rama: retomo la rama local {branch} conservando cambios sin commitear")
            return branch
        if rama_remota_existe(cfg, branch):
            git(cfg, "checkout", "-B", branch, f"origin/{branch}")
            log(cfg, f"paso 2/6 preparar_rama: retomo la rama {branch} desde GitHub")
            return branch
        log(cfg, f"paso 2/6 preparar_rama: la rama {branch} no existe ni local ni en GitHub; la creo de nuevo")

    # Descartamos restos locales de intentos anteriores (solo en la copia local del agente).
    git(cfg, "checkout", "--force", "--detach", f"origin/{cfg.base_branch}")
    git(cfg, "reset", "--hard", f"origin/{cfg.base_branch}")
    git(cfg, "clean", "-fdx", "-e", ".aider*")
    if rama_remota_existe(cfg, branch):
        # La rama ya existe en GitHub (un intento anterior). Seguimos encima sin reescribir historia.
        git(cfg, "checkout", "-B", branch, f"origin/{branch}")
        log(cfg, f"paso 2/6 preparar_rama: la rama {branch} ya existia en GitHub, sigo sobre ella")
    else:
        git(cfg, "checkout", "-B", branch, f"origin/{cfg.base_branch}")
        log(cfg, f"paso 2/6 preparar_rama: cree la rama {branch} desde el ultimo {cfg.base_branch}")
    return branch


def asegurar_en_rama(cfg: Config, branch: str) -> None:
    """Si algo nos dejo fuera de la rama (por ejemplo un corte), volvemos sin perder commits."""
    current = git(cfg, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
    if current != branch and rama_local_existe(cfg, branch):
        git(cfg, "checkout", branch)


# ---------------------------------------------------------------- Paso 3: implementar (Aider)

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
        "- Every new exported Go function or method you add MUST be wired up and called from production code (not only from *_test.go).",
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


def _parse_porcelain_path(line: str) -> str:
    """Extrae la ruta de una linea de `git status --porcelain`, sacando comillas si hay."""
    raw = line[3:].strip()
    if " -> " in raw:
        raw = raw.split(" -> ", 1)[1].strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return raw


def _git_status_entries(cfg: Config) -> list[tuple[str, str]]:
    """Devuelve pares (codigo_xy, ruta) de `git status --porcelain` sin archivos de Aider."""
    proc = git(cfg, "status", "--porcelain", "--", ".", *AIDER_JUNK, check=False)
    out = []
    for ln in proc.stdout.splitlines():
        if len(ln) < 4 or not ln.strip():
            continue
        path = _parse_porcelain_path(ln)
        if path and not os.path.basename(path).startswith(".aider"):
            out.append((ln[:2], path))
    return out


def changed_files(cfg: Config) -> list[str]:
    return [path for _, path in _git_status_entries(cfg)]


# Caracteres que no aparecen en rutas sanas del repo y delatan prosa del modelo
# (por ejemplo: "Let's produce the file listing.cmd/client/screens/radio_banner.go").
SUSPICIOUS_PATH_RE = re.compile(r"[\s'\"`?!;:*<>|,]")


def es_ruta_sospechosa(rel_path: str) -> bool:
    """Detecta rutas nuevas que parecen prosa del modelo o salen del arbol del repo."""
    if not rel_path or rel_path.startswith("/") or ".." in rel_path.split("/"):
        return True
    if SUSPICIOUS_PATH_RE.search(rel_path):
        return True
    if any(len(part) > 100 for part in rel_path.split("/")):
        return True
    return False


def recuperar_ruta_destino(rel_path: str, repo_dir: str) -> str | None:
    """Intenta rescatar la ruta real embebida al final de una ruta basura con prosa.

    Ejemplo: "Let's produce the file listing.cmd/client/screens/radio_banner.go"
    -> "cmd/client/screens/radio_banner.go" (porque 'cmd/' existe en la raiz del repo).
    """
    try:
        top_dirs = [d for d in os.listdir(repo_dir)
                    if not d.startswith(".git") and os.path.isdir(os.path.join(repo_dir, d))]
    except OSError:
        top_dirs = []
    # Tambien reconocemos carpetas tipicas de proyectos Go aunque todavia no existan en un mock.
    for common in ("cmd", "pkg", "internal", "assets", "scripts", "docs", ".github"):
        if common not in top_dirs:
            top_dirs.append(common)
    # Ordenamos de mas largo a mas corto para evitar coincidencias parciales.
    top_dirs.sort(key=len, reverse=True)
    for d in top_dirs:
        marker = f"{d}/"
        idx = rel_path.find(marker)
        if idx > 0:
            candidate = rel_path[idx:].strip()
            if candidate and not es_ruta_sospechosa(candidate) and not candidate.endswith("/"):
                return candidate
    return None


def _limpiar_dirs_vacios(path: str, stop_at: str) -> None:
    """Borra carpetas vacias dejadas al eliminar un archivo basura, sin pasar de repo_dir."""
    stop = os.path.abspath(stop_at)
    cur = os.path.abspath(os.path.dirname(path))
    while cur != stop and cur.startswith(stop + os.sep):
        try:
            os.rmdir(cur)
        except OSError:
            break
        cur = os.path.dirname(cur)


def archivos_en_rama_raw(cfg: Config) -> list[str]:
    """Union de archivos sin commitear y archivos ya commiteados en la rama (origin/main...HEAD).

    A diferencia de `archivos_modificados_en_rama`, no descarta rutas sospechosas porque
    justamente la usamos para sanear tanto lo pendiente como lo que ya entro en commits WIP."""
    candidates = list(changed_files(cfg))
    diff_proc = git(cfg, "diff", "--name-only", f"origin/{cfg.base_branch}...HEAD", check=False)
    for ln in diff_proc.stdout.splitlines():
        rel = ln.strip()
        if rel:
            candidates.append(rel)
    out: list[str] = []
    seen: set[str] = set()
    for rel in candidates:
        if not rel or rel in seen or os.path.basename(rel).startswith(".aider"):
            continue
        seen.add(rel)
        out.append(rel)
    return out


def sanear_archivos_sospechosos(cfg: Config) -> list[str]:
    """Revisa archivos nuevos (pendientes y ya commiteados en la rama) y elimina o reubica rutas basura.

    Si el modelo mezclo prosa con un nombre de archivo (como en el issue #203), `go vet`
    rompe por rutas invalidas. Aca lo limpiamos antes de cada commit y al retomar commits WIP.
    """
    acciones: list[str] = []
    candidatos: list[tuple[str, bool]] = []  # (ruta, ya_en_git)
    vistos: set[str] = set()
    for xy, rel in _git_status_entries(cfg):
        if "?" not in xy and "A" not in xy:
            continue
        if rel not in vistos:
            vistos.add(rel)
            candidatos.append((rel, "A" in xy))
    diff_proc = git(cfg, "diff", "--name-only", "--diff-filter=AM",
                    f"origin/{cfg.base_branch}...HEAD", check=False)
    for ln in diff_proc.stdout.splitlines():
        rel = ln.strip()
        if rel and rel not in vistos:
            vistos.add(rel)
            candidatos.append((rel, True))

    for rel, tracked in candidatos:
        if not es_ruta_sospechosa(rel):
            continue
        full = os.path.join(cfg.repo_dir, rel)
        if not os.path.isfile(full):
            continue
        destino = recuperar_ruta_destino(rel, cfg.repo_dir)
        try:
            if destino:
                dest_full = os.path.join(cfg.repo_dir, destino)
                if not os.path.exists(dest_full):
                    os.makedirs(os.path.dirname(dest_full), exist_ok=True)
                    os.replace(full, dest_full)
                    if tracked:
                        git(cfg, "rm", "-f", "--cached", "--ignore-unmatch", "--", rel, check=False)
                    _limpiar_dirs_vacios(full, cfg.repo_dir)
                    msg = f"saneamiento: ruta sospechosa '{rel}' -> movi el contenido a '{destino}'"
                    log(cfg, msg)
                    acciones.append(msg)
                    continue
            os.remove(full)
            if tracked:
                git(cfg, "rm", "-f", "--cached", "--ignore-unmatch", "--", rel, check=False)
            _limpiar_dirs_vacios(full, cfg.repo_dir)
            razon = f"'{destino}' ya existia" if destino else "no pude deducir una ruta segura"
            msg = f"saneamiento: borre archivo con ruta sospechosa '{rel}' ({razon})"
            log(cfg, msg)
            acciones.append(msg)
        except OSError as e:
            log(cfg, f"aviso: no pude sanear la ruta sospechosa '{rel}': {e}")
    return acciones


def limpiar_espacios_finales(cfg: Config, paths: list[str] | None = None) -> list[str]:
    """Saca espacios o tabs al final de linea en archivos de texto modificados en la rama.

    Evita que espacios sobrantes (como paso con README.md en el issue #195) ensucien el diff
    o disparen advertencias de formato. Nunca lanza excepcion: el formato jamas debe bloquear
    un commit, push o PR borrador.
    """
    targets = paths if paths is not None else archivos_en_rama_raw(cfg)
    limpiados: list[str] = []
    for rel in targets:
        if not rel or os.path.basename(rel).startswith(".aider"):
            continue
        full = os.path.join(cfg.repo_dir, rel)
        if not os.path.isfile(full) or os.path.islink(full):
            continue
        try:
            with open(full, "rb") as f:
                raw = f.read()
            if b"\x00" in raw[:8192]:
                continue  # archivo binario: no lo tocamos
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # Conservamos el estilo de fin de linea (\r\n o \n) quitando solo espacios/tabs finales.
        cleaned = re.sub(r"[ \t]+(\r?\n)", r"\1", text)
        cleaned = re.sub(r"[ \t]+$", "", cleaned)
        if cleaned != text:
            try:
                with open(full, "w", encoding="utf-8", newline="") as f:
                    f.write(cleaned)
                limpiados.append(rel)
            except OSError as e:
                log(cfg, f"aviso: no pude limpiar espacios finales en '{rel}': {e}")
    if limpiados:
        log(cfg, f"limpieza: quite espacios finales en {len(limpiados)} archivo(s): {', '.join(limpiados[:10])}")
    return limpiados


def _leer_bytes_base(cfg: Config, rel: str) -> bytes | None:
    """Lee el contenido exacto (en bytes, sin convertir fines de linea) de un archivo en origin/<base>."""
    if not os.path.isdir(os.path.join(cfg.repo_dir, ".git")):
        return None
    try:
        proc = subprocess.run(
            ["git", "show", f"origin/{cfg.base_branch}:{rel}"],
            cwd=cfg.repo_dir, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def restaurar_fines_de_linea(cfg: Config, paths: list[str] | None = None) -> list[str]:
    """Restaura el fin de linea original (CRLF o LF) comparando cada archivo contra origin/<base>.

    En el PR #284 Aider paso el README de CRLF a LF y genero 637 lineas de ruido para ~39 reales.
    Comparando en bytes contra la base preservamos exactamente la convencion de cada archivo."""
    targets = paths if paths is not None else archivos_en_rama_raw(cfg)
    restaurados: list[str] = []
    for rel in targets:
        if not rel or os.path.basename(rel).startswith(".aider") or es_ruta_sospechosa(rel):
            continue
        full = os.path.join(cfg.repo_dir, rel)
        if not os.path.isfile(full) or os.path.islink(full):
            continue
        base_bytes = _leer_bytes_base(cfg, rel)
        if not base_bytes or b"\x00" in base_bytes[:8192]:
            continue
        try:
            with open(full, "rb") as f:
                cur_bytes = f.read()
        except OSError:
            continue
        if b"\x00" in cur_bytes[:8192]:
            continue
        crlf_base = base_bytes.count(b"\r\n")
        lf_base = base_bytes.count(b"\n") - crlf_base
        new_bytes = cur_bytes
        if crlf_base > 0 and crlf_base >= lf_base:
            # La base usa CRLF: convertimos cualquier LF suelto a CRLF.
            if cur_bytes.count(b"\n") > cur_bytes.count(b"\r\n"):
                new_bytes = cur_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        elif lf_base > 0 and crlf_base == 0:
            # La base usa LF puro: quitamos CR sobrantes.
            if b"\r\n" in cur_bytes:
                new_bytes = cur_bytes.replace(b"\r\n", b"\n")
        if new_bytes != cur_bytes:
            try:
                with open(full, "wb") as f:
                    f.write(new_bytes)
                restaurados.append(rel)
            except OSError as e:
                log(cfg, f"aviso: no pude restaurar fines de linea en '{rel}': {e}")
    if restaurados:
        log(cfg, f"formato: restaure fines de linea originales en {len(restaurados)} archivo(s): {', '.join(restaurados[:10])}")
    return restaurados


def _parse_numstat_total(stdout: str) -> int | None:
    """Suma lineas agregadas + borradas de `git diff --numstat`. Devuelve None si es binario o vacio."""
    total = 0
    seen = False
    for ln in (stdout or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 3:
            continue
        if parts[0] == "-" or parts[1] == "-":
            return None
        try:
            total += int(parts[0]) + int(parts[1])
            seen = True
        except ValueError:
            continue
    return total if seen else 0


def detectar_y_limpiar_ruido_formato(cfg: Config, paths: list[str] | None = None) -> list[str]:
    """Compara `git diff` normal vs `git diff -w` contra origin/<base> para frenar reformateos.

    - Si un archivo solo cambio espacios/formato (0 lineas reales con -w), lo revertimos a la base.
    - Si tiene cambios reales pero >75% del diff (>=40 lineas) es puro ruido de formato, devolvemos
      una advertencia para que el PR quede en borrador con ese motivo."""
    targets = paths if paths is not None else archivos_en_rama_raw(cfg)
    warnings: list[str] = []
    for rel in targets:
        if not rel or os.path.basename(rel).startswith(".aider") or es_ruta_sospechosa(rel):
            continue
        full = os.path.join(cfg.repo_dir, rel)
        if not os.path.isfile(full):
            continue
        p_plain = git(cfg, "diff", "--numstat", f"origin/{cfg.base_branch}", "--", rel, check=False)
        p_now = git(cfg, "diff", "-w", "--numstat", f"origin/{cfg.base_branch}", "--", rel, check=False)
        plain = _parse_numstat_total(p_plain.stdout)
        real = _parse_numstat_total(p_now.stdout)
        if plain is None or real is None or plain == 0:
            continue
        if real == 0:
            git(cfg, "checkout", f"origin/{cfg.base_branch}", "--", rel, check=False)
            log(cfg, f"formato: reverti '{rel}' porque solo tenia ruido de espacios/formato ({plain} lineas, 0 reales con -w)")
        elif plain >= 40 and plain > real * 3:
            msg = f"reformateo excesivo en '{rel}' ({plain} lineas en diff vs {real} reales ignorando espacios)"
            log(cfg, f"formato: aviso — {msg}")
            warnings.append(msg)
    return warnings


def archivos_go_tocados(cfg: Config, paths: list[str] | None = None) -> list[str]:
    """Archivos .go existentes y sanos tocados en la rama (sin commitear + commits propios)."""
    targets = paths if paths is not None else archivos_en_rama_raw(cfg)
    out: list[str] = []
    seen: set[str] = set()
    for rel in targets:
        if not rel or rel in seen or not rel.endswith(".go") or es_ruta_sospechosa(rel):
            continue
        if os.path.isfile(os.path.join(cfg.repo_dir, rel)):
            seen.add(rel)
            out.append(rel)
    return out


def formatear_go(cfg: Config, paths: list[str] | None = None) -> list[str]:
    """Corre `gofmt -w` sobre los archivos .go tocados en la rama antes de cada commit.

    Evita PRs con formato Go desprolijo sin tocar ningun archivo que no haya modificado el agente."""
    go_files = archivos_go_tocados(cfg, paths)
    if not go_files:
        return []
    proc = run(["gofmt", "-w", *go_files], cwd=cfg.repo_dir, timeout=60)
    if proc.returncode != 0:
        log(cfg, f"aviso: gofmt -w devolvio codigo {proc.returncode}: {redact((proc.stderr or '').strip())[:200]}")
        return []
    log(cfg, f"formato: aplique gofmt -w en {len(go_files)} archivo(s) Go")
    return go_files


def postprocesar_cambios_aider(cfg: Config) -> list[str]:
    """Sanea rutas basura, formatea Go con gofmt, limpia espacios, restaura fines de linea y frena reformateos.

    Devuelve advertencias de reformateo excesivo (si quedan) para mandar el PR a borrador."""
    sanear_archivos_sospechosos(cfg)
    formatear_go(cfg)
    limpiar_espacios_finales(cfg)
    restaurar_fines_de_linea(cfg)
    return detectar_y_limpiar_ruido_formato(cfg)


def implementar(cfg: Config, issue: dict, message: str, deadline: Deadline, intento: str,
                files: list[str] | None = None) -> str:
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
    proc = run(aider_cmd(cfg, msg_file, files=files), cwd=cfg.repo_dir, timeout=timeout, extra_env={
        "OPENAI_API_KEY": cfg.api_key,
        "AIDER_OPENAI_API_KEY": cfg.api_key,
        "OPENAI_API_BASE": normalize_api_base(cfg.api_base),
    })
    out = redact((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else ""))
    with open(msg_file.replace(".md", ".aider.log"), "w", encoding="utf-8") as f:
        f.write(out)
    if proc.returncode == 124:
        raise AgentError("Aider tardo demasiado y lo corte", tail(out, cfg.log_chars))
    if proc.returncode != 0:
        raise AgentError(f"Aider termino con error (codigo {proc.returncode})", tail(out, cfg.log_chars))
    postprocesar_cambios_aider(cfg)
    changed = changed_files(cfg)
    log(cfg, f"Aider termino [{intento}]: {len(changed)} archivo(s) modificado(s)"
             + (f": {', '.join(changed[:10])}" if changed else ""))
    return out


def commits_ahead(cfg: Config) -> int:
    proc = git(cfg, "rev-list", "--count", f"origin/{cfg.base_branch}..HEAD", check=False)
    try:
        return int(proc.stdout.strip() or 0)
    except ValueError:
        return 0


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
        fmt_proc = run(["gofmt", "-l", *go_files], cwd=cfg.repo_dir, timeout=60, extra_env=envgo)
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
        proc = run(cmd, cwd=cfg.repo_dir, timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        text = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 and name == "go test ./...":
            # Reintento unico para tests inestables (flaky).
            flaky_names, _, _ = extraer_fallos_go_test(text)
            etiqueta = ", ".join(flaky_names) if flaky_names else "go test"
            log(cfg, f"paso 4/6 verificar: '{name}' fallo ({etiqueta}); reintento una vez para descartar test inestable (flaky)")
            retry = run(cmd, cwd=cfg.repo_dir, timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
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
        proc = run(["go", "build", "-o", "/tmp/hudshot", "./cmd/hudshot"], cwd=cfg.repo_dir,
                   timeout=deadline.budget(cfg.test_timeout_min), extra_env=envgo)
        if proc.returncode == 0:
            run(["cp", "/tmp/guachiman9-agent-bin", "/tmp/gm9"])
            proc = run(["bash", "scripts/ci-smoke.sh", "/tmp/agent-smoke"], cwd=cfg.repo_dir,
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


def implementar_y_verificar(cfg: Config, issue: dict, deadline: Deadline) -> tuple[bool, str, str]:
    """Implementa y, si los tests fallan, le devuelve la salida a Aider hasta MAX_FIX_ITERATIONS veces."""
    summary_src = aider_out = implementar(cfg, issue, build_prompt(cfg, issue), deadline, "implementacion")
    if not changed_files(cfg) and commits_ahead(cfg) == 0:
        return False, "Aider no modifico ningun archivo.\n\n" + tail(aider_out, 2000), aider_out
    ok, out = verificar(cfg, deadline)
    it = 0
    while not ok and it < cfg.max_fix_iterations:
        it += 1
        paso = paso_fallido_de_salida(out)
        fix_files = archivos_para_fix(cfg, out)
        log(cfg, f"le paso a Aider la salida de '{paso}' para que lo corrija (intento {it}/{cfg.max_fix_iterations})")
        msg = build_fix_prompt(cfg, issue, paso, out, fix_files)
        implementar(cfg, issue, msg, deadline, f"fix-{it}", files=fix_files)
        if not changed_files(cfg):
            log(cfg, f"el intento de arreglo {it} no modifico ningun archivo; corto reintentos")
            break
        ok, out = verificar(cfg, deadline)
    return ok, out, summary_src


def commit_cambios(cfg: Config, branch: str, message: str) -> bool:
    """Sanea la rama y commitea lo que haya sin commitear, sin los archivos de Aider.

    Corre `postprocesar_cambios_aider` antes de CADA commit (incluidos WIP, rescates y
    publicacion) para que no se cuele ningun archivo basura, espacio final ni cambio de CRLF.
    Usa --no-verify para que ningun hook local de formato bloquee guardar el avance o un rescate.
    """
    assert_agent_branch(branch)
    current = git(cfg, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current != branch:
        raise SafetyError(f"estoy en la rama '{current}' y esperaba '{branch}'")
    postprocesar_cambios_aider(cfg)
    git(cfg, "add", "-A", "--", ".", *AIDER_JUNK)
    if git(cfg, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    git(cfg, "commit", "-q", "--no-verify", "-m", message)
    return True


# ---------------------------------------------------------------- Push seguro

def push_rama(cfg: Config, branch: str, dry_run: bool) -> None:
    """Push normal (nunca --force) y solo de una rama agente/."""
    assert_agent_branch(branch)
    if dry_run:
        log(cfg, f"[dry-run] no hago push de {branch}")
        return
    proc = git(cfg, "push", "origin", f"refs/heads/{branch}:refs/heads/{branch}", check=False, timeout=300)
    if proc.returncode != 0:
        raise AgentError(f"no pude pushear {branch}", redact(proc.stderr.strip()))
    log(cfg, f"push de {branch} hecho")



# ---------------------------------------------------------------- Paso 5: abrir_pr (o actualizarlo)

def pr_title(issue: dict) -> str:
    """Titulo `<type>(scope): ... (#n)`, siguiendo como titula Roger sus PRs."""
    n = int(issue["number"])
    title = (issue.get("title") or "").strip()
    title = re.sub(rf"\s*\(#{n}\)\s*$", "", title)
    if not CONV_RE.match(title):
        labels = {l["name"] for l in issue.get("labels") or []}
        kind = "fix" if "bug" in labels else "feat"
        scope = next((l for l in ("gameplay", "look", "ui", "audio", "fx", "anim", "tech-debt") if l in labels), "")
        title = f"{kind}({scope}): {title}" if scope else f"{kind}: {title}"
    return f"{title} (#n)".replace("(#n)", f"(#{n})")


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


def pr_body(cfg: Config, issue: dict, summary: str, branch: str, failure: dict | None = None,
            draft_reasons: list[str] | None = None, flaky_tests: list[str] | None = None,
            visual_files: list[str] | None = None, open_decisions: list[str] | None = None,
            unused_exports: list[dict] | None = None, touched_files: list[str] | None = None,
            env_failures: list[str] | None = None, applied_decisions: list[str] | None = None) -> str:
    """Cuerpo del PR siguiendo la plantilla oficial del equipo (.github/pull_request_template.md).

    Si `failure` o `draft_reasons` vienen, explica claramente por que quedo en borrador."""
    n = int(issue["number"])
    title = (issue.get("title") or f"issue #{n}").strip()
    summary = (summary or "").strip()
    if not es_resumen_valido(summary):
        summary = ""
    draft_reasons = list(draft_reasons or [])
    flaky_tests = list(flaky_tests or [])
    env_failures = list(env_failures or [])
    applied_decisions = list(applied_decisions or [])
    visual_files = list(visual_files or [])
    open_decisions = list(open_decisions or [])
    unused_exports = list(unused_exports or [])
    touched_files = list(touched_files or [])
    asset_files = [f for f in touched_files if f.startswith("assets/")]

    is_draft = bool(failure or draft_reasons)
    fallback_resumen = resumen_desde_issue(issue)
    resumen_corto = summary.splitlines()[0][:240] if summary else fallback_resumen

    if visual_files:
        capturas_txt = (
            "Pendiente de capturas (cambio visual detectado en "
            + ", ".join(f"`{f}`" for f in visual_files[:5])
            + "). Queda en borrador hasta sumar 1 a 3 capturas del cambio concreto con:\n"
            + "`scripts/pr-shots.sh --edit <n° de PR> \"/tmp/shots/x.png=qué se ve\"`."
        )
    else:
        capturas_txt = "N/A (cambio sin efecto visual directo)."

    if asset_files:
        assets_txt = "\n".join(f"- `{f}` (revisar licencia y créditos si corresponde)" for f in asset_files[:10])
    else:
        assets_txt = "Sin assets nuevos."

    riesgo = "Medio" if (is_draft or visual_files) else "Bajo"
    riesgo_motivo = (
        "PR en borrador generado por el agente local; revisar los motivos pendientes abajo antes de marcarlo listo."
        if is_draft else
        "Cambio acotado al issue con verificacion local en verde; requiere revision humana antes de mergear."
    )

    if failure:
        step = failure.get("failed_step") or "verificacion local"
        verif_line = f"- Verificacion en el contenedor del agente: fallo `{step}` (ver detalle abajo)."
    else:
        verif_line = "- Verificado en el contenedor del agente: `go vet ./...`, `go test ./...` y `go build ./cmd/client`."

    lines = [
        "## Qué cambia para el jugador",
        resumen_corto,
        "",
        "## Por qué",
        f"Resuelve el issue #{n}: {title}.",
        "",
        "## Cómo probarlo (2 minutos)",
        "1. Ejecutar `go test ./...` en el repo.",
        "2. Correr el cliente (`go run ./cmd/client`) en el modo/escena correspondiente al issue.",
        f"3. Verificar los criterios de aceptacion del issue #{n}.",
        "",
        "## Capturas / clip",
        capturas_txt,
        "",
        "## Assets",
        assets_txt,
        "",
        "## Riesgo",
        f"{riesgo} — {riesgo_motivo}",
        "",
        "---",
        "",
        "## Detalle técnico",
        f"- Rama `{branch}`, creada desde `{cfg.base_branch}`.",
        verif_line,
    ]
    if touched_files:
        lines.append("- Archivos tocados: " + ", ".join(f"`{f}`" for f in touched_files[:15]))
    if flaky_tests:
        lines.append(
            "- Tests inestables (flaky) detectados en verificacion local (fallaron en el primer intento y pasaron al reintentar): "
            + ", ".join(f"`{t}`" for t in flaky_tests)
        )
    if env_failures:
        lines.append(
            "- Tests de entorno del contenedor (fallan solo dentro del contenedor del agente; el CI de GitHub decide): "
            + ", ".join(f"`{t}`" for t in env_failures)
        )
    if applied_decisions:
        lines += ["- Decisiones de Samuel aplicadas:"]
        lines += [f"  - {d}" for d in applied_decisions]
    if summary:
        lines += ["", "### Resumen del agente", summary[:3000]]

    if is_draft:
        logs = issue_log_files(cfg, n)
        lines += ["", "## ⚠️ Trabajo incompleto (PR en borrador)", ""]
        if failure:
            lines.append(f"- Fallo de verificacion/ejecucion: **{failure.get('reason', 'desconocido')}**.")
            if failure.get("failed_step"):
                lines.append(f"- Paso que fallo: `{failure['failed_step']}`")
        for r in draft_reasons:
            lines.append(f"- {r}")
        if unused_exports:
            lines += ["", "Funciones/metodos Go exportados nuevos sin llamadas fuera de `*_test.go`:"]
            lines += [f"- `{x['name']}` en `{x['file']}`" for x in unused_exports[:15]]
        if open_decisions:
            lines += ["", "Decisiones abiertas reservadas a Samuel (confirmar antes de mergear):"]
            lines += [f"- {d}" for d in open_decisions]
        lines += [
            "",
            "Queda como borrador para que una persona lo revise y lo termine. "
            "Cuando este bien, se puede marcar como listo para revision.",
        ]
        if failure and failure.get("log_text"):
            lines += ["", "<details><summary>Final de la salida que fallo</summary>", "", "```",
                      redact(tail(failure["log_text"], 3000).strip()), "```", "</details>"]
        if logs:
            lines += ["", "Logs del agente (en la Mac mini, `data/agent/logs/`):", ""]
            lines += [f"- `{name}`" for name in logs[-8:]]
            lines += [f"- `agente-{now_local(cfg).strftime('%Y%m%d')}.log` (log principal)"]

    lines += [
        "",
        "> 🤖 PR generado por el agente local de la Mac mini (Aider + modelo del proxy de 4Geeks). "
        "Necesita revision humana (Tito) antes de mergear: revisar el codigo, las capturas y el checklist de la plantilla.",
        "",
        f"Closes #{n}",
    ]
    return "\n".join(lines)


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


def buscar_pr_de_rama(cfg: Config, branch: str) -> dict | None:
    """PR abierto cuya rama es exactamente `branch`, si existe. Evita abrir PRs duplicados."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,url,headRefName,isDraft"]) or []
    for pr in prs:
        if pr.get("headRefName") == branch:
            return pr
    return None


def abrir_o_actualizar_pr(cfg: Config, issue: dict, branch: str, summary: str, dry_run: bool,
                         draft: bool, failure: dict | None = None,
                         pr_meta: dict | None = None) -> dict | None:
    """Abre el PR de la rama, o actualiza el que ya exista (por ejemplo un borrador abierto antes).

    - `draft=True`: PR en borrador (trabajo incompleto, para revisar igual).
    - `draft=False`: PR listo para revision. Si antes era borrador, lo marca como listo.
    """
    assert_agent_branch(branch)
    n = int(issue["number"])
    title = pr_title(issue)
    meta = pr_meta or {}
    body = pr_body(
        cfg, issue, summary, branch, failure,
        draft_reasons=meta.get("draft_reasons"),
        flaky_tests=meta.get("flaky_tests"),
        visual_files=meta.get("visual_files"),
        open_decisions=meta.get("open_decisions"),
        unused_exports=meta.get("unused_exports"),
        touched_files=meta.get("touched_files"),
        env_failures=meta.get("env_failures"),
        applied_decisions=meta.get("applied_decisions"),
    )
    tipo = "borrador" if draft else "listo para revision"
    if dry_run:
        log(cfg, f"[dry-run] paso 5/6 abrir_pr: no abro PR ({tipo}). Titulo: {title}\n{body}")
        diff = git(cfg, "diff", "--stat", f"origin/{cfg.base_branch}...HEAD", check=False).stdout
        log(cfg, f"[dry-run] cambios en la rama {branch}:\n{diff.strip() or '(sin commits)'}")
        return None

    existente = buscar_pr_de_rama(cfg, branch)
    if existente:
        num = int(existente["number"])
        gh_ok(cfg, ["pr", "edit", str(num), "-R", cfg.repo, "--title", title, "--body", body],
              f"actualizar el PR #{num}")
        if draft and not existente.get("isDraft"):
            gh_ok(cfg, ["pr", "ready", str(num), "-R", cfg.repo, "--undo"], f"pasar el PR #{num} a borrador")
        elif not draft and existente.get("isDraft"):
            gh_ok(cfg, ["pr", "ready", str(num), "-R", cfg.repo], f"marcar el PR #{num} como listo")
        url = existente.get("url") or ""
        log(cfg, f"paso 5/6 abrir_pr: el PR #{num} ya existia para {branch}; lo actualice ({tipo}) {url}")
        return {"number": num, "url": url, "draft": draft}

    cmd = ["gh", "pr", "create", "-R", cfg.repo, "--base", cfg.base_branch, "--head", branch,
           "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    proc = run(cmd, timeout=120)
    if proc.returncode != 0:
        # Carrera o PR creado a mano: si GitHub dice que ya existe, lo buscamos y actualizamos.
        existente = buscar_pr_de_rama(cfg, branch)
        if existente:
            return abrir_o_actualizar_pr(cfg, issue, branch, summary, dry_run, draft, failure, pr_meta=pr_meta)
        raise AgentError("no pude abrir el PR", redact(proc.stderr.strip()))
    url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    m = re.search(r"/pull/(\d+)", url)
    num = int(m.group(1)) if m else None
    log(cfg, f"paso 5/6 abrir_pr: abri el PR #{num} ({tipo}) '{title}' {url}")
    return {"number": num, "url": url, "draft": draft}


def abrir_pr(cfg: Config, issue: dict, branch: str, summary: str, dry_run: bool) -> dict | None:
    """Version original: push + PR listo. Se mantiene para quien la use; el flujo nuevo usa
    `abrir_o_actualizar_pr`, que ademas evita duplicados."""
    n = int(issue["number"])
    if dry_run:
        return abrir_o_actualizar_pr(cfg, issue, branch, summary, dry_run=True, draft=False)
    push_rama(cfg, branch, dry_run=False)
    pr = abrir_o_actualizar_pr(cfg, issue, branch, summary, dry_run=False, draft=False)
    sha = git(cfg, "rev-parse", "HEAD").stdout.strip()
    return {"issue": n, "pr": pr["number"] if pr else None, "branch": branch, "sha": sha,
            "ci_attempts": 0, "url": pr["url"] if pr else ""}


# ---------------------------------------------------------------- Paso 6: vigilar_ci

def ci_state(cfg: Config, sha: str) -> tuple[str, list[dict]]:
    """Estado del CI de un commit segun la API de Actions (el token no tiene permiso Checks).

    Devuelve ('pending' | 'success' | 'failure' | 'none', runs fallidos).
    """
    data = gh_json(["api", f"repos/{cfg.repo}/actions/runs?head_sha={sha}&per_page=50"]) or {}
    latest: dict[str, dict] = {}
    for r in data.get("workflow_runs") or []:
        key = str(r.get("workflow_id") or r.get("name"))
        prev = latest.get(key)
        if prev is None or (r.get("created_at") or "", r.get("run_attempt") or 0) > (prev.get("created_at") or "", prev.get("run_attempt") or 0):
            latest[key] = r
    runs = list(latest.values())
    if not runs:
        return "none", []
    if any((r.get("status") or "") != "completed" for r in runs):
        return "pending", []
    failed = [r for r in runs if (r.get("conclusion") or "").lower() in FAIL_CONCLUSIONS]
    if failed:
        return "failure", failed
    return "success", []


def failed_log(cfg: Config, runs: list[dict]) -> str:
    chunks = []
    for r in runs[:2]:
        proc = run(["gh", "run", "view", str(r.get("id")), "-R", cfg.repo, "--log-failed"], timeout=180)
        text = proc.stdout or ""
        errs = [ln for ln in text.splitlines() if re.search(r"(error|fail|FAIL|panic|--- FAIL|undefined:|##\\[error\\])", ln)]
        chunks.append(f"Workflow '{r.get('name')}':\n" + ("\n".join(errs) if errs else text or "(sin log disponible)"))
    return redact(tail("\n\n".join(chunks), cfg.log_chars))


def marcar_ci_en_checkpoint(cfg: Config, issue_n: int, resultado: str, dry_run: bool) -> None:
    cp = load_checkpoint(cfg, issue_n, dry_run)
    if cp:
        cp["ci_result"] = resultado
        mark_stage(cfg, cp, "ci_checked", dry_run)


def vigilar_ci(cfg: Config, state: dict, dry_run: bool) -> None:
    """Revisa el CI de los PRs que abrio el agente. Si esta en rojo, le pide a Aider
    que lo arregle (hasta MAX_CI_ATTEMPTS veces) y vuelve a pushear. Si sigue en rojo
    despues de eso, pasa el PR a borrador: sigue visible para revisar, pero avisa que no esta listo."""
    watching = state.get("watching") or []
    if not watching:
        return
    still = []
    for w in watching:
        pr = w.get("pr")
        try:
            info = gh_json(["pr", "view", str(pr), "-R", cfg.repo, "--json", "state,headRefOid"]) or {}
        except AgentError as e:
            log(cfg, f"no pude leer el PR #{pr}: {e.reason}")
            still.append(w)
            continue
        if info.get("state") != "OPEN":
            log(cfg, f"paso 6/6 vigilar_ci: el PR #{pr} ya no esta abierto ({info.get('state')}); dejo de vigilarlo")
            continue
        sha = info.get("headRefOid") or w.get("sha")
        status, failed = ci_state(cfg, sha)
        if status in ("pending", "none"):
            log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} con CI {status}, lo miro en la proxima vuelta")
            still.append(w)
            continue
        if status == "success":
            log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} con CI en verde. Queda para que lo revise Tito")
            marcar_ci_en_checkpoint(cfg, int(w["issue"]), "success", dry_run)
            continue
        # CI en rojo
        attempts = int(w.get("ci_attempts", 0))
        if attempts >= cfg.max_ci_attempts:
            log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} sigue en rojo despues de {attempts} intento(s); "
                     f"lo paso a borrador y lo dejo para revision humana")
            if not w.get("gave_up_comment") and not dry_run:
                gh_ok(cfg, ["pr", "ready", str(pr), "-R", cfg.repo, "--undo"], f"pasar el PR #{pr} a borrador")
                comment_pr(
                    cfg, int(pr),
                    f"🤖 El agente local intento arreglar el CI {attempts} vez/veces y sigue en rojo. "
                    f"Pase el PR a borrador. Queda para revision humana.",
                    dry_run=False,
                )
                set_labels(cfg, int(w["issue"]), [LABEL_FAIL, LABEL_PR], [LABEL_DOING], dry_run)
                w["gave_up_comment"] = True
            marcar_ci_en_checkpoint(cfg, int(w["issue"]), "failure", dry_run)
            continue
        log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} con CI en rojo; intento arreglarlo ({attempts + 1}/{cfg.max_ci_attempts})")
        w["ci_attempts"] = attempts + 1
        try:
            arreglar_ci(cfg, w, failed, dry_run)
            still.append(w)
        except AgentError as e:
            log(cfg, f"no pude arreglar el CI del PR #{pr}: {e.reason}")
            still.append(w)
    state["watching"] = still


def arreglar_ci(cfg: Config, w: dict, failed: list[dict], dry_run: bool) -> None:
    branch = w["branch"]
    assert_agent_branch(branch)
    deadline = Deadline(cfg.issue_timeout_min)
    ensure_clone(cfg)
    git(cfg, "fetch", "--prune", "origin", timeout=600)
    git(cfg, "checkout", "--force", "-B", branch, f"origin/{branch}")
    log_text = failed_log(cfg, failed)
    issue = {"number": w["issue"], "title": f"arreglar CI del PR #{w.get('pr')}"}
    fix_files = archivos_para_fix(cfg, log_text)
    msg = (f"The CI of pull request #{w.get('pr')} (branch {branch}) failed. "
           "Fix the problem directly in the repository files so the CI passes (`go vet ./...`, `go test ./...`, build and smoke test). "
           "The relevant files are already added to the chat; edit them directly instead of asking to add files.\n\n"
           + (f"Files added to chat: {', '.join(fix_files)}\n\n" if fix_files else "")
           + f"Failing CI log:\n```\n{log_text}\n```")
    implementar(cfg, issue, msg, deadline, f"ci-fix-{w['ci_attempts']}", files=fix_files)
    ok, out = verificar(cfg, deadline)
    if not ok:
        log(cfg, "la verificacion local sigue fallando; igual subo el intento para que el CI lo confirme" if changed_files(cfg) else "Aider no cambio nada")
    commit_cambios(cfg, branch, f"fix: arreglar CI del PR #{w.get('pr')} (agente local)")
    if commits_ahead(cfg) == 0:
        return
    push_rama(cfg, branch, dry_run)
    w["sha"] = git(cfg, "rev-parse", "HEAD").stdout.strip()

# ---------------------------------------------------------------- Un issue completo (con checkpoints)

class Run:
    """Todo lo que sabemos de la corrida actual de UN issue, en un solo lugar.

    Asi las funciones de cada etapa reciben un unico objeto en vez de diez parametros,
    y el resumen final puede contar que paso."""

    def __init__(self, cfg: Config, issue: dict, state: dict, cp: dict, dry_run: bool, resume: bool,
                 decisions: list[str] | None = None) -> None:
        self.cfg = cfg
        self.issue = issue
        self.n = int(issue["number"])
        self.state = state
        self.cp = cp
        self.dry_run = dry_run
        self.resume = resume
        self.decisions: list[str] = list(decisions or [])
        self.deadline = Deadline(cfg.issue_timeout_min)
        self.branch = cp.get("branch", "")
        self.failure: dict | None = None     # fallo duro (tests/build/timeout/corte)
        self.draft_reasons: list[str] = []   # motivos adicionales de borrador (alcance, formato, visual, decisiones)
        self.flaky_tests: list[str] = list(cp.get("flaky_tests") or [])
        self.env_failures: list[str] = list(cp.get("env_failures") or [])
        self.result = ""                     # 'pr_listo' | 'pr_borrador' | 'sin_cambios' | 'sin_pr' | 'dry_run'
        self.pr: dict | None = cp.get("pr")
        self.would = ""                      # que hubiera pasado (solo dry-run)

    def mark(self, stage: str, **info) -> None:
        mark_stage(self.cfg, self.cp, stage, self.dry_run, **info)

    def done(self, stage: str) -> bool:
        return stage_done(self.cp, stage)


def hay_trabajo(cfg: Config) -> bool:
    """Hay algo para mostrar? Cambios sin commitear o commits propios en la rama."""
    return bool(changed_files(cfg)) or commits_ahead(cfg) > 0


def guardar_wip(run: Run, mensaje: str) -> bool:
    """Commitea lo pendiente y, en corridas reales, lo sube enseguida.

    Por que tan temprano: si el contenedor se corta despues, el trabajo ya esta en GitHub
    y se puede revisar o retomar. Un push que falla no tira abajo el issue: se reintenta
    en la etapa de push final."""
    cfg = run.cfg
    asegurar_en_rama(cfg, run.branch)
    nuevo = commit_cambios(cfg, run.branch, mensaje)
    if nuevo:
        log(cfg, f"commit WIP en {run.branch}: {mensaje.splitlines()[0]}")
    if not run.done("committed") and commits_ahead(cfg) > 0:
        run.mark("committed")
    if not run.dry_run and commits_ahead(cfg) > 0 and nuevo:
        try:
            push_rama(cfg, run.branch, dry_run=False)
            run.mark("pushed")
        except AgentError as e:
            log(cfg, f"aviso: no pude subir el WIP todavia ({e.reason}); lo reintento al final")
    return nuevo


def etapa_implementar(run: Run) -> bool:
    """Le pide a Aider que resuelva el issue. Devuelve False si no produjo ningun cambio."""
    cfg, cp = run.cfg, run.cp
    if run.done("aider_done"):
        asegurar_en_rama(cfg, run.branch)
        log(cfg, "retomo: Aider ya habia trabajado en este issue, no lo vuelvo a llamar para implementar")
        if changed_files(cfg):
            # Por ejemplo, un checkpoint retomado tras un corte antes de commitear (como #195):
            # saneamos y guardamos el WIP antes de seguir a verificacion.
            postprocesar_cambios_aider(cfg)
            guardar_wip(run, f"wip: avance retomado del agente local en #{run.n}\n\nRefs #{run.n}.")
        return hay_trabajo(cfg)
    try:
        out = implementar(cfg, run.issue, build_prompt(cfg, run.issue, decisions=run.decisions),
                          run.deadline, "implementacion")
        cp["aider_summary"] = summarize_aider(out, run.issue)
    except AgentError as e:
        # Aider fallo o tardo demasiado, pero pudo haber dejado cambios: esos se aprovechan.
        asegurar_en_rama(cfg, run.branch)
        postprocesar_cambios_aider(cfg)
        if not hay_trabajo(cfg):
            raise
        log(cfg, f"{e.reason}, pero dejo cambios; los guardo y sigo")
        run.failure = {"reason": e.reason, "log_text": e.log_text}
    if not hay_trabajo(cfg):
        return False
    run.mark("aider_done")
    guardar_wip(run, f"wip: avance del agente local en #{run.n}\n\nRefs #{run.n}.")
    return True


def archivos_contexto_decisiones(cfg: Config, issue: dict, max_files: int = 15) -> list[str]:
    """Archivos para pasarle a Aider con --file al aplicar decisiones de Samuel sobre un PR existente."""
    candidates = list(archivos_modificados_en_rama(cfg))
    for hint in sugerir_puntos_de_cableado(issue, cfg.repo_dir):
        full = os.path.join(cfg.repo_dir, hint)
        if os.path.isfile(full):
            candidates.append(hint)
        elif os.path.isdir(full):
            for fn in sorted(os.listdir(full)):
                if fn.endswith(".go") and not fn.endswith("_test.go"):
                    candidates.append(os.path.join(hint, fn))
    if os.path.isfile(os.path.join(cfg.repo_dir, "README.md")):
        candidates.append("README.md")
    out: list[str] = []
    seen: set[str] = set()
    for rel in candidates:
        if rel not in seen and os.path.isfile(os.path.join(cfg.repo_dir, rel)):
            seen.add(rel)
            out.append(rel)
        if len(out) >= max_files:
            break
    return out


def etapa_aplicar_decisiones(run: Run) -> bool:
    """Aplica decisiones vinculantes de Samuel sobre una rama/PR que ya existe (sin empezar de cero)."""
    cfg, cp = run.cfg, run.cp
    asegurar_en_rama(cfg, run.branch)
    ctx_files = archivos_contexto_decisiones(cfg, run.issue)
    msg = build_decision_prompt(cfg, run.issue, run.decisions, ctx_files)
    log(cfg, f"continuo sobre la rama '{run.branch}' aplicando {len(run.decisions)} decision(es) de Samuel")
    out = implementar(cfg, run.issue, msg, run.deadline, "decisiones", files=ctx_files)
    cp["aider_summary"] = summarize_aider(out, run.issue)
    # Limpiamos tests_run para forzar una verificacion fresca despues de aplicar las decisiones.
    (cp.get("stages") or {}).pop("tests_run", None)
    cp["fix_iterations"] = 0
    save_checkpoint(cfg, cp, run.dry_run)
    guardar_wip(run, f"feat: aplicar decisiones de Samuel en #{run.n}\n\nRefs #{run.n}.")
    return hay_trabajo(cfg)


def etapa_verificar(run: Run) -> None:
    """Verifica y, si falla, le pide a Aider que corrija hasta MAX_FIX_ITERATIONS veces.

    Nunca lanza error por tests en rojo: anota el fallo (incluyendo que paso fallo) y deja
    que el final abra un PR borrador."""
    cfg, cp = run.cfg, run.cp
    if run.done("tests_run"):
        log(cfg, f"retomo: la verificacion ya se habia hecho (resultado: {'OK' if cp.get('tests_ok') else 'FALLO'})")
        if not cp.get("tests_ok") and not run.failure:
            run.failure = {
                "reason": cp.get("tests_reason") or "la verificacion local fallo",
                "failed_step": cp.get("tests_failed_step") or paso_fallido_de_salida(cp.get("tests_tail", "")),
                "log_text": cp.get("tests_tail", ""),
            }
        return
    asegurar_en_rama(cfg, run.branch)
    ok, out = verificar(cfg, run.deadline)
    fixes = int(cp.get("fix_iterations", 0))
    while not ok and fixes < cfg.max_fix_iterations:
        if run.deadline.remaining() <= 15:
            log(cfg, "queda muy poco tiempo de issue; paso directo a abrir PR borrador")
            break
        fixes += 1
        cp["fix_iterations"] = fixes
        save_checkpoint(cfg, cp, run.dry_run)
        paso = paso_fallido_de_salida(out)
        fix_files = archivos_para_fix(cfg, out)
        log(cfg, f"le paso a Aider la salida de '{paso}' para que lo corrija (intento {fixes}/{cfg.max_fix_iterations})")
        msg = build_fix_prompt(cfg, run.issue, paso, out, fix_files)
        try:
            implementar(cfg, run.issue, msg, run.deadline, f"fix-{fixes}", files=fix_files)
        except AgentError as e:
            log(cfg, f"el intento de arreglo {fixes} fallo: {e.reason}")
            postprocesar_cambios_aider(cfg)
        hubo_cambios = guardar_wip(run, f"wip: arreglo {fixes} del agente local en #{run.n}\n\nRefs #{run.n}.")
        if not hubo_cambios:
            log(cfg, f"el intento de arreglo {fixes} no modifico ningun archivo; corto los reintentos y paso a PR borrador")
            break
        ok, out = verificar(cfg, run.deadline)
    flaky = extraer_flaky_de_salida(out)
    env_fails = extraer_env_failures_de_salida(out)
    run.flaky_tests = flaky
    run.env_failures = env_fails
    cp["flaky_tests"] = flaky
    cp["env_failures"] = env_fails
    cp["tests_ok"] = ok
    cp["tests_tail"] = tail(out, 3000)
    if not ok:
        paso = paso_fallido_de_salida(out)
        cp["tests_failed_step"] = paso
        cp["tests_reason"] = f"fallo '{paso}' en la verificacion local despues de {fixes} intento(s) de arreglo"
        run.failure = {"reason": cp["tests_reason"], "failed_step": paso, "log_text": out}
    run.mark("tests_run", tests_ok=ok)


def etapa_publicar(run: Run) -> None:
    """Sanea, chequea alcance/formato/capturas/decisiones, hace push final y abre/actualiza el PR."""
    cfg = run.cfg
    n = run.n
    asegurar_en_rama(cfg, run.branch)
    # Saneamos antes del commit final y revisamos si quedo reformateo excesivo en la rama.
    format_warnings = postprocesar_cambios_aider(cfg)
    commit_cambios(cfg, run.branch, f"wip: cambios pendientes del agente local en #{n}\n\nRefs #{n}.")
    if commits_ahead(cfg) == 0:
        sin_cambios(run, "no quedo ningun cambio commiteado")
        return

    touched = archivos_modificados_en_rama(cfg)
    unused_exports = chequear_alcance_go(cfg)
    visual_files = es_cambio_visual(touched)
    # Si Samuel ya paso decisiones vinculantes, las decisiones abiertas se consideran resueltas.
    open_decisions = [] if run.decisions else detectar_decisiones_abiertas(run.issue)

    draft_reasons = list(run.draft_reasons)
    if unused_exports:
        detalle = ", ".join(f"`{x['name']}` ({x['file']})" for x in unused_exports[:6])
        draft_reasons.append(f"alcance incompleto: funciones/metodos exportados nuevos sin llamadas fuera de tests: {detalle}")
    for w in format_warnings:
        draft_reasons.append(f"formato: {w}")
    if visual_files:
        draft_reasons.append(
            "cambio visual: faltan capturas con `scripts/pr-shots.sh` antes de marcarlo listo para revision"
        )
    if open_decisions:
        draft_reasons.append(
            "decisiones abiertas reservadas a Samuel: confirmar antes de mergear"
        )

    pr_meta = {
        "draft_reasons": draft_reasons,
        "flaky_tests": run.flaky_tests,
        "env_failures": run.env_failures,
        "applied_decisions": run.decisions,
        "visual_files": visual_files,
        "open_decisions": open_decisions,
        "unused_exports": unused_exports,
        "touched_files": touched,
    }
    draft = (run.failure is not None) or bool(draft_reasons)
    # Ponemos agente:fallo cuando hubo fallo tecnico (tests/build/corte/alcance/formato),
    # no cuando el PR es borrador solo porque falta una captura visual o decision de Samuel.
    hard_fail = (run.failure is not None) or bool(unused_exports) or bool(format_warnings)
    motivo_borrador = (
        run.failure["reason"] if run.failure
        else ("; ".join(draft_reasons) if draft_reasons else "trabajo incompleto")
    )

    if run.dry_run:
        abrir_o_actualizar_pr(cfg, run.issue, run.branch, cp_summary(run), dry_run=True, draft=draft,
                             failure=run.failure, pr_meta=pr_meta)
        run.result = "dry_run"
        run.would = (f"hubiera hecho push de {run.branch} y "
                     + ("abierto (o actualizado) un PR en BORRADOR porque: " + motivo_borrador
                        if draft else "abierto (o actualizado) un PR listo para revision")
                     + f", y puesto el label '{LABEL_PR}'" + (f" y '{LABEL_FAIL}'" if hard_fail else ""))
        return

    push_rama(cfg, run.branch, dry_run=False)
    run.mark("pushed")
    pr = abrir_o_actualizar_pr(cfg, run.issue, run.branch, cp_summary(run), dry_run=False, draft=draft,
                               failure=run.failure, pr_meta=pr_meta)
    run.pr = pr
    run.mark("pr_opened", pr=pr)
    if draft:
        add_labels = [LABEL_FAIL, LABEL_PR] if hard_fail else [LABEL_PR]
        rem_labels = [LABEL_DOING] if hard_fail else [LABEL_DOING, LABEL_FAIL]
        set_labels(cfg, n, add_labels, rem_labels, dry_run=False)
        comment_issue(cfg, n, "\n".join([
            "🤖 **El agente local abrio un PR en borrador para este issue.**",
            "",
            f"PR: {pr.get('url') if pr else '(sin url)'}",
            f"Motivo: {motivo_borrador}.",
            "",
            f"El PR se puede revisar igual. Labels: {', '.join(f'`{l}`' for l in add_labels)}.",
        ]), dry_run=False)
        run.cp["status"] = "failed" if hard_fail else "done"
        run.mark("done")
        run.result = "pr_borrador"
    else:
        set_labels(cfg, n, [LABEL_PR], [LABEL_DOING, LABEL_FAIL], dry_run=False)
        if pr and pr.get("number"):
            ya = [w for w in run.state.get("watching") or [] if w.get("pr") == pr["number"]]
            if not ya:
                run.state.setdefault("watching", []).append({
                    "issue": n, "pr": pr["number"], "branch": run.branch,
                    "sha": git(cfg, "rev-parse", "HEAD").stdout.strip(), "ci_attempts": 0, "url": pr.get("url", ""),
                })
        run.cp["status"] = "done"
        run.mark("done")
        run.result = "pr_listo"


def cp_summary(run: Run) -> str:
    return run.cp.get("aider_summary", "")


def sin_cambios(run: Run, motivo: str) -> None:
    """Unico caso sin PR: Aider no cambio nada. Se explica en el issue."""
    cfg = run.cfg
    log(cfg, f"el issue #{run.n} queda sin PR: {motivo}")
    comment_issue(cfg, run.n, "\n".join([
        "🤖 **El agente local no pudo resolver este issue.**",
        "",
        f"Motivo: {motivo}. No abro PR porque no hay cambios para revisar.",
        "",
        f"Le puse `{LABEL_FAIL}`. Para reintentar, sacar `{LABEL_FAIL}`.",
    ]), run.dry_run)
    set_labels(cfg, run.n, [LABEL_FAIL], [LABEL_DOING], run.dry_run)
    run.cp["status"] = "sin_cambios"
    run.cp["failure_reason"] = motivo
    run.mark("done")
    run.result = "sin_cambios"
    if run.dry_run:
        run.would = f"no hubiera abierto PR ({motivo}) y hubiera comentado el motivo en el issue"


def rescatar(run: Run, motivo: str, log_text: str = "") -> None:
    """Ante un corte (senal, timeout o error), guarda el checkpoint e intenta dejar un PR borrador.

    Durante el rescate ignoramos nuevas senales para no quedar a mitad de camino."""
    cfg = run.cfg
    _SIGNALS["rescue"] = True
    try:
        run.cp["interrupted"] = motivo
        save_checkpoint(cfg, run.cp, run.dry_run)
        log(cfg, f"interrumpido: {motivo}. Checkpoint guardado; intento guardar el trabajo como PR borrador")
        if not run.branch:
            run.result = "sin_pr"
            run.cp["failure_reason"] = motivo
            return
        # El reloj del issue puede estar agotado: damos un margen corto solo para el rescate.
        run.deadline = Deadline(5)
        try:
            asegurar_en_rama(cfg, run.branch)
            if not hay_trabajo(cfg):
                log(cfg, "no hay cambios que guardar; la proxima corrida retoma desde el checkpoint")
                run.result = "sin_pr"
                return
            if not run.failure:
                run.failure = {"reason": motivo, "log_text": log_text}
            else:
                run.failure = {"reason": f"{run.failure['reason']}; ademas: {motivo}",
                               "log_text": run.failure.get("log_text", "") or log_text}
            postprocesar_cambios_aider(cfg)
            guardar_wip(run, f"wip: trabajo interrumpido del agente local en #{run.n}\n\nRefs #{run.n}.")
            etapa_publicar(run)
        except (Exception, Interrupted) as e:
            log(cfg, f"no pude dejar el PR borrador durante el corte: {redact(str(e))}. "
                     f"La proxima corrida retoma desde el checkpoint")
            # Dejamos el checkpoint en 'in_progress' para que la proxima corrida lo retome sola.
            run.cp["status"] = "in_progress"
            run.cp["failure_reason"] = motivo
            save_checkpoint(cfg, run.cp, run.dry_run)
            run.result = run.result or "sin_pr"
    finally:
        _SIGNALS["rescue"] = False


def resumen_final(run: Run) -> None:
    """Siempre se imprime al final (stdout y log principal): que se hizo y donde mirar."""
    cfg = run.cfg
    etapas = [s for s in STAGES if s in (run.cp.get("stages") or {})]
    if run.pr and run.pr.get("url"):
        pr_txt = f"{run.pr['url']}{' (borrador)' if run.pr.get('draft') else ''}"
    elif run.result == "dry_run":
        pr_txt = "ninguno (dry-run)"
    else:
        pr_txt = "ninguno: " + (run.cp.get("failure_reason") or (run.failure or {}).get("reason") or "ver log")
    lineas = [
        "=" * 60,
        f"RESUMEN issue #{run.n} '{run.issue.get('title', '')}'" + (" [dry-run]" if run.dry_run else ""),
        f"  rama: {run.branch or '(sin rama)'}",
        f"  etapas completadas: {', '.join(etapas) or 'ninguna'}",
        f"  intento numero: {run.cp.get('attempts', 1)}{' (retomado)' if run.resume else ''}",
        f"  PR: {pr_txt}",
        f"  checkpoint: {checkpoint_path(cfg, run.n, run.dry_run)}",
        f"  logs: {cfg.logs_dir}/ (agente-{now_local(cfg).strftime('%Y%m%d')}.log, issue-{run.n}-*.md y *.aider.log)",
    ]
    if run.dry_run:
        lineas.append("DRY RUN: no se hizo push ni PR" + (f". En una corrida real, {run.would}." if run.would else "."))
    lineas.append("=" * 60)
    log(cfg, "\n".join(lineas))


def procesar_issue(cfg: Config, issue: dict, state: dict, dry_run: bool, restart: bool = False,
                   decisions: list[str] | None = None) -> bool:
    """Recorre las etapas de un issue usando checkpoints. Devuelve True si termino con PR
    (o dry-run con cambios)."""
    n = int(issue["number"])
    decs = cargar_decisiones_samuel(cfg, n, decisions)
    continue_branch = (issue.get("_continue_branch") or "") if not restart else ""
    if restart:
        discard_checkpoint(cfg, n, dry_run)
    cp = load_checkpoint(cfg, n, dry_run)
    resume = (es_retomable(cfg, n, dry_run) or bool(continue_branch)) and not restart
    if not resume or not cp:
        # Checkpoint terminado o inexistente: arrancamos uno nuevo (un reintento manual empieza limpio).
        cp = new_checkpoint(cfg, issue)
    if continue_branch:
        cp["branch"] = continue_branch
    cp["attempts"] = int(cp.get("attempts", 0)) + 1
    cp["status"] = "in_progress"
    save_checkpoint(cfg, cp, dry_run)
    if continue_branch:
        log(cfg, f"continuo el PR existente del issue #{n} en rama '{continue_branch}' con decisiones de Samuel (intento {cp['attempts']})")
    elif resume:
        log(cfg, f"retomo el issue #{n} desde la etapa '{ultima_etapa(cp)}' (intento {cp['attempts']})")

    run = Run(cfg, issue, state, cp, dry_run, resume, decisions=decs)
    try:
        if not run.done("claimed"):
            set_labels(cfg, n, [LABEL_DOING], [LABEL_FAIL] if (restart or continue_branch) else [], dry_run)
            run.mark("claimed")
        if continue_branch:
            run.branch = preparar_rama(cfg, issue, resume=True, saved_branch=continue_branch)
            run.mark("cloned")
            run.mark("branch_ready", branch=run.branch)
        elif not run.done("branch_ready"):
            run.branch = preparar_rama(cfg, issue, resume=resume, saved_branch=cp.get("branch", ""))
            run.mark("cloned")
            run.mark("branch_ready", branch=run.branch)
        else:
            run.branch = preparar_rama(cfg, issue, resume=True, saved_branch=cp.get("branch", ""))
        run.cp["branch"] = run.branch

        if continue_branch:
            ok_work = etapa_aplicar_decisiones(run)
        else:
            ok_work = etapa_implementar(run)
        if not ok_work:
            sin_cambios(run, "Aider no modifico ningun archivo")
        else:
            etapa_verificar(run)
            etapa_publicar(run)
    except SafetyError:
        raise
    except Interrupted as e:
        rescatar(run, str(e))
    except AgentError as e:
        log(cfg, f"el issue #{n} se corto: {e.reason}")
        if e.log_text:
            log(cfg, f"detalle del error: {tail(e.log_text, 500)}")
        if run.branch and hay_trabajo_seguro(cfg, run.branch):
            # Hubo cambios: no los tiramos, quedan en un PR borrador para revisar.
            rescatar(run, e.reason, e.log_text)
        elif not run.branch:
            run.result = "sin_pr"
            run.cp["failure_reason"] = e.reason
            save_checkpoint(cfg, run.cp, dry_run)
            comment_issue(cfg, n, f"🤖 **El agente local no pudo empezar este issue.**\n\nMotivo: {e.reason}.",
                          dry_run)
            set_labels(cfg, n, [LABEL_FAIL], [LABEL_DOING], dry_run)
        else:
            sin_cambios(run, e.reason)
    except Exception as e:
        log(cfg, f"error inesperado en el issue #{n}: {redact(repr(e))}")
        rescatar(run, f"error inesperado: {redact(repr(e))[:200]}")
    finally:
        resumen_final(run)
    return run.result in ("pr_listo", "dry_run")


def hay_trabajo_seguro(cfg: Config, branch: str) -> bool:
    try:
        asegurar_en_rama(cfg, branch)
        return hay_trabajo(cfg)
    except Exception:
        return False


def recover_interrupted(cfg: Config, state: dict, dry_run: bool) -> None:
    """Si el contenedor se corto a mitad de un issue, lo dejamos retomable si hay checkpoint.

    Solo si NO hay checkpoint (por ejemplo, corridas de la version anterior) lo marcamos fallido,
    porque no sabemos desde donde seguir."""
    pendientes = set()
    cur = state.get("current")
    if cur:
        pendientes.add(int(cur["issue"]))
    state["current"] = None
    for n in sorted(pendientes):
        if es_retomable(cfg, n, dry_run):
            log(cfg, f"el issue #{n} quedo a medias, pero tiene checkpoint: lo retomo en esta corrida")
            continue
        log(cfg, f"encuentro el issue #{n} a medio hacer (el agente se corto) y sin checkpoint; lo marco como fallido")
        comment_issue(cfg, n, f"🤖 El agente local se interrumpio mientras trabajaba en este issue. Le saque `{LABEL_DOING}` y le puse `{LABEL_FAIL}`.", dry_run)
        set_labels(cfg, n, [LABEL_FAIL], [LABEL_DOING], dry_run)


def run_cycle(cfg: Config, dry_run: bool = False, only: int | None = None, restart: bool = False,
              decisions: list[str] | None = None) -> None:
    install_signal_handlers()
    state = load_state(cfg)
    if not dry_run:
        recover_interrupted(cfg, state, dry_run)
        save_state(cfg, state)

    # Primero miramos el CI de lo que ya abrimos: arreglar un PR en rojo es mas barato que empezar otro.
    if state.get("watching"):
        vigilar_ci(cfg, state, dry_run)
        if not dry_run:
            save_state(cfg, state)

    issue = buscar_issue(cfg, only, dry_run=dry_run, restart=restart, decisions=decisions)
    if not issue:
        if only is None:
            log(cfg, "sin issues para el agente")
        else:
            log(cfg, f"no hay nada para hacer con el issue #{only} (ver motivos arriba)")
        if dry_run:
            log(cfg, "DRY RUN: no se hizo push ni PR. No habia issue para trabajar.")
        return

    retomando = bool(issue.get("_resume"))
    done = issues_today(cfg, state)
    if only is None and not retomando and done >= cfg.max_issues_per_day:
        log(cfg, f"llegue al limite de {cfg.max_issues_per_day} issues por dia ({done} hoy); no tomo otro")
        return
    if only is None and not retomando and cfg.max_open_prs > 0:
        abiertos = contar_prs_abiertos(cfg)
        if abiertos >= cfg.max_open_prs:
            log(cfg, f"hay {abiertos} PR(s) abiertos (tope MAX_OPEN_PRS={cfg.max_open_prs}); "
                     f"no tomo un issue nuevo hasta que se mergeen o cierren")
            return

    ensure_labels(cfg, dry_run)
    if not dry_run:
        if not retomando:
            count_issue_today(cfg, state)  # retomar no gasta un issue nuevo del dia
        state["current"] = {"issue": issue["number"], "started": now_local(cfg).isoformat()}
        save_state(cfg, state)
    try:
        procesar_issue(cfg, issue, state, dry_run, restart=restart, decisions=decisions)
    finally:
        if not dry_run:
            state["current"] = None
            save_state(cfg, state)


def check_gh_auth(cfg: Config) -> None:
    if not env("GH_TOKEN") and not env("GITHUB_TOKEN"):
        log(cfg, "aviso: GH_TOKEN no esta definido; gh y git solo funcionan si ya hay sesion")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Agente que toma issues con label 'agente' y abre PRs.")
    ap.add_argument("--once", action="store_true", help="corre un solo ciclo y termina (ignora ACTIVE_HOURS)")
    ap.add_argument("--dry-run", action="store_true", help="trabaja solo en local: sin push, sin PR, sin labels ni comentarios")
    ap.add_argument("--issue", type=int, help="procesa este issue puntual (aunque no tenga el label 'agente')")
    ap.add_argument("--restart", action="store_true", help="descarta el checkpoint del issue y empieza de cero")
    ap.add_argument("--decision", action="append", default=[],
                    help="decision vinculante de Samuel para el issue (repetible; tambien se lee data/agent/decisiones/issue-<n>.md)")
    ap.add_argument("--list-models", action="store_true", help="lista los modelos del proxy (GET {base}/v1/models) y termina")
    args = ap.parse_args(argv)

    cfg = Config()
    if args.list_models:
        return list_models(cfg)
    check_gh_auth(cfg)
    install_signal_handlers()
    modo = "DRY-RUN (solo local)" if args.dry_run else "REAL (push y PR)"
    log(cfg, f"arranque del agente: modo {modo}, issue={args.issue if args.issue is not None else '(cola)'}"
             f"{', restart' if args.restart else ''}, logs en {cfg.logs_dir}")

    if args.once or args.issue is not None or args.dry_run or args.restart:
        try:
            run_cycle(cfg, dry_run=args.dry_run, only=args.issue, restart=args.restart, decisions=args.decision)
            return 0
        except Interrupted as e:
            log(cfg, f"corte: {e}")
            return 130
        except AgentError as e:
            log(cfg, f"error en el ciclo: {e.reason} {tail(e.log_text, 500)}")
            return 1
        except Exception as e:  # no dejamos morir el contenedor sin explicar por que
            log(cfg, f"error inesperado en el ciclo: {redact(repr(e))}")
            return 1

    log(cfg, f"agente iniciado: repo={cfg.repo} cada {cfg.poll_minutes:g} min, horario {cfg.active_hours} {cfg.tz_name}, "
             f"modelo={cfg.model or '(falta AGENT_MODEL)'} proxy={normalize_api_base(cfg.api_base)}, "
             f"max {cfg.max_issues_per_day} issues/dia, {cfg.issue_timeout_min} min por issue")
    sleeping_logged = False
    while True:
        if in_active_hours(cfg):
            sleeping_logged = False
            try:
                run_cycle(cfg)
            except Exception as e:
                log(cfg, f"error en el ciclo (se reintenta en el proximo): {redact(repr(e))}")
        elif not sleeping_logged:
            log(cfg, f"fuera de horario activo ({cfg.active_hours}); en pausa")
            sleeping_logged = True
        time.sleep(max(60.0, cfg.poll_minutes * 60))


if __name__ == "__main__":
    sys.exit(main())
