"""Pasos mecanicos pedidos por decisiones: cosas que Aider no puede hacer porque solo edita contenido.

Aider reescribe texto de archivos, pero no puede borrar un archivo del repo, cambiar el modo
ejecutable que git guarda (100644/100755) ni reescribir el cuerpo del PR. En el PR #291 quedaron
tres pedidos asi sin hacer. Este modulo los reconoce y los ejecuta el pipeline, sin modelo.

Formato de las decisiones mecanicas (prefijo al principio de la decision, sin distinguir mayusculas):
  borrar: <ruta>          -> git rm <ruta>
  ejecutable: <ruta>      -> git update-index --chmod=+x <ruta>
  cuerpo-pr: <markdown>   -> gh pr edit <PR> --body-file <archivo> (reemplaza el cuerpo entero)

Tambien se detectan frases comunes en texto libre, por ejemplo:
  "Borrar cmd/client/audio/audio_size_test.go: duplica los topes"
  "Dejar scripts/check-audio.sh ejecutable con git update-index --chmod=+x scripts/check-audio.sh"
Esas frases se convierten en pasos mecanicos y NO se le pasan a Aider.
"""
from __future__ import annotations

import os
import re
import tempfile

from . import config, git_ops, github
from .config import Config, log, redact

PREFIJOS = {"borrar": "borrar", "ejecutable": "ejecutable", "cuerpo-pr": "cuerpo-pr", "cuerpo_pr": "cuerpo-pr"}

# Una ruta "parece ruta" si tiene una barra o una extension conocida. Asi "Borrar el comentario"
# no se confunde con un pedido de borrar un archivo.
_RUTA = r"`?((?:[\w.\-]+/)*[\w\-]+(?:\.[\w\-]+)+|[\w.\-]+(?:/[\w.\-]+)+)`?"


def _limpiar_ruta(ruta: str) -> str:
    return ruta.strip().strip("`'\".,;:()")


def clasificar_decision(decision: str) -> dict | None:
    """Devuelve {tipo, valor, origen} si la decision es mecanica; None si es texto libre para Aider."""
    texto = (decision or "").strip()
    if not texto:
        return None

    # 1. Prefijo explicito: es la forma recomendada porque no depende de interpretar frases.
    m = re.match(r"^(borrar|ejecutable|cuerpo-pr|cuerpo_pr)\s*:\s*(.*)$", texto, re.IGNORECASE | re.DOTALL)
    if m:
        return {"tipo": PREFIJOS[m.group(1).lower()], "valor": m.group(2).strip(), "origen": texto}

    # 2. Heuristica: "git update-index --chmod=+x <ruta>" o "chmod +x <ruta>".
    m = re.search(r"(?:update-index\s+--chmod=\+x|chmod\s+\+x)\s+" + _RUTA, texto, re.IGNORECASE)
    if m:
        return {"tipo": "ejecutable", "valor": _limpiar_ruta(m.group(1)), "origen": texto}

    # 3. Heuristica: la decision empieza con "Borrar <ruta>" / "Eliminar <ruta>".
    m = re.match(r"^(?:borrar|eliminar|borrá|elimina)\s+(?:el\s+archivo\s+)?" + _RUTA, texto, re.IGNORECASE)
    if m:
        return {"tipo": "borrar", "valor": _limpiar_ruta(m.group(1)), "origen": texto}
    return None


def separar_decisiones(decisiones: list[str]) -> tuple[list[dict], list[str]]:
    """Separa las decisiones en pasos mecanicos (los hace el pipeline) y texto libre (va a Aider)."""
    mecanicas: list[dict] = []
    libres: list[str] = []
    for d in decisiones or []:
        paso = clasificar_decision(d)
        if paso:
            mecanicas.append(paso)
        else:
            libres.append(d)
    return mecanicas, libres


