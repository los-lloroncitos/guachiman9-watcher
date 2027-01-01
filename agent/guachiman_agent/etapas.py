"""Etapas del flujo de un issue: cada paso en su propia función, con checkpoints y reporte.

Todas las etapas reciben un único objeto `Run` y registran tiempos, llamadas a Aider,
verificación y acciones de post-proceso en `run.report` para generar el reporte final."""
from __future__ import annotations

import os
import time

from . import temporales
from . import aider, checkpoints, config, git_ops, github, limpieza, mecanicos, postproceso, prompts, reporte, trazas, verificacion
from .checkpoints import (
    Interrupted,
    STAGES,
    _SIGNALS,
    checkpoint_path,
    es_retomable,
    mark_stage,
    save_checkpoint,
    stage_done,
)
from .config import (
    AgentError,
    Config,
    Deadline,
    LABEL_DOING,
    LABEL_FAIL,
    LABEL_PR,
    log,
    now_local,
    redact,
    tail,
)


class Run:
    """Todo lo que sabemos de la corrida actual de UN issue, en un solo lugar.

    Así las funciones de cada etapa reciben un único objeto en vez de diez parámetros,
    y tanto el resumen final como el reporte Markdown pueden contar exactamente qué pasó."""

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
        self.would = ""                      # qué hubiera pasado (solo dry-run)
        self.report = reporte.RunReport(cfg, issue, dry_run=dry_run, resume=resume)
        # Span raiz de la corrida en Phoenix (no hace nada si las trazas estan apagadas).
        trazas.iniciar_corrida(cfg, issue, dry_run, resume)
        self.report.decisions_applied = list(self.decisions)
        self.report_path = ""

    def mark(self, stage: str, **info) -> None:
        mark_stage(self.cfg, self.cp, stage, self.dry_run, **info)

    def done(self, stage: str) -> bool:
        return stage_done(self.cp, stage)


def autor_de_las_decisiones(cfg: Config) -> str:
    """Quien escribio las decisiones que se estan aplicando.

    Por que: si la corrida vino de la cola, las decisiones son de quien las encolo (casi siempre
    Tito), no de Samuel. En el PR #295 el log decia "decision(es) de Samuel" aunque el autor era tito."""
    origen = getattr(cfg, "origen_corrida", None) or {}
    if origen.get("origen") == "cola":
        return str(origen.get("autor") or "tito")
    return "Samuel"


def cp_summary(run: Run) -> str:
    return run.cp.get("aider_summary", "")


def guardar_wip(run: Run, mensaje: str) -> bool:
    """Commitea lo pendiente (saneando antes) en la rama local. NO hace push.

    Por qué sin push (r13.4): antes el WIP se subía apenas Aider terminaba, antes de verificar.
    Así podía llegar a GitHub código que no pasaba go vet o los tests. Ahora el trabajo queda
    commiteado en el clon del issue (data/agent/work/issue-<n>), que sobrevive a un corte del
    contenedor, y solo se sube en etapa_publicar, después de pasar la puerta antes del push."""
    cfg = run.cfg
    git_ops.asegurar_en_rama(cfg, run.branch)
    nuevo = git_ops.commit_cambios(cfg, run.branch, mensaje)
    if nuevo:
        log(cfg, f"commit WIP local en {run.branch} (se sube recien despues de verificar): {mensaje.splitlines()[0]}")
    if not run.done("committed") and git_ops.commits_ahead(cfg) > 0:
        run.mark("committed")
    return nuevo


@trazas.etapa_trazada('reclamar')
def etapa_reclamar(run: Run, restart: bool = False, continue_branch: str = "") -> None:
    """Marca el issue con `agente:en-curso` si todavía no estaba reclamado."""
    inicio, t0 = now_local(run.cfg), time.monotonic()
    if run.done("claimed"):
        run.report.registrar_etapa("reclamar", inicio, time.monotonic() - t0, "ya estaba reclamado")
        return
    github.set_labels(
        run.cfg, run.n, [LABEL_DOING],
        [LABEL_FAIL] if (restart or continue_branch) else [],
        run.dry_run,
    )
    run.mark("claimed")
    run.report.registrar_etapa("reclamar", inicio, time.monotonic() - t0, "OK")


@trazas.etapa_trazada('preparar_rama')
def etapa_preparar_rama(run: Run, continue_branch: str = "") -> None:
    """Clona/actualiza el repo y deja lista la rama `agente/<n>-<slug>` (nueva o retomada)."""
    cfg, cp = run.cfg, run.cp
    inicio, t0 = now_local(cfg), time.monotonic()
    if continue_branch:
        run.branch = git_ops.preparar_rama(cfg, run.issue, resume=True, saved_branch=continue_branch)
        run.mark("cloned")
        run.mark("branch_ready", branch=run.branch)
        res = f"continuada ({run.branch})"
    elif not run.done("branch_ready"):
        run.branch = git_ops.preparar_rama(cfg, run.issue, resume=run.resume, saved_branch=cp.get("branch", ""))
        run.mark("cloned")
        run.mark("branch_ready", branch=run.branch)
        res = f"lista ({run.branch})"
    else:
        run.branch = git_ops.preparar_rama(cfg, run.issue, resume=True, saved_branch=cp.get("branch", ""))
        res = f"retomada ({run.branch})"
    run.cp["branch"] = run.branch
    run.report.branch = run.branch
    run.report.registrar_etapa("preparar_rama", inicio, time.monotonic() - t0, res)


