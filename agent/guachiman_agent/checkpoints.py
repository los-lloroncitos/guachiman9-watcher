"""Estado diario (`state.json`), señales de corte y checkpoints atómicos por issue.

Cada etapa completada se guarda en `data/agent/state/issue-<n>.json` mediante escritura
atómica (archivo temporal + `os.replace`). Si el contenedor se detiene o recibe SIGTERM,
la próxima corrida retoma desde la última etapa guardada sin volver a llamar a Aider."""
from __future__ import annotations

import json
import os
import signal

from . import config
from .config import Config, log, now_local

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
    # r13.2: "decisiones_sin_cambios" tampoco se retoma: la proxima ronda de la cola vuelve a aplicar las decisiones.
    if status in ("done", "sin_cambios", "decisiones_sin_cambios"):
        return False
    if status == "failed" and (stage_done(cp, "done") or cp.get("pr")):
        return False
    return True




def marcar_ci_en_checkpoint(cfg: Config, issue_n: int, resultado: str, dry_run: bool) -> None:
    cp = load_checkpoint(cfg, issue_n, dry_run)
    if cp:
        cp["ci_result"] = resultado
        mark_stage(cfg, cp, "ci_checked", dry_run)