def validar_ruta(repo_dir: str, ruta: str) -> str | None:
    """Devuelve el motivo si la ruta no sirve; None si es una ruta relativa dentro del repo.

    Por que: una decision viene de afuera (cola o CLI). Nunca debe poder tocar archivos fuera
    del clon, por ejemplo con '../' o con una ruta absoluta."""
    if not ruta:
        return "ruta vacia"
    if os.path.isabs(ruta) or ruta.startswith("~"):
        return f"'{ruta}' es una ruta absoluta"
    partes = ruta.replace("\\", "/").split("/")
    if ".." in partes:
        return f"'{ruta}' sale del repo con '..'"
    if ".git" in partes:
        return f"'{ruta}' apunta a .git"
    base = os.path.realpath(repo_dir)
    destino = os.path.realpath(os.path.join(base, ruta))
    if destino != base and not destino.startswith(base + os.sep):
        return f"'{ruta}' queda fuera del repo"
    return None


def _git(cfg: Config, *args) -> tuple[int, str]:
    proc = config.run(["git", *args], cwd=cfg.repo_dir, timeout=120)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def paso_borrar(cfg: Config, ruta: str, dry_run: bool) -> tuple[bool, str]:
    """Borra un archivo del repo con git rm (queda borrado tambien en el indice)."""
    motivo = validar_ruta(cfg.repo_dir, ruta)
    if motivo:
        return False, f"borrar {ruta}: {motivo}"
    completo = os.path.join(cfg.repo_dir, ruta)
    rc, salida = _git(cfg, "ls-files", "--error-unmatch", ruta)
    if rc != 0 and not os.path.exists(completo):
        # Si ya no existe, el pedido ya esta cumplido: no es un fallo.
        return True, f"borrar {ruta}: ya no existia en la rama"
    if os.path.isdir(completo):
        return False, f"borrar {ruta}: es una carpeta, solo se borran archivos"
    rc, salida = _git(cfg, "rm", "-q", "--", ruta)
    if rc != 0:
        return False, f"borrar {ruta}: git rm fallo: {redact(salida.strip())[:200]}"
    return True, f"borrado {ruta} (git rm)"


def paso_ejecutable(cfg: Config, ruta: str, dry_run: bool) -> tuple[bool, str]:
    """Deja un archivo ejecutable EN GIT (modo 100755). chmod +x local no alcanza si git no lo registra."""
    motivo = validar_ruta(cfg.repo_dir, ruta)
    if motivo:
        return False, f"ejecutable {ruta}: {motivo}"
    rc, salida = _git(cfg, "ls-files", "--stage", "--", ruta)
    if rc != 0 or not salida.strip():
        return False, f"ejecutable {ruta}: el archivo no existe en la rama"
    rc, salida = _git(cfg, "update-index", "--chmod=+x", "--", ruta)
    if rc != 0:
        return False, f"ejecutable {ruta}: git update-index fallo: {redact(salida.strip())[:200]}"
    try:
        os.chmod(os.path.join(cfg.repo_dir, ruta), 0o755)
    except OSError:
        pass
    rc, salida = _git(cfg, "ls-files", "--stage", "--", ruta)
    if not salida.startswith("100755"):
        return False, f"ejecutable {ruta}: git sigue registrando {salida.split()[0] if salida.split() else '?'}"
    return True, f"{ruta} ejecutable en git (100755)"


def aplicar_pasos_de_archivos(cfg: Config, pasos: list[dict], dry_run: bool, branch: str = "") -> list[dict]:
    """Ejecuta borrar/ejecutable y devuelve cada paso con su resultado (ok, detalle)."""
    resultados = []
    for paso in pasos:
        if paso["tipo"] == "borrar":
            ok, detalle = paso_borrar(cfg, paso["valor"], dry_run)
        elif paso["tipo"] == "ejecutable":
            ok, detalle = paso_ejecutable(cfg, paso["valor"], dry_run)
        else:
            continue
        log(cfg, f"paso mecanico {'OK' if ok else 'FALLO'}: {detalle}")
        resultados.append({**paso, "ok": ok, "detalle": detalle})
    if any(r["ok"] for r in resultados):
        # Commit propio para que el cambio mecanico quede en la rama aunque Aider no toque nada.
        git_ops.commit_cambios(cfg, branch, "chore: pasos mecanicos pedidos en decisiones")
    return resultados


