"""Etapa final: el agente termina el PR solo (diff minimo, capturas, plantilla y salir de borrador).

Antes, un cambio visual dejaba el PR en borrador con "Pendiente de capturas" y una persona
tenia que sacar las capturas, limpiar cambios de espacios, completar la plantilla y sacarlo
de borrador (paso en el PR #292). Esta etapa hace esos pasos fijos, en orden:

1. Diff minimo: restaurar hunks que solo cambian espacios (diff_minimo.py) y reverificar.
2. Si hay cambio visual: elegir escenarios, capturar bajo xvfb, revisar que muestren el cambio
   y subirlos con scripts/pr-shots.sh.
3. Reescribir el cuerpo con la plantilla del equipo, con las capturas incrustadas.
4. Esperar el CI del head. Si esta verde y no queda nada pendiente, `gh pr ready`.
   Si no, queda en borrador con el motivo exacto.

Nunca mergea y no comenta en GitHub."""
from __future__ import annotations

import os
import re
import tempfile
import time

from . import capturas, config, diff_minimo, git_ops, github, mecanicos, postproceso, verificacion
from .config import Config, Deadline, log, redact

MOTIVO_VISUAL = "cambio visual: faltan capturas"


def decidir_listo(ci: str, pendientes: list[str]) -> tuple[bool, str]:
    """Decide si el PR puede salir de borrador. Devuelve (listo, motivo).

    Solo sale de borrador si el CI del head esta verde Y no queda ningun pendiente
    (verificacion en rojo, capturas fallidas, alcance incompleto, decisiones abiertas...)."""
    pendientes = [p for p in pendientes if p]
    if pendientes:
        return False, "quedan pendientes: " + "; ".join(pendientes)
    if ci == "success":
        return True, "CI en verde y sin pendientes"
    if ci == "failure":
        return False, "el CI del head esta en rojo"
    if ci == "timeout":
        return False, "el CI del head no termino dentro del tiempo de espera"
    return False, f"el CI del head no esta en verde (estado: {ci})"


def esperar_ci(cfg: Config, sha: str, minutos: float, intervalo: float = 30) -> str:
    """Consulta el CI del commit cada `intervalo` segundos hasta que termine o se acabe el tiempo.

    Devuelve 'success', 'failure', 'timeout' o el ultimo estado visto."""
    fin = time.monotonic() + minutos * 60
    ultimo = "none"
    while True:
        try:
            ultimo, _ = github.ci_state(cfg, sha)
        except Exception as e:  # un error de red puntual no debe tirar la etapa
            log(cfg, f"terminar: no pude leer el CI ({redact(str(e))[:120]}); reintento")
        if ultimo in ("success", "failure"):
            return ultimo
        if time.monotonic() >= fin:
            return "timeout" if ultimo in ("pending", "none") else ultimo
        time.sleep(intervalo)


def reemplazar_seccion_capturas(body: str, markdown: str) -> str:
    """Cambia el contenido de la seccion "## Capturas / clip" por `markdown` (igual que pr-shots.sh --edit)."""
    m = re.search(r"^## Capturas / clip[^\n]*\n", body, re.M)
    if not m:
        return body.rstrip() + "\n\n## Capturas / clip\n" + markdown + "\n"
    nxt = re.search(r"^(## |---\s*$)", body[m.end():], re.M)
    fin = m.end() + nxt.start() if nxt else len(body)
    return body[:m.end()] + markdown + "\n\n" + body[fin:]


def _paso_diff_minimo(run) -> list[str]:
    """Paso 1: diff minimo. Devuelve problemas (si la limpieza rompio algo, se deshace)."""
    cfg = run.cfg
    if not cfg.diff_minimo:
        return []
    antes = git_ops.git(cfg, "rev-parse", "HEAD").stdout.strip()
    corregidos = diff_minimo.limpiar_diff_minimo(cfg)
    if not corregidos:
        return []
    postproceso.formatear_go(cfg)
    ok, salida = verificacion.verificar(cfg, Deadline(cfg.test_timeout_min * 3 + 1))
    if not ok:
        # La limpieza nunca debe romper el PR: volvemos al commit anterior.
        git_ops.git(cfg, "reset", "--hard", antes, check=False)
        git_ops.git(cfg, "clean", "-fd", check=False)
        log(cfg, "terminar: la limpieza de diff minimo rompio la verificacion; la deshice")
        run.report.registrar_postproceso("diff minimo deshecho: la verificacion fallo despues de limpiar")
        return []
    git_ops.commit_cambios(cfg, run.branch, f"style: diff minimo, sin cambios de solo espacios en #{run.n}\n\nRefs #{run.n}.")
    # r13.4: el diff minimo tambien pasa por la puerta antes del push.
    from . import ajustes_r134
    ok_puerta, salida_puerta = ajustes_r134.puerta_antes_del_push(run)
    if not ok_puerta:
        git_ops.git(cfg, "reset", "--hard", antes, check=False)
        git_ops.git(cfg, "clean", "-fd", check=False)
        log(cfg, "terminar: la limpieza de diff minimo no paso la puerta antes del push; la deshice y no pusheo")
        run.report.registrar_postproceso("diff minimo deshecho: no paso la puerta antes del push")
        return []
    git_ops.push_rama(cfg, run.branch, dry_run=False)
    run.report.registrar_postproceso("diff minimo: restaure cambios de solo espacios en " + ", ".join(corregidos))
    log(cfg, f"terminar: diff minimo aplicado en {', '.join(corregidos)} y verificado (gofmt, vet, test, build)")
    return []