@trazas.etapa_trazada('implementar')
def etapa_implementar(run: Run) -> bool:
    """Le pide a Aider que resuelva el issue. Devuelve False si no produjo ningún cambio."""
    cfg, cp = run.cfg, run.cp
    inicio, t0 = now_local(cfg), time.monotonic()
    if run.done("aider_done"):
        git_ops.asegurar_en_rama(cfg, run.branch)
        log(cfg, "retomo: Aider ya habia trabajado en este issue, no lo vuelvo a llamar para implementar")
        if git_ops.changed_files(cfg):
            postproceso.postprocesar_cambios_aider(cfg, report=run.report)
            guardar_wip(run, f"wip: avance retomado del agente local en #{run.n}\n\nRefs #{run.n}.")
        ok = git_ops.hay_trabajo(cfg)
        run.report.registrar_etapa("implementar", inicio, time.monotonic() - t0, "retomado (ya hecho)" if ok else "sin cambios")
        return ok
    try:
        # r13.2: si Aider no edita nada, se reintenta una vez pidiendo bloques SEARCH/REPLACE.
        out = aider.implementar_con_reintento_si_no_edita(
            cfg, run.issue, prompts.build_prompt(cfg, run.issue, decisions=run.decisions),
            run.deadline, "implementacion", report=run.report,
        )
        cp["aider_summary"] = aider.summarize_aider(out, run.issue)
    except AgentError as e:
        # Aider falló o tardó demasiado, pero pudo haber dejado cambios: esos se aprovechan.
        git_ops.asegurar_en_rama(cfg, run.branch)
        postproceso.postprocesar_cambios_aider(cfg, report=run.report)
        if not git_ops.hay_trabajo(cfg):
            run.report.registrar_etapa("implementar", inicio, time.monotonic() - t0, f"FALLO ({e.reason})")
            raise
        log(cfg, f"{e.reason}, pero dejo cambios; los guardo y sigo")
        run.failure = {"reason": e.reason, "log_text": e.log_text}
    if not git_ops.hay_trabajo(cfg):
        run.report.registrar_etapa("implementar", inicio, time.monotonic() - t0, "sin cambios")
        return False
    run.mark("aider_done")
    guardar_wip(run, f"wip: avance del agente local en #{run.n}\n\nRefs #{run.n}.")
    run.report.registrar_etapa("implementar", inicio, time.monotonic() - t0, "OK (cambios guardados)")
    return True


def archivos_contexto_decisiones(cfg: Config, issue: dict, max_files: int = 15) -> list[str]:
    """Archivos para pasarle a Aider con --file al aplicar decisiones de Samuel sobre un PR existente."""
    candidates = list(verificacion.archivos_modificados_en_rama(cfg))
    for hint in prompts.sugerir_puntos_de_cableado(issue, cfg.repo_dir):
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


@trazas.etapa_trazada('aplicar_decisiones')
def etapa_aplicar_decisiones(run: Run) -> bool:
    """Aplica decisiones vinculantes de Samuel sobre una rama/PR que ya existe (sin empezar de cero)."""
    cfg, cp = run.cfg, run.cp
    inicio, t0 = now_local(cfg), time.monotonic()
    git_ops.asegurar_en_rama(cfg, run.branch)
    ctx_files = archivos_contexto_decisiones(cfg, run.issue)
    msg = prompts.build_decision_prompt(cfg, run.issue, run.decisions, ctx_files)
    autor = autor_de_las_decisiones(cfg)
    log(cfg, f"continuo sobre la rama '{run.branch}' aplicando {len(run.decisions)} decision(es) de {autor}")
    # Pasos mecanicos (borrar, ejecutable) pueden haber dejado cambios antes de llamar a Aider:
    # esos no cuentan como ediciones de Aider, pero tampoco se pierden.
    antes = set(git_ops.changed_files(cfg))
    out = aider.implementar_con_reintento_si_no_edita(cfg, run.issue, msg, run.deadline, "decisiones",
                                                     files=ctx_files, report=run.report)
    cp["aider_summary"] = aider.summarize_aider(out, run.issue)
    (cp.get("stages") or {}).pop("tests_run", None)
    cp["fix_iterations"] = 0
    save_checkpoint(cfg, cp, run.dry_run)
    # r13.2: miramos si ESTA ronda dejo cambios sin commitear. Antes se usaba hay_trabajo(), que
    # tambien es verdadero por los commits que el PR ya tenia: por eso una ronda con 0 archivos
    # modificados seguia a verificar, pushear y terminar como si hubiera aplicado las decisiones.
    editados = set(git_ops.changed_files(cfg))
    guardar_wip(run, f"feat: aplicar decisiones de {autor} en #{run.n}\n\nRefs #{run.n}.")
    if not editados and not antes:
        run.decisiones_sin_cambios = True
        run.report.registrar_etapa("aplicar_decisiones", inicio, time.monotonic() - t0,
                                   "sin cambios (Aider no edito nada, ni al reintentar)")
        return False
    ok = bool(editados) or git_ops.hay_trabajo(cfg)
    run.report.registrar_etapa("aplicar_decisiones", inicio, time.monotonic() - t0, "OK" if ok else "sin cambios")
    return ok