def cuerpo_pedido(pasos: list[dict]) -> str | None:
    """Ultimo cuerpo de PR pedido (si hay varios, gana el ultimo)."""
    cuerpos = [p["valor"] for p in pasos if p["tipo"] == "cuerpo-pr" and p["valor"].strip()]
    return cuerpos[-1] if cuerpos else None


def aplicar_cuerpo_pr(cfg: Config, pr: dict | None, cuerpo: str, issue_n: int, dry_run: bool) -> tuple[bool, str]:
    """Reescribe el cuerpo del PR con gh pr edit --body-file, despues de que el pipeline lo actualizo."""
    if not cuerpo.strip():
        return False, "cuerpo-pr: el cuerpo pedido esta vacio"
    if f"Closes #{issue_n}" not in cuerpo and f"closes #{issue_n}" not in cuerpo.lower():
        # Sin esta linea GitHub no vincula el PR con el issue.
        cuerpo = cuerpo.rstrip() + f"\n\nCloses #{issue_n}\n"
    if dry_run or not pr or not pr.get("number"):
        if dry_run:
            log(cfg, f"[dry-run] cuerpo-pr: no reescribo el cuerpo. Cuerpo pedido:\n{cuerpo}")
            return True, "cuerpo-pr: dry-run, no se escribio"
        return False, "cuerpo-pr: no hay PR para reescribir"
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(cuerpo)
        ruta = f.name
    try:
        ok = github.gh_ok(cfg, ["pr", "edit", str(pr["number"]), "-R", cfg.repo, "--body-file", ruta],
                          f"reescribir el cuerpo del PR #{pr['number']}")
    finally:
        os.unlink(ruta)
    if not ok:
        return False, f"cuerpo-pr: gh pr edit fallo en el PR #{pr['number']}"
    return True, f"cuerpo del PR #{pr['number']} reescrito con el texto pedido"


def fallos_mecanicos(run) -> list[str]:
    return [r["detalle"] for r in getattr(run, "resultados_mecanicos", []) if not r["ok"]]


def finalizar_cuerpo_pr(run) -> None:
    """Ultimo paso: reescribe el cuerpo del PR si una decision lo pidio, y deja todo en el reporte.

    Si algun paso mecanico fallo, el PR pasa a borrador (trabajo incompleto) y se pone agente:fallo:
    un fallo nunca queda en silencio."""
    pasos = getattr(run, "pasos_mecanicos", []) or []
    if not pasos:
        return
    cfg = run.cfg
    resultados = list(getattr(run, "resultados_mecanicos", []))
    cuerpo = cuerpo_pedido(pasos)
    if cuerpo is not None:
        ok, detalle = aplicar_cuerpo_pr(cfg, run.pr, cuerpo, run.n, run.dry_run)
        log(cfg, f"paso mecanico {'OK' if ok else 'FALLO'}: {detalle}")
        resultados.append({"tipo": "cuerpo-pr", "valor": "(cuerpo)", "origen": "cuerpo-pr", "ok": ok, "detalle": detalle})
    run.report.pasos_mecanicos = resultados
    fallos = [r["detalle"] for r in resultados if not r["ok"]]
    if fallos and not run.dry_run:
        log(cfg, f"issue #{run.n}: {len(fallos)} paso(s) mecanico(s) fallaron; marco el PR como trabajo incompleto")
        if run.pr and run.pr.get("number"):
            github.gh_ok(cfg, ["pr", "ready", str(run.pr["number"]), "-R", cfg.repo, "--undo"],
                         f"pasar el PR #{run.pr['number']} a borrador")
            run.pr["draft"] = True
        github.set_labels(cfg, run.n, [config.LABEL_FAIL], [], dry_run=False)
        run.report.draft_reasons = list(run.report.draft_reasons) + [f"paso mecanico fallido: {f}" for f in fallos]
        if run.result == "pr_listo":
            run.result = "pr_borrador"

