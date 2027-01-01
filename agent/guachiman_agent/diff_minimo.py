"""Diff minimo: saca de los archivos Go los cambios que son solo espacios o lineas en blanco.

Por que existe: Aider a veces reacomoda espacios o lineas en blanco de codigo que el issue
no pedia tocar (en el PR #292 cambio la linea en blanco y la alineacion del comentario de
`carModelMinY` en `gameplay.go`). El post-proceso anterior solo revertia un archivo si TODO
el archivo era ruido de espacios; si el archivo tenia ademas cambios reales, el ruido quedaba.
Aca miramos hunk por hunk: si un hunk desaparece al ignorar espacios y lineas en blanco,
es cosmetico y devolvemos esas lineas a como estaban en la base.

Como lo hacemos sin parsear el diff a mano: `difflib.SequenceMatcher` alinea las lineas de la
base y de la version actual. Cada bloque que no es "equal" es un hunk. Para saber si un hunk
es solo espacios, comparamos sus lineas normalizadas (sin espacios) y sin lineas en blanco."""
from __future__ import annotations

import difflib
import os
import re

from .config import Config, log
from .git_ops import archivos_en_rama_raw, git


def _normalizar(linea: str) -> str:
    """Linea sin ningun espacio: asi 'a  b' y 'a\tb' cuentan como la misma linea (como `git diff -w`)."""
    return re.sub(r"\s+", "", linea)


def hunk_solo_espacios(viejas: list[str], nuevas: list[str]) -> bool:
    """True si el hunk solo cambia espacios o lineas en blanco.

    Sacamos las lineas en blanco (equivale a `--ignore-blank-lines`) y comparamos el resto
    sin espacios (equivale a `-w`). Si queda lo mismo, el hunk no cambia codigo."""
    a = [_normalizar(l) for l in viejas if _normalizar(l)]
    b = [_normalizar(l) for l in nuevas if _normalizar(l)]
    return a == b


def quitar_hunks_cosmeticos(base: str, actual: str) -> tuple[str, int]:
    """Devuelve (texto limpio, cantidad de hunks cosmeticos restaurados desde la base).

    Los hunks con cambios reales se conservan tal cual estan en la version actual."""
    base_lineas = base.splitlines(keepends=True)
    act_lineas = actual.splitlines(keepends=True)
    matcher = difflib.SequenceMatcher(a=base_lineas, b=act_lineas, autojunk=False)
    salida: list[str] = []
    restaurados = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            salida.extend(act_lineas[j1:j2])
            continue
        viejas = base_lineas[i1:i2]
        nuevas = act_lineas[j1:j2]
        if hunk_solo_espacios(viejas, nuevas):
            salida.extend(viejas)
            restaurados += 1
        else:
            salida.extend(nuevas)
    return "".join(salida), restaurados


def limpiar_diff_minimo(cfg: Config) -> list[str]:
    """Paso fijo: en cada .go modificado (que ya existia en la base) restaura los hunks cosmeticos.

    Devuelve la lista de archivos corregidos. No toca archivos nuevos (no tienen base)
    ni archivos que no son Go."""
    from . import ajustes_r134
    if ajustes_r134.conservar_formato(cfg):
        # r13.4: en un issue de formato (gofmt) los hunks de solo espacios son el objetivo, no ruido.
        log(cfg, "diff minimo: el issue es de formato; conservo los cambios que son solo espacios")
        return []
    corregidos: list[str] = []
    base_ref = f"origin/{cfg.base_branch}"
    for rel in archivos_en_rama_raw(cfg):
        if not rel.endswith(".go"):
            continue
        full = os.path.join(cfg.repo_dir, rel)
        if not os.path.isfile(full):
            continue
        proc = git(cfg, "show", f"{base_ref}:{rel}", check=False)
        if proc.returncode != 0:
            continue  # archivo nuevo en la rama
        try:
            with open(full, "rb") as f:
                actual_bytes = f.read()
        except OSError:
            continue
        base = proc.stdout
        actual = actual_bytes.decode("utf-8", errors="replace")
        if base == actual:
            continue
        limpio, restaurados = quitar_hunks_cosmeticos(base, actual)
        if restaurados and limpio != actual:
            with open(full, "w", encoding="utf-8", newline="") as f:
                f.write(limpio)
            corregidos.append(rel)
            log(cfg, f"diff minimo: en '{rel}' restaure {restaurados} hunk(s) que solo cambiaban espacios o lineas en blanco")
    if not corregidos:
        log(cfg, "diff minimo: no hay cambios de solo espacios en los archivos Go")
    return corregidos