def _paso_capturas(run, pr_num: int, visual: list[str]) -> tuple[str, list[str]]:
    """Paso 2: capturas. Devuelve (markdown, problemas)."""
    cfg = run.cfg
    if not visual:
        return "", []
    if not cfg.capturas_auto:
        return "", ["cambio visual: faltan capturas (AGENT_CAPTURAS=false)"]
    if not os.path.exists("/usr/bin/xvfb-run"):
        return "", ["cambio visual: no hay xvfb-run en la imagen del agente para sacar capturas"]
    try:
        escenarios = capturas.listar_escenarios(cfg.repo_dir)
    except RuntimeError as e:
        return "", [f"cambio visual: {e}"]
    diff = git_ops.git(cfg, "diff", f"origin/{cfg.base_branch}...HEAD", check=False).stdout
    base_nombres: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="agente-capturas-") as tmp:
        # Primero la base: sirve de linea de comparacion y para saber que escenarios son nuevos.
        rutas_base, err = capturas.capturas_de_la_base(cfg, [], os.path.join(tmp, "base"))
        if err:
            # Sin linea de base no podemos saber si la captura muestra el cambio: mejor borrador.
            return "", [f"cambio visual: no pude generar la linea de base para revisar las capturas ({err})"]
        base_nombres = set(rutas_base)
        tocados = verificacion.archivos_modificados_en_rama(cfg)
        elegidos, motivo = capturas.elegir_escenarios(diff, escenarios, base_nombres, run.issue, tocados,
                                                      maximo=cfg.capturas_max)
        if not elegidos:
            return "", [f"cambio visual: {motivo}; hay que sumar un escenario en cmd/client/screens/hudshot.go"]
        log(cfg, f"terminar: capturo {len(elegidos)} escenario(s) ({motivo}): {', '.join(elegidos)}")
        out = os.path.join(tmp, "head")
        ok, err = capturas.capturar(cfg.repo_dir, elegidos, out)
        if not ok:
            return "", [f"cambio visual: fallo la captura con hudshot: {err}"]
        problemas: list[str] = []
        bases_img = {}
        for n, ruta in rutas_base.items():
            try:
                bases_img[n] = capturas.leer_png(ruta)
            except Exception:
                pass
        for n in elegidos:
            try:
                img = capturas.leer_png(os.path.join(out, n + ".png"))
            except Exception as e:
                problemas.append(f"cambio visual: no pude leer la captura '{n}': {e}")
                continue
            if not bases_img:
                continue
            mismo = bases_img.get(n) if n in base_nombres else None
            res = capturas.revisar_captura(n, img, mismo, bases_img, cfg.captura_min_pixeles)
            log(cfg, "terminar: control de captura: " + res["motivo"])
            if not res["ok"]:
                problemas.append("cambio visual: " + res["motivo"])
        if problemas:
            return "", problemas
        subidas = [(os.path.join(out, n + ".png"), escenarios.get(n, n)) for n in elegidos]
        ok, md = capturas.subir_capturas(cfg, pr_num, subidas)
        if not ok:
            return "", [f"cambio visual: no pude subir las capturas: {md}"]
        log(cfg, f"terminar: subi {len(subidas)} captura(s) a la rama pr-shots")
        return md, []


def _pendientes_previos(run) -> list[str]:
    """Motivos de borrador que siguen valiendo, sin el de capturas (que ahora resolvemos nosotros)."""
    motivos = []
    if run.failure:
        motivos.append(run.failure.get("reason", "la verificacion fallo"))
    for r in run.report.draft_reasons or []:
        if r.startswith(MOTIVO_VISUAL):
            continue
        motivos.append(r)
    return motivos