@trazas.etapa_trazada('verificar')
def etapa_verificar(run: Run) -> None:
    """Verifica y, si falla, le pide a Aider que corrija hasta MAX_FIX_ITERATIONS veces.

    Nunca lanza error por tests en rojo: anota el fallo (incluyendo qué paso falló) y deja
    que el final abra un PR borrador."""
    cfg, cp = run.cfg, run.cp
    inicio, t0 = now_local(cfg), time.monotonic()
    if run.done("tests_run"):
        log(cfg, f"retomo: la verificacion ya se habia hecho (resultado: {'OK' if cp.get('tests_ok') else 'FALLO'})")
        if not cp.get("tests_ok") and not run.failure:
            run.failure = {
                "reason": cp.get("tests_reason") or "la verificacion local fallo",
                "failed_step": cp.get("tests_failed_step") or verificacion.paso_fallido_de_salida(cp.get("tests_tail", "")),
                "log_text": cp.get("tests_tail", ""),
            }
        run.report.registrar_etapa("verificar", inicio, time.monotonic() - t0,
                                   "retomado (OK)" if cp.get("tests_ok") else "retomado (FALLO)")
        return
    from . import ajustes_r134
    git_ops.asegurar_en_rama(cfg, run.branch)
    ok, out = verificacion.verificar(cfg, run.deadline)
    if ok:
        # r13.4: si go esta bien, igual controlamos que el diff respete "Archivos probables".
        ok_alcance, detalle_alcance = ajustes_r134.controlar_alcance_de_archivos(run)
        if not ok_alcance:
            ok, out = False, "$ alcance de archivos (Archivos probables)\n" + detalle_alcance
    fixes = int(cp.get("fix_iterations", 0))
    while not ok and fixes < cfg.max_fix_iterations:
        if temporales.es_error_de_disco(out):
            log(cfg, "la verificacion fallo por un problema del disco o de una carpeta de solo lectura; "
                     "no le pido cambios de codigo a Aider")
            break
        if run.deadline.remaining() <= 15:
            log(cfg, "queda muy poco tiempo de issue; paso directo a abrir PR borrador")
            break
        fixes += 1
        cp["fix_iterations"] = fixes
        save_checkpoint(cfg, cp, run.dry_run)
        paso = verificacion.paso_fallido_de_salida(out)
        fix_files = verificacion.archivos_para_fix(cfg, out)
        log(cfg, f"le paso a Aider la salida de '{paso}' para que lo corrija (intento {fixes}/{cfg.max_fix_iterations})")
        msg = prompts.build_fix_prompt(cfg, run.issue, paso, out, fix_files)
        try:
            aider.implementar_con_reintento_si_no_edita(cfg, run.issue, msg, run.deadline, f"fix-{fixes}",
                                                       files=fix_files, report=run.report)
        except AgentError as e:
            log(cfg, f"el intento de arreglo {fixes} fallo: {e.reason}")
            postproceso.postprocesar_cambios_aider(cfg, report=run.report)
        hubo_cambios = guardar_wip(run, f"wip: arreglo {fixes} del agente local en #{run.n}\n\nRefs #{run.n}.")
        if not hubo_cambios:
            log(cfg, f"el intento de arreglo {fixes} no modifico ningun archivo; corto los reintentos")
            break
        ok, out = verificacion.verificar(cfg, run.deadline)
        if ok:
            ok_alcance, detalle_alcance = ajustes_r134.controlar_alcance_de_archivos(run)
            if not ok_alcance:
                ok, out = False, "$ alcance de archivos (Archivos probables)\n" + detalle_alcance

    flaky = verificacion.extraer_flaky_de_salida(out)
    env_fails = verificacion.extraer_env_failures_de_salida(out)
    checks = verificacion.resumir_checks_verificacion(out, ok)
    run.flaky_tests = flaky
    run.env_failures = env_fails
    run.report.registrar_verificacion(checks, flaky, env_fails)
    cp["flaky_tests"] = flaky
    cp["env_failures"] = env_fails
    cp["tests_ok"] = ok
    cp["tests_tail"] = tail(out, 3000)
    if not ok:
        paso = verificacion.paso_fallido_de_salida(out)
        cp["tests_failed_step"] = paso
        cp["tests_reason"] = f"fallo '{paso}' en la verificacion local despues de {fixes} intento(s) de arreglo"
        if temporales.es_error_de_disco(out):
            cp["tests_reason"] += "; problema de disco o carpeta de solo lectura en el contenedor"
        run.failure = {"reason": cp["tests_reason"], "failed_step": paso, "log_text": out}
    run.mark("tests_run", tests_ok=ok)
    run.report.registrar_etapa(
        "verificar", inicio, time.monotonic() - t0,
        f"OK ({fixes} arreglo(s))" if ok else f"FALLO ({cp.get('tests_failed_step', 'verificacion')})",
    )



def _problemas_del_paso(cfg: Config, antes: dict, base: dict) -> list[str]:
    """Controles posteriores a un paso de limpieza o cableado. Devuelve los problemas encontrados.

    1. No se borro codigo que ya existia en la base y seguia en el PR.
    2. Ninguna funcion preexistente perdio una llamada que hacia (camino que funcionaba reemplazado)."""
    despues = limpieza.leer_arbol_actual(cfg)
    problemas = []
    borradas = limpieza.declaraciones_base_borradas(antes, despues, base)
    if borradas:
        problemas.append("se borro codigo que existia en la base: " + ", ".join(borradas[:6]))
    perdidas = limpieza.llamadas_previas_perdidas(antes, despues, base)
    if perdidas:
        problemas.append("se perdieron llamadas previas: " + "; ".join(perdidas[:6]))
    return problemas


def _hay_cambios_sin_commitear(cfg: Config) -> bool:
    return bool(git_ops.changed_files(cfg))


def _deshacer(run: Run, punto: str, motivo: str) -> None:
    """Vuelve al estado guardado. Si el paso ya se habia commiteado, deja un commit nuevo que lo revierte."""
    limpieza.volver_al_punto(run.cfg, punto)
    if git_ops.commits_ahead(run.cfg) > 0:
        guardar_wip(run, f"revert: {motivo} del agente local en #{run.n}\n\nRefs #{run.n}.")


