"""Candado global de corridas y carpeta de trabajo propia para cada issue.

Por que existe: el servicio `agent` (polling cada 15 minutos) y una corrida manual
`docker compose run --rm agent --issue N` comparten el mismo volumen ./data. El 26/12/2026
una corrida manual de #195 entro mientras el polling trabajaba #176 en el mismo clon, y
archivos de #176 terminaron commiteados en el PR de #195 (#287).

Dos defensas independientes (defensa en profundidad):

1. **Candado global** (`data/agent/run.lock`). Usa `fcntl.flock`, un candado del sistema
   operativo sobre un archivo. Mientras un proceso lo tiene, ningun otro proceso (ni otro
   contenedor que monte el mismo volumen) puede tomarlo. Ventaja clave: si el proceso muere,
   el kernel suelta el candado solo, asi que un crash nunca deja el candado tomado para siempre.
   - Corrida manual (`--issue N`): espera con un log narrado hasta que se libere.
   - Polling: no espera, saltea el ciclo y vuelve a intentar en la proxima vuelta.
   En el archivo guardamos quien lo tiene (PID, hostname, hora, issue) para los logs y para
   detectar duenos viejos: un PID muerto (si es del mismo contenedor) o una corrida mas larga
   que ISSUE_TIMEOUT mas un margen. Como el kernel ya suelta el candado si el dueno muere,
   un dueno "viejo" que sigue tomado se avisa pero NO se le saca a la fuerza: sacarselo
   podria volver a mezclar dos corridas.

2. **Una carpeta de trabajo por issue** (`data/agent/work/issue-<n>`). Cada issue tiene su
   propio clon. Elegimos clones separados y no `git worktree` porque un worktree comparte
   el directorio `.git` con el clon principal (referencias, configuracion) y deja `.git` como
   archivo en vez de carpeta, lo que obligaria a cambiar varias partes del agente. Un clon
   aparte es mas simple de entender y aisla todo: si alguien se saltea el candado, igual no
   puede mezclar archivos de otro issue. Para no bajar el repo de GitHub cada vez, el clon
   nuevo se copia del clon viejo compartido si existe (`git clone --local`) y despues
   `preparar_rama` lo actualiza con `git fetch`.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import socket
import time

from .config import Config, log, now_local

# Margen extra sobre ISSUE_TIMEOUT_MINUTES antes de considerar "viejo" al dueno del candado.
# Un ciclo puede durar mas que un issue (vigila el CI de PRs anteriores, que espera hasta
# CI_WAIT_MINUTES), por eso sumamos margen en vez de usar el timeout pelado.
MARGEN_CANDADO_MIN = 30
# Cada cuanto avisamos, mientras esperamos, que seguimos esperando.
AVISO_ESPERA_S = 60


def ruta_candado(cfg: Config) -> str:
    return os.path.join(cfg.agent_dir, "run.lock")


def _leer_dueno(fd: int) -> dict:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096).decode("utf-8", "replace").strip()
        datos = json.loads(raw) if raw else {}
        return datos if isinstance(datos, dict) else {}
    except (OSError, ValueError):
        return {}


def _pid_vivo(pid: int) -> bool:
    """True si existe un proceso con ese PID en ESTE contenedor.

    Ojo: cada contenedor tiene su propio espacio de PIDs, asi que esto solo sirve
    cuando el dueno corre en el mismo contenedor (mismo hostname)."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def describir_dueno(cfg: Config, dueno: dict) -> tuple[str, bool]:
    """Arma un texto legible del dueno y dice si parece viejo (muerto o demasiado antiguo)."""
    if not dueno:
        return "otro proceso (sin datos del dueno)", False
    pid = dueno.get("pid")
    host = dueno.get("hostname", "?")
    desde = dueno.get("desde_epoch")
    try:
        edad_min = (time.time() - float(desde)) / 60 if desde is not None else None
    except (TypeError, ValueError):
        edad_min = None
    partes = [f"PID {pid} en {host}"]
    if dueno.get("issue"):
        partes.append(f"issue #{dueno['issue']}")
    if dueno.get("modo"):
        partes.append(f"modo {dueno['modo']}")
    if edad_min is not None:
        partes.append(f"desde hace {edad_min:.0f} min")
    viejo = False
    limite = cfg.issue_timeout_min + MARGEN_CANDADO_MIN
    if edad_min is not None and edad_min > limite:
        viejo = True
    # Solo podemos comprobar si el PID murio si es del mismo contenedor.
    try:
        if pid and host == socket.gethostname() and not _pid_vivo(int(pid)):
            viejo = True
    except (TypeError, ValueError):
        pass
    return ", ".join(partes), viejo


