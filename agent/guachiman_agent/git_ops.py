"""Operaciones seguras con Git: clonado, ramas `agente/`, estado, commit y push.

Reglas de seguridad aplicadas acá:
- Nunca trabaja ni pushea sobre `main`, nunca hace force-push.
- Solo permite ramas con prefijo `agente/` (`assert_agent_branch`).
- Antes de cada commit corre el post-proceso (`postprocesar_cambios_aider`) para
  evitar archivos basura, espacios finales o cambios de fin de línea."""
from __future__ import annotations

import os
import re
import subprocess
import unicodedata

from . import config
from .config import (
    AIDER_JUNK,
    AgentError,
    BRANCH_PREFIX,
    CONV_RE,
    Config,
    GIT_EMAIL,
    GIT_NAME,
    SafetyError,
    log,
    redact,
)

def git(cfg: Config, *args: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
    proc = config.run(["git", *args], cwd=cfg.repo_dir, timeout=timeout)
    if check and proc.returncode != 0:
        raise AgentError(f"git {args[0]} fallo", redact((proc.stderr or proc.stdout).strip()))
    return proc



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
        # Carpeta por issue: si hay un clon viejo compartido, lo copiamos en vez de bajarlo.
        from . import candado
        candado.sembrar_desde_clon_compartido(cfg)
    if not os.path.isdir(os.path.join(cfg.repo_dir, ".git")):
        log(cfg, f"clono {cfg.repo} en {cfg.repo_dir}")
        # El helper de credenciales tiene que estar ya en el clone: si no, git pide usuario y falla sin TTY.
        proc = config.run(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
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



def commits_ahead(cfg: Config) -> int:
    proc = git(cfg, "rev-list", "--count", f"origin/{cfg.base_branch}..HEAD", check=False)
    try:
        return int(proc.stdout.strip() or 0)
    except ValueError:
        return 0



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
    from . import postproceso
    postproceso.postprocesar_cambios_aider(cfg)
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




def hay_trabajo(cfg: Config) -> bool:
    """Hay algo para mostrar? Cambios sin commitear o commits propios en la rama."""
    return bool(changed_files(cfg)) or commits_ahead(cfg) > 0



def hay_trabajo_seguro(cfg: Config, branch: str) -> bool:
    try:
        asegurar_en_rama(cfg, branch)
        return hay_trabajo(cfg)
    except Exception:
        return False