def limpiar_simbolos_sin_uso(run: Run) -> list[dict]:
    """Si hay simbolos Go exportados nuevos sin uso real, los BORRA (por defecto) antes de publicar.

    Por que borrar y no cablear: en el PR #287 (issue #195) el viejo "arreglo de cableado" le pidio
    a Aider conectar TracksForScene, que nadie usaba. Aider la metio en initMusic reemplazando el
    filtro que funcionaba, y la radio quedo muda con audio.music=true. Un simbolo nuevo sin uso es
    codigo muerto: lo correcto es sacarlo, junto con helpers, campos y tests nuevos que solo existian
    para el.

    Pasos:
    1. Detectar simbolos nuevos sin uso (grafo de usos de verificacion.chequear_alcance_go).
    2. Separar: borrar (por defecto) o cablear (solo si el issue o una decision pide usar ESE simbolo).
    3. Borrar de forma deterministica, sin LLM. Si no alcanza o rompe algo, respaldo con Aider y
       un prompt estricto de borrado.
    4. Cablear solo los simbolos pedidos, con un prompt que prohibe reemplazar caminos existentes.
    5. Despues de cada paso: verificar (gofmt, vet, test, build) y controlar que no se haya borrado
       codigo de la base ni perdido llamadas previas. Si algo falla, se deshace el paso.
    Si al final siguen quedando simbolos sin uso, el chequeo de publicacion deja el PR en borrador."""
    cfg = run.cfg
    git_ops.asegurar_en_rama(cfg, run.branch)
    sueltos = verificacion.chequear_alcance_go(cfg)
    if not sueltos:
        return []
    if run.failure is not None:
        log(cfg, "alcance: la verificacion fallo, no limpio simbolos sin uso hasta que el codigo pase")
        return sueltos
    if run.deadline.remaining() <= 60:
        log(cfg, "alcance: queda poco tiempo del issue; no limpio simbolos sin uso y sigo a publicar")
        return sueltos

    # Guardamos todo lo pendiente antes de empezar, para poder volver a este punto si algo sale mal.
    git_ops.commit_cambios(cfg, run.branch, f"wip: cambios pendientes del agente local en #{run.n}\n\nRefs #{run.n}.")
    a_borrar, a_cablear = limpieza.separar_por_intencion(sueltos, run.issue, run.decisions)
    if a_borrar:
        log(cfg, "alcance: simbolos nuevos sin uso que se BORRAN (nadie pidio usarlos): "
                 + ", ".join(x["name"] for x in a_borrar))
        _borrar_paso(run, a_borrar, protegidos={x["name"] for x in a_cablear})
    if a_cablear:
        pendientes = {x["name"] for x in verificacion.chequear_alcance_go(cfg)}
        pedidos = [x for x in a_cablear if x["name"] in pendientes]
        if pedidos and run.failure is None:
            log(cfg, "alcance: el issue o una decision pide usar estos simbolos, pido cablearlos sin tocar caminos existentes: "
                     + ", ".join(x["name"] for x in pedidos))
            _cablear_paso(run, pedidos)
    return verificacion.chequear_alcance_go(cfg)


def _verificar_y_controlar(run: Run, antes: dict, base: dict, paso: str) -> list[str]:
    """Corre la verificacion existente y los controles posteriores. Devuelve problemas (vacio = OK)."""
    problemas = _problemas_del_paso(run.cfg, antes, base)
    ok, out = verificacion.verificar(run.cfg, run.deadline)
    if not ok:
        problemas.append(f"fallo '{verificacion.paso_fallido_de_salida(out)}' despues de {paso}")
        run.cp["limpieza_salida"] = out
    return problemas