def etapa_terminar_pr(run) -> None:
    """Etapa final. Corre despues de publicar y de los pasos mecanicos, en corridas reales."""
    cfg = run.cfg
    if not cfg.terminar_pr or run.dry_run:
        return
    if run.result not in ("pr_listo", "pr_borrador") or not run.pr or not run.pr.get("number"):
        return
    if run.cp.get("interrupted"):
        log(cfg, "terminar: la corrida fue interrumpida; dejo el PR como esta")
        return
    pr_num = int(run.pr["number"])
    inicio, t0 = config.now_local(cfg), time.monotonic()
    log(cfg, f"terminar: empiezo a terminar el PR #{pr_num} (diff minimo, capturas, plantilla, CI)")
    pendientes = _pendientes_previos(run)
    pendientes += [f"paso mecanico fallido: {f}" for f in mecanicos.fallos_mecanicos(run)]
    try:
        git_ops.asegurar_en_rama(cfg, run.branch)
        if not run.failure:
            _paso_diff_minimo(run)
        visual = verificacion.es_cambio_visual(verificacion.archivos_modificados_en_rama(cfg))
        md_capturas = ""
        if not run.failure:
            md_capturas, probs = _paso_capturas(run, pr_num, visual)
            pendientes += probs
        elif visual:
            pendientes.append("cambio visual: faltan capturas porque la verificacion no paso")

        # Paso 3: cuerpo con la plantilla. Si una decision pidio un cuerpo (cuerpo-pr), lo respetamos
        # y solo le ponemos las capturas en su seccion.
        cuerpo_pedido = mecanicos.cuerpo_pedido(getattr(run, "pasos_mecanicos", []) or [])
        if cuerpo_pedido is not None:
            if md_capturas:
                actual = github.gh_json(["pr", "view", str(pr_num), "-R", cfg.repo, "--json", "body"]) or {}
                nuevo = reemplazar_seccion_capturas(actual.get("body") or cuerpo_pedido, md_capturas)
                _escribir_cuerpo(cfg, pr_num, nuevo)
        else:
            meta = dict(getattr(run, "pr_meta", {}) or {})
            meta["draft_reasons"] = list(pendientes)
            body = github.pr_body(
                cfg, run.issue, run.cp.get("aider_summary", ""), run.branch, run.failure,
                draft_reasons=pendientes if (pendientes or run.pr.get("draft")) else [],
                flaky_tests=meta.get("flaky_tests"), visual_files=meta.get("visual_files"),
                open_decisions=meta.get("open_decisions"), unused_exports=meta.get("unused_exports"),
                touched_files=verificacion.archivos_modificados_en_rama(cfg),
                env_failures=meta.get("env_failures"), applied_decisions=meta.get("applied_decisions"),
                replaced_prs=meta.get("replaced_prs"), cuerpo_pedido=False,
            )
            if md_capturas:
                body = reemplazar_seccion_capturas(body, md_capturas)
            _escribir_cuerpo(cfg, pr_num, body)

        # Paso 4: CI del head actual (pudo cambiar si el diff minimo hizo un commit).
        sha = git_ops.git(cfg, "rev-parse", "HEAD").stdout.strip()
        if pendientes:
            ci = "sin esperar"
            log(cfg, "terminar: hay pendientes, no espero el CI para decidir")
        else:
            log(cfg, f"terminar: espero el CI de {sha[:7]} (hasta {cfg.terminar_ci_min} min)")
            ci = esperar_ci(cfg, sha, cfg.terminar_ci_min)
        listo, motivo = decidir_listo(ci, pendientes)
        info = github.gh_json(["pr", "view", str(pr_num), "-R", cfg.repo, "--json", "isDraft,state"]) or {}
        if listo:
            if info.get("isDraft"):
                github.gh_ok(cfg, ["pr", "ready", str(pr_num), "-R", cfg.repo], f"sacar el PR #{pr_num} de borrador")
            run.pr["draft"] = False
            run.result = "pr_listo"
            ya = [w for w in run.state.get("watching") or [] if w.get("pr") == pr_num]
            if not ya:
                run.state.setdefault("watching", []).append({
                    "issue": run.n, "pr": pr_num, "branch": run.branch, "sha": sha, "ci_attempts": 0,
                    "url": run.pr.get("url", ""),
                })
            log(cfg, f"terminar: PR #{pr_num} listo para revision ({motivo})")
        else:
            if not info.get("isDraft"):
                github.gh_ok(cfg, ["pr", "ready", str(pr_num), "-R", cfg.repo, "--undo"],
                             f"dejar el PR #{pr_num} en borrador")
            run.pr["draft"] = True
            run.result = "pr_borrador"
            log(cfg, f"terminar: PR #{pr_num} queda en borrador: {motivo}")
            # Si quedo en borrador por capturas o CI, lo explicamos en el cuerpo.
            if cuerpo_pedido is None and not pendientes:
                meta = dict(getattr(run, "pr_meta", {}) or {})
                body = github.pr_body(cfg, run.issue, run.cp.get("aider_summary", ""), run.branch, None,
                                      draft_reasons=[motivo], touched_files=meta.get("touched_files"),
                                      visual_files=meta.get("visual_files"), flaky_tests=meta.get("flaky_tests"),
                                      env_failures=meta.get("env_failures"))
                if md_capturas:
                    body = reemplazar_seccion_capturas(body, md_capturas)
                _escribir_cuerpo(cfg, pr_num, body)
        run.report.draft_reasons = [] if listo else (pendientes or [motivo])
        run.report.registrar_etapa("terminar", inicio, time.monotonic() - t0,
                                   "listo" if listo else f"borrador: {motivo}")
    except Exception as e:
        log(cfg, f"terminar: error, dejo el PR #{pr_num} como esta: {redact(repr(e))[:200]}")


def _escribir_cuerpo(cfg: Config, pr_num: int, body: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(body)
        ruta = f.name
    try:
        github.gh_ok(cfg, ["pr", "edit", str(pr_num), "-R", cfg.repo, "--body-file", ruta],
                     f"actualizar el cuerpo del PR #{pr_num}")
    finally:
        os.unlink(ruta)
