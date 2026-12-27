"""Configuración, constantes, logging seguro y ejecución de procesos externos.

Centraliza la lectura de variables de entorno, el objeto `Config`, la redacción de
secretos (`redact`) y el wrapper `run` para ejecutar git/gh/go/aider con timeout."""
from __future__ import annotations

import datetime as dt
import os
import re
import signal  # para matar el grupo de procesos cuando un comando se pasa de tiempo
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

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
        self._repo_dir: str | None = None  # lo fija candado.usar_carpeta_del_issue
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
        # Cola de decisiones de Tito en Upstash Redis (REST). Sin URL o token, la cola queda apagada.
        self.upstash_url = env("UPSTASH_REDIS_REST_URL")
        self.upstash_token = env("UPSTASH_REDIS_REST_TOKEN")
        # Topes de rondas automaticas por PR: evitan que agente y revisor se pasen feedback sin fin.
        # Tope blando: hasta aca las rondas corren solas. Compatibilidad: si solo existe la variable
        # vieja AGENT_MAX_RONDAS_AUTO (instalaciones r10/r11), ese valor es el tope blando.
        if env("AGENT_RONDAS_BLANDO"):
            self.rondas_blando = env_int("AGENT_RONDAS_BLANDO", 3)
        else:
            self.rondas_blando = env_int("AGENT_MAX_RONDAS_AUTO", 3)
        # Tope duro: pasado este numero, el agente se rinde y pone agente:fallo.
        self.rondas_duro = env_int("AGENT_RONDAS_DURO", 6)
        # Si alguien configura el duro por debajo del blando, el duro no puede ser menor:
        # si no, las rondas que el blando deja correr solas caerian directo en agente:fallo.
        if self.rondas_duro < self.rondas_blando:
            self.rondas_duro = self.rondas_blando
        # Nombre viejo, por si algun codigo o prueba todavia lo lee: es el tope blando.
        self.max_rondas_auto = self.rondas_blando
        # Lo completa cola_decisiones mientras corre una entrada, para que el reporte diga de donde vino.
        self.origen_corrida: dict | None = None
        # r13: etapa final que termina el PR solo (diff minimo, capturas, plantilla, salir de borrador).
        self.terminar_pr = env_bool("AGENT_TERMINAR_PR", True)
        self.diff_minimo = env_bool("AGENT_DIFF_MINIMO", True)
        self.capturas_auto = env_bool("AGENT_CAPTURAS", True)
        self.capturas_max = max(1, min(3, env_int("AGENT_CAPTURAS_MAX", 3)))
        # Pixeles distintos minimos contra la linea de base para aceptar que una captura muestra el cambio.
        # En #292 el escenario roto diferia en 2280 pixeles (texto del debug) y el arreglado en 10077.
        self.captura_min_pixeles = env_int("AGENT_CAPTURA_MIN_PIXELES", 4000)
        # Espera maxima del CI del head antes de decidir si sale de borrador.
        self.terminar_ci_min = env_int("AGENT_TERMINAR_CI_MIN", self.ci_wait_min)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)

    @property
    def agent_dir(self) -> str:
        return os.path.join(self.data_dir, "agent")

    @property
    def shared_repo_dir(self) -> str:
        """Clon compartido de las versiones anteriores. Ya no se trabaja ahi: solo sirve
        como semilla para crear rapido el clon propio de cada issue."""
        return os.path.join(self.agent_dir, "repo")

    @property
    def repo_dir(self) -> str:
        """Carpeta de trabajo de la corrida actual.

        Antes era siempre data/agent/repo, compartida por todas las corridas. Ahora cada
        issue usa data/agent/work/issue-<n> (ver candado.usar_carpeta_del_issue). Mientras
        no se eligio issue, apunta al clon compartido."""
        return self._repo_dir or self.shared_repo_dir

    @repo_dir.setter
    def repo_dir(self, value: str) -> None:
        self._repo_dir = value

    @property
    def state_path(self) -> str:
        return os.path.join(self.agent_dir, "state.json")

    @property
    def logs_dir(self) -> str:
        return os.path.join(self.agent_dir, "logs")

    @property
    def decisiones_dir(self) -> str:
        return os.path.join(self.agent_dir, "decisiones")

    @property
    def runs_dir(self) -> str:
        return os.path.join(self.agent_dir, "runs")



def now_local(cfg: Config) -> dt.datetime:
    return dt.datetime.now(cfg.tz)


def redact(text: str) -> str:
    """Saca secretos de cualquier texto antes de loguearlo o comentarlo en GitHub."""
    if not text:
        return text
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "AIDER_OPENAI_API_KEY", "UPSTASH_REDIS_REST_TOKEN"):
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