def _borrar_paso(run: Run, a_borrar: list[dict], protegidos: set[str]) -> None:
    """Borra simbolos nuevos sin uso: primero automatico, y si no alcanza, con Aider."""
    cfg = run.cfg
    nombres = ", ".join(x["name"] for x in a_borrar)
    base = limpieza.archivos_base(cfg)
    antes = limpieza.leer_arbol_actual(cfg)
    punto = limpieza.guardar_punto(cfg)

    # Paso A: borrado deterministico.
    limpieza.borrar_simbolos_nuevos_sin_uso(cfg, a_borrar, protegidos=protegidos)
    if _hay_cambios_sin_commitear(cfg):
        # El chequeo de alcance mira el diff commiteado (origin/base...HEAD): commiteamos antes de revisar.
        guardar_wip(run, f"refactor: eliminar simbolos sin uso del agente local en #{run.n}\n\nRefs #{run.n}.")
        problemas = _verificar_y_controlar(run, antes, base, "borrar simbolos sin uso")
        quedan = [x for x in verificacion.chequear_alcance_go(cfg) if x["name"] in {y["name"] for y in a_borrar}]
        if not problemas and not quedan:
            run.report.registrar_postproceso(f"limpieza: borre automaticamente simbolos nuevos sin uso ({nombres})")
            log(cfg, f"limpieza: listo, {nombres} quedaron eliminados y la verificacion pasa")
            return
        motivo = "; ".join(problemas) if problemas else "siguen sin uso: " + ", ".join(x["name"] for x in quedan)
        log(cfg, f"limpieza: el borrado automatico no quedo bien ({motivo}); deshago y pruebo con Aider")
        _deshacer(run, punto, "deshacer borrado automatico de simbolos sin uso")
    else:
        log(cfg, "limpieza: el borrado automatico no cambio nada; pruebo con Aider")

    # Paso B: respaldo con Aider y prompt estricto de borrado.
    if run.deadline.remaining() <= 60:
        run.report.registrar_postproceso(f"limpieza: sin tiempo para pedirle a Aider borrar {nombres}")
        return
    fix_files = verificacion.archivos_para_fix(cfg, "")
    for x in a_borrar:
        if x["file"] not in fix_files:
            fix_files.append(x["file"])
    msg = prompts.build_delete_unused_prompt(cfg, run.issue, a_borrar, fix_files, decisions=run.decisions)
    try:
        aider.implementar(cfg, run.issue, msg, run.deadline, "limpieza", files=fix_files, report=run.report)
    except AgentError as e:
        log(cfg, f"el pedido de limpieza a Aider fallo: {e.reason}")
    if not _hay_cambios_sin_commitear(cfg):
        log(cfg, "limpieza: Aider no cambio nada")
        run.report.registrar_postproceso(f"limpieza: no se pudo borrar {nombres}")
        return
    guardar_wip(run, f"refactor: eliminar simbolos sin uso del agente local en #{run.n}\n\nRefs #{run.n}.")
    problemas = _verificar_y_controlar(run, antes, base, "borrar simbolos sin uso")
    # Si Aider "cableo" en vez de borrar, el simbolo sigue existiendo: eso tambien es un problema.
    siguen = [x["name"] for x in verificacion.chequear_alcance_go(cfg) if x["name"] in {y["name"] for y in a_borrar}]
    presentes = _siguen_declarados(cfg, a_borrar)
    if presentes:
        problemas.append("Aider no borro: " + ", ".join(presentes) + (" (siguen sin uso)" if siguen else " (los conecto en vez de borrarlos)"))
    if problemas:
        log(cfg, "limpieza: deshago lo que hizo Aider porque " + "; ".join(problemas))
        _deshacer(run, punto, "deshacer limpieza de simbolos sin uso")
        run.report.registrar_postproceso(f"limpieza: deshice el intento de Aider ({'; '.join(problemas)})")
        return
    run.report.registrar_postproceso(f"limpieza: Aider borro simbolos nuevos sin uso ({nombres})")


def _siguen_declarados(cfg: Config, objetivos: list[dict]) -> list[str]:
    """Nombres objetivo que todavia estan declarados en codigo de produccion."""
    nombres = {x["name"] for x in objetivos}
    actuales = limpieza.leer_arbol_actual(cfg)
    quedan = set()
    for rel, texto in actuales.items():
        if rel.endswith("_test.go"):
            continue
        for d in limpieza.declaraciones_go(texto):
            if d["kind"] != "field" and d["name"] in nombres:
                quedan.add(d["name"])
    return sorted(quedan)


def _cablear_paso(run: Run, pedidos: list[dict]) -> None:
    """Pide a Aider cablear SOLO simbolos que el issue o una decision piden usar, y controla el resultado."""
    cfg = run.cfg
    nombres = ", ".join(x["name"] for x in pedidos)
    base = limpieza.archivos_base(cfg)
    antes = limpieza.leer_arbol_actual(cfg)
    punto = limpieza.guardar_punto(cfg)
    fix_files = verificacion.archivos_para_fix(cfg, "")
    for x in pedidos:
        if x["file"] not in fix_files:
            fix_files.append(x["file"])
    msg = prompts.build_wiring_prompt(cfg, run.issue, pedidos, fix_files, decisions=run.decisions)
    try:
        aider.implementar(cfg, run.issue, msg, run.deadline, "cableado", files=fix_files, report=run.report)
    except AgentError as e:
        log(cfg, f"el pedido de cableado fallo: {e.reason}")
    if not _hay_cambios_sin_commitear(cfg):
        log(cfg, "cableado: Aider no modifico ningun archivo")
        run.report.registrar_postproceso(f"cableado: Aider no cambio nada para {nombres}")
        return
    guardar_wip(run, f"refactor: cablear simbolos pedidos por el issue en #{run.n}\n\nRefs #{run.n}.")
    problemas = _verificar_y_controlar(run, antes, base, "cablear simbolos pedidos")
    if problemas:
        log(cfg, "cableado: deshago el cableado porque " + "; ".join(problemas))
        _deshacer(run, punto, "deshacer cableado de simbolos pedidos")
        run.report.registrar_postproceso(f"cableado: deshice el intento de cablear {nombres} ({'; '.join(problemas)})")
        return
    siguen = [x["name"] for x in verificacion.chequear_alcance_go(cfg) if x["name"] in {y["name"] for y in pedidos}]
    run.report.registrar_postproceso(
        f"cableado: pedi a Aider usar {nombres}" + ("; siguen sin uso: " + ", ".join(siguen) if siguen else "; quedaron en uso"))


# Nombre anterior, por si algo externo lo llamaba.
cablear_simbolos_sueltos = limpiar_simbolos_sin_uso