class CandadoCorrida:
    """Candado exclusivo de corrida."""

    def __init__(self, cfg: Config, modo: str = "manual", issue: int | None = None) -> None:
        self.cfg = cfg
        self.modo = modo
        self.issue = issue
        self.fd: int | None = None
        self.dueno_actual: dict = {}

    def intentar(self) -> bool:
        """Intenta tomar el candado sin esperar. True si lo conseguimos."""
        os.makedirs(self.cfg.agent_dir, exist_ok=True)
        fd = os.open(ruta_candado(self.cfg), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            # LOCK_EX = exclusivo, LOCK_NB = no bloquear: si otro lo tiene, falla enseguida
            # y nosotros decidimos si esperar o saltear.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                os.close(fd)
                raise
            self.dueno_actual = _leer_dueno(fd)
            os.close(fd)
            return False
        # Conseguimos el candado. Si el archivo tenia datos de un dueno anterior, ese proceso
        # ya no lo tiene (si no, flock no nos lo habria dado): era un candado viejo, lo pisamos.
        anterior = _leer_dueno(fd)
        self.fd = fd
        if anterior:
            texto, viejo = describir_dueno(self.cfg, anterior)
            if viejo:
                log(self.cfg, f"candado: el dueno anterior ({texto}) ya no esta; el candado estaba viejo y lo tomo")
        self._escribir_dueno()
        return True

    def _escribir_dueno(self) -> None:
        if self.fd is None:
            return
        datos = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "desde": now_local(self.cfg).isoformat(timespec="seconds"),
            "desde_epoch": time.time(),
            "modo": self.modo,
            "issue": self.issue,
        }
        raw = json.dumps(datos).encode("utf-8")
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, raw)

    def anotar_issue(self, issue: int | None) -> None:
        """Cuando el ciclo elige un issue, lo anotamos para que quien espera sepa que corre."""
        self.issue = issue
        self._escribir_dueno()

    def tomar(self, esperar: bool, intervalo_s: float = 5) -> bool:
        """Toma el candado. Si esta ocupado: espera (esperar=True) o devuelve False."""
        avisado = 0.0
        while True:
            if self.intentar():
                if avisado:
                    log(self.cfg, "candado: se libero, arranco mi corrida")
                return True
            texto, viejo = describir_dueno(self.cfg, self.dueno_actual)
            extra = ""
            if viejo:
                extra = (" Parece viejo, pero el sistema dice que sigue tomado: no se lo saco a la fuerza."
                         " Si estas seguro de que no hay otra corrida, revisa `docker compose ps`.")
            if not esperar:
                log(self.cfg, f"candado: hay otra corrida del agente en curso ({texto}); "
                              f"salteo este ciclo y pruebo en la proxima vuelta.{extra}")
                return False
            ahora = time.monotonic()
            if not avisado or ahora - avisado >= AVISO_ESPERA_S:
                log(self.cfg, f"candado: hay otra corrida del agente en curso ({texto}); "
                              f"espero a que termine para no mezclar archivos entre issues.{extra}")
                avisado = ahora
            time.sleep(intervalo_s)

    def soltar(self) -> None:
        if self.fd is None:
            return
        try:
            # Borramos los datos del dueno antes de soltar, para que el archivo no confunda.
            os.ftruncate(self.fd, 0)
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None


# ---------------------------------------------------------------- Carpeta por issue

def carpeta_del_issue(cfg: Config, number: int) -> str:
    return os.path.join(cfg.agent_dir, "work", f"issue-{int(number)}")


def usar_carpeta_del_issue(cfg: Config, number: int) -> str:
    """Hace que todas las operaciones de git/go/Aider de esta corrida usen el clon del issue."""
    destino = carpeta_del_issue(cfg, number)
    if cfg.repo_dir != destino:
        cfg.repo_dir = destino
        log(cfg, f"carpeta de trabajo del issue #{number}: {destino} "
                 f"(un clon propio por issue, asi otra corrida no puede mezclar archivos)")
    return destino


def sembrar_desde_clon_compartido(cfg: Config) -> bool:
    """Si el clon del issue no existe y hay un clon viejo compartido, lo copiamos localmente.

    `git clone --local` es rapido y no baja nada de GitHub. Despues `preparar_rama` hace
    `git fetch`, asi que igual trabajamos con el ultimo main. Devuelve True si sembro."""
    viejo = cfg.shared_repo_dir
    if os.path.abspath(cfg.repo_dir) == os.path.abspath(viejo):
        return False
    if os.path.exists(cfg.repo_dir) or not os.path.isdir(os.path.join(viejo, ".git")):
        return False
    os.makedirs(os.path.dirname(cfg.repo_dir), exist_ok=True)
    from . import config
    # --no-hardlinks: copiamos los objetos en vez de compartirlos, asi un `git gc` o una
    # limpieza en un clon nunca puede romper los objetos del otro.
    proc = config.run(["git", "clone", "--local", "--no-hardlinks", viejo, cfg.repo_dir], timeout=900)
    if proc.returncode != 0:
        # Si la copia falla, borramos el resto y dejamos que ensure_clone clone desde GitHub.
        shutil.rmtree(cfg.repo_dir, ignore_errors=True)
        log(cfg, "aviso: no pude copiar el clon compartido; clonare desde GitHub")
        return False
    log(cfg, f"copie el clon compartido {viejo} a {cfg.repo_dir} (sin volver a bajar el repo)")
    return True
