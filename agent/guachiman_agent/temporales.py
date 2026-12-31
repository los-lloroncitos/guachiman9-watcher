"""Archivos temporales del agente en el volumen de datos (r13.3).

En el PR #296, /tmp del contenedor quedó de solo lectura durante el smoke test.
Usamos DATA_DIR/agent/tmp y borramos cada carpeta al terminar, también si hubo un error.
"""
from __future__ import annotations

import contextlib
import functools
import os
import re
import shutil
import stat
import tempfile

from . import config

_actual: str | None = None
_VARIABLES = ("TMPDIR", "TMP", "TEMP", "GOTMPDIR")
_ERROR_ENTORNO = re.compile(
    r"read-only file system|no space left on device|disk quota exceeded|"
    r"\[Errno (?:28|30|122)\]|OSError\((?:28|30|122),",
    re.IGNORECASE,
)


def es_error_de_disco(output: str) -> bool:
    """Mira solo el último paso fallido, que es el que se le pasaría a Aider."""
    bloques = re.split(r"^\$ .*$", output or "", flags=re.MULTILINE)
    return bool(_ERROR_ENTORNO.search(bloques[-1]))


def compactar_errores(text: str) -> str:
    """Evita que cientos de errores iguales de borrado oculten el resto de la salida."""
    grupos: dict[str, int] = {}
    resultado: list[str | tuple[str]] = []
    for linea in (text or "").splitlines():
        m = _ERROR_ENTORNO.search(linea)
        if m and "cannot remove" in linea:
            clave = m.group(0).lower()
            grupos[clave] = grupos.get(clave, 0) + 1
            if grupos[clave] == 1:
                resultado.append(linea)
                resultado.append((clave,))
        else:
            resultado.append(linea)
    final = []
    for item in resultado:
        if isinstance(item, tuple):
            n = grupos[item[0]] - 1
            if n:
                final.append(f"... {n} error(es) adicional(es) al borrar archivos temporales: {item[0]}")
        else:
            final.append(item)
    return "\n".join(final)


def _base(cfg: config.Config) -> str:
    return os.path.abspath(os.path.join(cfg.agent_dir, "tmp"))


def _borrar(cfg: config.Config, carpeta: str) -> None:
    def reintentar(func, path, exc):
        try:
            padre = os.path.dirname(path)
            if not os.path.islink(padre):
                os.chmod(padre, stat.S_IRWXU)
            if os.path.isdir(path) and not os.path.islink(path):
                os.chmod(path, stat.S_IRWXU)
                shutil.rmtree(path)
            else:
                os.unlink(path)
        except OSError:
            pass

    if os.path.lexists(carpeta):
        shutil.rmtree(carpeta, onexc=reintentar)
    if os.path.lexists(carpeta):
        config.log(cfg, f"temporales: no pude borrar por completo {carpeta}")


def limpiar_restos(cfg: config.Config) -> None:
    """Borra restos de procesos terminados a la fuerza. Se llama con el candado global tomado."""
    base = _base(cfg)
    if not os.path.isdir(base):
        return
    try:
        nombres = os.listdir(base)
    except OSError as e:
        config.log(cfg, f"temporales: no pude revisar {base}: {e}")
        return
    for nombre in nombres:
        path = os.path.join(base, nombre)
        if nombre.startswith("ciclo-") and os.path.isdir(path) and not os.path.islink(path):
            _borrar(cfg, path)


def resumir_salida(output: list[str], limite: int) -> str:
    """Recorta la salida conservando un error de disco del último paso, si lo hubo."""
    completo = "\n\n".join(output)
    recortado = config.tail(completo, limite)
    if es_error_de_disco(completo) and not es_error_de_disco(recortado):
        ultimo = re.split(r"^\$ .*$", completo, flags=re.MULTILINE)[-1]
        linea = next(l for l in ultimo.splitlines() if _ERROR_ENTORNO.search(l))
        recortado += "\n" + linea
    return config.redact(recortado)


@contextlib.contextmanager
def usar(cfg: config.Config, prefijo: str = "ciclo-"):
    global _actual
    base = _actual or _base(cfg)
    try:
        os.makedirs(base, mode=0o700, exist_ok=True)
        carpeta = tempfile.mkdtemp(prefix=prefijo, dir=base)
    except OSError as e:
        raise config.AgentError(
            f"no pude crear la carpeta temporal del agente en {base}: {e.strerror or e}"
        ) from e

    anterior = _actual
    previo_temp = tempfile.tempdir
    previas = {k: os.environ.get(k) for k in _VARIABLES}
    try:
        _actual = carpeta
        tempfile.tempdir = carpeta
        for k in _VARIABLES:
            os.environ[k] = carpeta
        yield carpeta
    finally:
        for k, v in previas.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        tempfile.tempdir = previo_temp
        _actual = anterior
        _borrar(cfg, carpeta)


def con_temporales(func):
    """Crea una carpeta temporal propia durante todo el procesamiento de un issue."""
    @functools.wraps(func)
    def wrapper(cfg, *args, **kwargs):
        if _actual:
            return func(cfg, *args, **kwargs)
        with usar(cfg):
            return func(cfg, *args, **kwargs)
    return wrapper