@trazas.etapa_trazada('publicar')
def puerta_de_publicacion(run: Run) -> bool:
    """Corre la puerta antes del push; si falla, usa los intentos de arreglo que queden en la ronda.

    Devuelve True si se puede pushear. Si sigue fallando, deja run.failure y aplica la salida
    "sin push" (salvo en dry-run, que nunca pushea). Los errores de disco no se le pasan a Aider."""
    from . import ajustes_r134
    cfg, cp = run.cfg, run.cp
    ok, out = ajustes_r134.puerta_antes_del_push(run)
    fixes = int(cp.get("fix_iterations", 0))
    while not ok and fixes < cfg.max_fix_iterations:
        if temporales.es_error_de_disco(out):
            log(cfg, "puerta antes del push: fallo por un problema del disco o de solo lectura; no le pido cambios a Aider")
            break
        if run.deadline.remaining() <= 15:
            break
        fixes += 1
        cp["fix_iterations"] = fixes
        save_checkpoint(cfg, cp, run.dry_run)
        paso = verificacion.paso_fallido_de_salida(out)
        fix_files = verificacion.archivos_para_fix(cfg, out)
        log(cfg, f"puerta antes del push: le paso a Aider la salida de '{paso}' (intento {fixes}/{cfg.max_fix_iterations})")
        try:
            aider.implementar_con_reintento_si_no_edita(cfg, run.issue, prompts.build_fix_prompt(cfg, run.issue, paso, out, fix_files),
                                                       run.deadline, f"fix-puerta-{fixes}", files=fix_files, report=run.report)
        except AgentError as e:
            log(cfg, f"el intento de arreglo {fixes} fallo: {e.reason}")
        postproceso.postprocesar_cambios_aider(cfg, report=run.report)
        guardar_wip(run, f"wip: arreglo {fixes} del agente local en #{run.n}\n\nRefs #{run.n}.")
        ok, out = ajustes_r134.puerta_antes_del_push(run)
    if ok:
        return True
    paso = verificacion.paso_fallido_de_salida(out)
    run.failure = {"reason": f"fallo '{paso}' en la puerta antes del push despues de {fixes} intento(s) de arreglo",
                   "failed_step": paso, "log_text": out}
    cp["tests_ok"] = False
    cp["tests_reason"] = run.failure["reason"]
    if run.dry_run:
        log(cfg, f"[dry-run] {run.failure['reason']}; en una corrida real no habria push")
        return True
    ajustes_r134.no_publicar_por_verificacion(run)
    return False


