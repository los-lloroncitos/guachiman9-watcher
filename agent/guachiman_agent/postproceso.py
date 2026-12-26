"""Post-procesamiento de cambios en la rama (antes de cada commit y tras Aider).

Abarca archivos sin commitear y archivos ya commiteados en la rama (`origin/main...HEAD`):
1. Elimina o reubica archivos con rutas sospechosas (prosa del modelo en el nombre).
2. Aplica `gofmt -w` a los `.go` tocados.
3. Limpia espacios finales sin cambiar el fin de línea.
4. Restaura CRLF/LF originales comparando en bytes contra `origin/main`.
5. Compara `git diff` vs `git diff -w` para revertir ruido puro de espacios o avisar reformateos."""
from __future__ import annotations

import os
import re
import subprocess

from . import config
from .config import Config, log, redact
from .git_ops import _git_status_entries, archivos_en_rama_raw, git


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
    proc = config.run(["gofmt", "-w", *go_files], cwd=cfg.repo_dir, timeout=60)
    if proc.returncode != 0:
        log(cfg, f"aviso: gofmt -w devolvio codigo {proc.returncode}: {redact((proc.stderr or '').strip())[:200]}")
        return []
    log(cfg, f"formato: aplique gofmt -w en {len(go_files)} archivo(s) Go")
    return go_files


def postprocesar_cambios_aider(cfg: Config, report=None) -> list[str]:
    """Sanea rutas basura, formatea Go con gofmt, limpia espacios, restaura fines de linea y frena reformateos.

    Si se pasa `report` (un `RunReport`), registra cada acción realizada para el reporte por corrida.
    Devuelve advertencias de reformateo excesivo (si quedan) para mandar el PR a borrador."""
    saneados = sanear_archivos_sospechosos(cfg)
    formateados = formatear_go(cfg)
    limpiados = limpiar_espacios_finales(cfg)
    restaurados = restaurar_fines_de_linea(cfg)
    warnings = detectar_y_limpiar_ruido_formato(cfg)
    if report is not None:
        for a in saneados:
            report.registrar_postproceso(a)
        if formateados:
            report.registrar_postproceso(f"gofmt -w aplicado en {len(formateados)} archivo(s): {', '.join(formateados[:8])}")
        if limpiados:
            report.registrar_postproceso(f"espacios finales limpiados en {len(limpiados)} archivo(s): {', '.join(limpiados[:8])}")
        if restaurados:
            report.registrar_postproceso(f"fines de línea restaurados en {len(restaurados)} archivo(s): {', '.join(restaurados[:8])}")
        for w in warnings:
            report.registrar_postproceso(f"alerta de formato: {w}")
    return warnings