def etapa_publicar(run: Run) -> None:
    """Sanea, chequea alcance/formato/capturas/decisiones, hace push final y abre/actualiza el PR."""
    cfg = run.cfg
    n = run.n
    inicio, t0 = now_local(cfg), time.monotonic()
    git_ops.asegurar_en_rama(cfg, run.branch)
    format_warnings = postproceso.postprocesar_cambios_aider(cfg, report=run.report)
    git_ops.commit_cambios(cfg, run.branch, f"wip: cambios pendientes del agente local en #{n}\n\nRefs #{n}.")
    if git_ops.commits_ahead(cfg) == 0:
        sin_cambios(run, "no quedo ningun cambio commiteado")
        run.report.registrar_etapa("publicar", inicio, time.monotonic() - t0, "sin cambios")
        return

    limpiar_simbolos_sin_uso(run)
    # Ultimo paso antes del commit y el PR: gofmt -w y comprobar que gofmt -l quede limpio.
    gofmt_problems = postproceso.verificar_gofmt_final(cfg, report=run.report)
    git_ops.commit_cambios(cfg, run.branch, f"wip: formato final del agente local en #{n}\n\nRefs #{n}.")
    # El post-proceso final (incluye la limpieza de Markdown) corre dentro del commit: releemos sus avisos.
    format_warnings = postproceso.postprocesar_cambios_aider(cfg, report=run.report)
    git_ops.commit_cambios(cfg, run.branch, f"wip: limpieza final del agente local en #{n}\n\nRefs #{n}.")

    touched = verificacion.archivos_modificados_en_rama(cfg)
    unused_exports = verificacion.chequear_alcance_go(cfg)
    visual_files = verificacion.es_cambio_visual(touched)
    open_decisions = [] if run.decisions else prompts.detectar_decisiones_abiertas(run.issue)

    draft_reasons = list(run.draft_reasons)
    if unused_exports:
        detalle = ", ".join(f"`{x['name']}` ({x['file']})" for x in unused_exports[:6])
        draft_reasons.append(f"alcance incompleto: funciones/metodos exportados nuevos sin llamadas fuera de tests: {detalle}")
    for w in format_warnings:
        draft_reasons.append(f"formato: {w}")
    for w in gofmt_problems:
        draft_reasons.append(f"formato: {w}")
    if visual_files:
        draft_reasons.append(
            "cambio visual: faltan capturas con `scripts/pr-shots.sh` antes de marcarlo listo para revision"
        )
    if open_decisions:
        draft_reasons.append("decisiones abiertas reservadas a Samuel: confirmar antes de mergear")

    run.report.touched_files = touched
    run.report.unused_exports = unused_exports
    run.report.visual_files = visual_files
    run.report.open_decisions = open_decisions
    run.report.draft_reasons = draft_reasons

    # PRs viejos del agente para este mismo issue (otra rama agente/<n>-*): se cierran sin comentario.
    try:
        anteriores = github.buscar_prs_anteriores_del_issue(cfg, n, run.branch)
    except Exception as e:
        log(cfg, f"aviso: no pude buscar PRs anteriores del issue #{n}: {redact(str(e))[:160]}")
        anteriores = []
    reemplazados = [p["number"] for p in anteriores]

    pr_meta = {
        "replaced_prs": reemplazados,
        "draft_reasons": draft_reasons,
        "flaky_tests": run.flaky_tests,
        "env_failures": run.env_failures,
        "applied_decisions": run.decisions,
        # Si una decision pide reescribir el cuerpo, no listamos las decisiones ni pasos genericos.
        "cuerpo_pedido": mecanicos.cuerpo_pedido(getattr(run, "pasos_mecanicos", []) or []) is not None,
        "visual_files": visual_files,
        "open_decisions": open_decisions,
        "unused_exports": unused_exports,
        "touched_files": touched,
    }
    run.pr_meta = pr_meta  # r13: la etapa final reescribe el cuerpo con estos datos y las capturas
    draft = (run.failure is not None) or bool(draft_reasons)
    hard_fail = (run.failure is not None) or bool(unused_exports) or bool(format_warnings) or bool(gofmt_problems)
    motivo_borrador = (
        run.failure["reason"] if run.failure
        else ("; ".join(draft_reasons) if draft_reasons else "trabajo incompleto")
    )

    if reemplazados:
        run.report.replaced_prs = reemplazados
        log(cfg, f"el issue #{n} tiene PR(s) anterior(es) del agente: " + ", ".join(f"#{p}" for p in reemplazados))

    # r13.4: puerta antes del push. Si falla, no se sube nada.
    if not puerta_de_publicacion(run):
        run.report.registrar_etapa("publicar", inicio, time.monotonic() - t0, "sin push (fallo la puerta antes del push)")
        return

    if run.dry_run:
        github.abrir_o_actualizar_pr(cfg, run.issue, run.branch, cp_summary(run), dry_run=True, draft=draft,
                                     failure=run.failure, pr_meta=pr_meta)
        if anteriores:
            github.cerrar_prs_reemplazados(cfg, anteriores, None, n, dry_run=True)
        run.result = "dry_run"
        run.would = (f"hubiera hecho push de {run.branch} y "
                     + ("abierto (o actualizado) un PR en BORRADOR porque: " + motivo_borrador
                        if draft else "abierto (o actualizado) un PR listo para revision")
                     + f", y puesto el label '{LABEL_PR}'" + (f" y '{LABEL_FAIL}'" if hard_fail else ""))
        run.report.registrar_etapa("publicar", inicio, time.monotonic() - t0, "dry-run")
        return

    git_ops.push_rama(cfg, run.branch, dry_run=False)
    run.mark("pushed")
    pr = github.abrir_o_actualizar_pr(cfg, run.issue, run.branch, cp_summary(run), dry_run=False, draft=draft,
                                      failure=run.failure, pr_meta=pr_meta)
    run.pr = pr
    run.report.pr = pr
    if anteriores and pr:
        cerrados = github.cerrar_prs_reemplazados(cfg, anteriores, pr, n, dry_run=False)
        run.report.replaced_prs = cerrados
    run.mark("pr_opened", pr=pr)
    if draft:
        add_labels = [LABEL_FAIL, LABEL_PR] if hard_fail else [LABEL_PR]
        rem_labels = [LABEL_DOING] if hard_fail else [LABEL_DOING, LABEL_FAIL]
        github.set_labels(cfg, n, add_labels, rem_labels, dry_run=False)
        github.comment_issue(cfg, n, "\n".join([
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
        run.report.registrar_etapa("publicar", inicio, time.monotonic() - t0, "PR borrador")
    else:
        github.set_labels(cfg, n, [LABEL_PR], [LABEL_DOING, LABEL_FAIL], dry_run=False)
        if pr and pr.get("number"):
            ya = [w for w in run.state.get("watching") or [] if w.get("pr") == pr["number"]]
            if not ya:
                run.state.setdefault("watching", []).append({
                    "issue": n, "pr": pr["number"], "branch": run.branch,
                    "sha": git_ops.git(cfg, "rev-parse", "HEAD").stdout.strip(), "ci_attempts": 0, "url": pr.get("url", ""),
                })
        run.cp["status"] = "done"
        run.mark("done")
        run.result = "pr_listo"
        run.report.registrar_etapa("publicar", inicio, time.monotonic() - t0, "PR listo")


def sin_cambios(run: Run, motivo: str) -> None:
    """Único caso sin PR: Aider no cambió nada. Queda asentado en labels y reporte."""
    cfg = run.cfg
    log(cfg, f"el issue #{run.n} queda sin PR: {motivo}")
    github.comment_issue(cfg, run.n, "\n".join([
        "🤖 **El agente local no pudo resolver este issue.**",
        "",
        f"Motivo: {motivo}. No abro PR porque no hay cambios para revisar.",
        "",
        f"Le puse `{LABEL_FAIL}`. Para reintentar, sacar `{LABEL_FAIL}`.",
    ]), run.dry_run)
    github.set_labels(cfg, run.n, [LABEL_FAIL], [LABEL_DOING], run.dry_run)
    run.cp["status"] = "sin_cambios"
    run.cp["failure_reason"] = motivo
    run.mark("done")
    run.result = "sin_cambios"
    if run.dry_run:
        run.would = f"no hubiera abierto PR ({motivo}) y hubiera puesto '{LABEL_FAIL}'"


@trazas.etapa_trazada('rescate')
def decisiones_sin_cambios(run: Run, motivo: str) -> None:
    """Salida de una ronda de decisiones en la que Aider no edito ningun archivo (ni al reintentar).

    A diferencia de sin_cambios(), NO pone agente:fallo ni comenta en el issue: el PR sigue como
    estaba y las decisiones quedan pendientes en la cola para que otra corrida las reintente.
    Deja el checkpoint terminado para que la proxima corrida no lo "retome" como trabajo a medias,
    y le saca agente:en-curso para que el issue se pueda volver a tomar."""
    cfg = run.cfg
    autor = autor_de_las_decisiones(cfg)
    log(cfg, f"issue #{run.n}: las decisiones de {autor} NO se aplicaron: {motivo}. "
             f"No hago push, no termino el PR y la ronda no cuenta; las decisiones quedan pendientes")
    github.set_labels(cfg, run.n, [], [LABEL_DOING], run.dry_run)
    run.cp["status"] = "decisiones_sin_cambios"
    run.cp["failure_reason"] = motivo
    save_checkpoint(cfg, run.cp, run.dry_run)
    run.result = "decisiones_sin_cambios"
    run.report.registrar_postproceso(
        f"decisiones de {autor} sin aplicar: {motivo}. No se hizo push, no se corrio la etapa de terminar "
        f"el PR y la ronda no cuenta; las decisiones siguen pendientes.")
    if run.dry_run:
        run.would = f"no hubiera hecho push ni terminado el PR ({motivo})"


def rescatar(run: Run, motivo: str, log_text: str = "") -> None:
    """Ante un corte (señal, timeout o error), guarda el checkpoint e intenta dejar un PR borrador.

    Durante el rescate ignoramos nuevas señales para no quedar a mitad de camino."""
    cfg = run.cfg
    inicio, t0 = now_local(cfg), time.monotonic()
    _SIGNALS["rescue"] = True
    try:
        run.cp["interrupted"] = motivo
        save_checkpoint(cfg, run.cp, run.dry_run)
        log(cfg, f"interrumpido: {motivo}. Checkpoint guardado; intento guardar el trabajo como PR borrador")
        if not run.branch:
            run.result = "sin_pr"
            run.cp["failure_reason"] = motivo
            run.failure = run.failure or {"reason": motivo, "log_text": log_text}
            run.report.registrar_etapa("rescate", inicio, time.monotonic() - t0, f"sin rama ({motivo})")
            return
        run.deadline = Deadline(5)
        try:
            git_ops.asegurar_en_rama(cfg, run.branch)
            if not git_ops.hay_trabajo(cfg):
                log(cfg, "no hay cambios que guardar; la proxima corrida retoma desde el checkpoint")
                run.result = "sin_pr"
                run.failure = run.failure or {"reason": motivo, "log_text": log_text}
                run.report.registrar_etapa("rescate", inicio, time.monotonic() - t0, "sin cambios")
                return
            if not run.failure:
                run.failure = {"reason": motivo, "log_text": log_text}
            else:
                run.failure = {"reason": f"{run.failure['reason']}; ademas: {motivo}",
                               "log_text": run.failure.get("log_text", "") or log_text}
            postproceso.postprocesar_cambios_aider(cfg, report=run.report)
            guardar_wip(run, f"wip: trabajo interrumpido del agente local en #{run.n}\n\nRefs #{run.n}.")
            etapa_publicar(run)
            run.report.registrar_etapa("rescate", inicio, time.monotonic() - t0, f"OK ({run.result})")
        except (Exception, Interrupted) as e:
            log(cfg, f"no pude dejar el PR borrador durante el corte: {redact(str(e))}. "
                     f"La proxima corrida retoma desde el checkpoint")
            run.cp["status"] = "in_progress"
            run.cp["failure_reason"] = motivo
            save_checkpoint(cfg, run.cp, run.dry_run)
            run.result = run.result or "sin_pr"
            run.report.registrar_etapa("rescate", inicio, time.monotonic() - t0, f"error ({redact(str(e))[:80]})")
    finally:
        _SIGNALS["rescue"] = False


def finalizar_reporte(run: Run) -> str:
    """Sincroniza el estado final en `run.report` y escribe el archivo Markdown de la corrida."""
    run.report.branch = run.branch
    run.report.pr = run.pr
    run.report.failure = run.failure
    run.report.final_status = run.result or run.cp.get("status") or "desconocido"
    if not run.report.touched_files and run.branch:
        try:
            run.report.touched_files = verificacion.archivos_modificados_en_rama(run.cfg)
        except Exception:
            pass
    # Cerramos la traza antes de escribir el reporte para poder incluir el link a Phoenix.
    run.report.trace_url = trazas.cerrar_corrida(run)
    try:
        run.report_path = reporte.escribir_reporte_run(run.cfg, run.report)
    except Exception as e:
        log(run.cfg, f"aviso: no pude escribir el reporte de la corrida: {redact(str(e))}")
        run.report_path = ""
    return run.report_path


def resumen_final(run: Run) -> None:
    """Siempre se imprime al final (stdout y log principal): qué se hizo, reporte y dónde mirar."""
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
        f"  reporte: {run.report_path or '(no generado)'}",
        f"  logs: {cfg.logs_dir}/ (agente-{now_local(cfg).strftime('%Y%m%d')}.log, issue-{run.n}-*.md y *.aider.log)",
    ]
    if run.dry_run:
        lineas.append("DRY RUN: no se hizo push ni PR" + (f". En una corrida real, {run.would}." if run.would else "."))
    lineas.append("=" * 60)
    log(cfg, "\n".join(lineas))


def recover_interrupted(cfg: Config, state: dict, dry_run: bool) -> None:
    """Si el contenedor se cortó a mitad de un issue, lo dejamos retomable si hay checkpoint.

    Solo si NO hay checkpoint (por ejemplo, corridas de la versión anterior) lo marcamos fallido,
    porque no sabemos desde dónde seguir."""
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
        github.comment_issue(
            cfg, n,
            f"🤖 El agente local se interrumpio mientras trabajaba en este issue. "
            f"Le saque `{LABEL_DOING}` y le puse `{LABEL_FAIL}`.",
            dry_run,
        )
        github.set_labels(cfg, n, [LABEL_FAIL], [LABEL_DOING], dry_run)
