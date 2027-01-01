"""Receta principal del agente: lee de arriba abajo cómo se procesa un issue y un ciclo.

Este archivo existe para que cualquiera (por ejemplo, alumnos de AI Engineering) pueda
entender el flujo completo sin bucear en 2.500 líneas: cada paso delega en `etapas.py`."""
from __future__ import annotations

from . import ajustes_r134, candado, checkpoints, config, etapas, git_ops, github, mecanicos, prompts, temporales, terminar
from .checkpoints import Interrupted
from .config import AgentError, Config, LABEL_DOING, LABEL_FAIL, SafetyError, log, now_local, redact, tail


@temporales.con_temporales
def procesar_issue(cfg: Config, issue: dict, state: dict, dry_run: bool, restart: bool = False,
                   decisions: list[str] | None = None) -> bool:
    """Recorre las etapas de un issue en orden usando checkpoints. Devuelve True si terminó con PR."""
    n = int(issue["number"])
    decs = prompts.cargar_decisiones_samuel(cfg, n, decisions)
    continue_branch = (issue.get("_continue_branch") or "") if not restart else ""

    # 0. Carpeta propia del issue: aunque otra corrida se saltee el candado, no comparte archivos.
    candado.usar_carpeta_del_issue(cfg, n)
    # 0b. r13.4: si el issue es de formato (gofmt), las limpiezas de espacios no revierten nada.
    ajustes_r134.marcar_issue_de_formato(cfg, issue)

    # 1. Cargar o iniciar checkpoint (retomar ahorra tokens; --restart arranca de cero).
    if restart:
        checkpoints.discard_checkpoint(cfg, n, dry_run)
    cp = checkpoints.load_checkpoint(cfg, n, dry_run)
    resume = (checkpoints.es_retomable(cfg, n, dry_run) or bool(continue_branch)) and not restart
    if not resume or not cp:
        cp = checkpoints.new_checkpoint(cfg, issue)
    if continue_branch:
        cp["branch"] = continue_branch
    cp["attempts"] = int(cp.get("attempts", 0)) + 1
    cp["status"] = "in_progress"
    checkpoints.save_checkpoint(cfg, cp, dry_run)

    if continue_branch:
        log(cfg, f"continuo el PR existente del issue #{n} en rama '{continue_branch}' con decisiones de "
                 f"{etapas.autor_de_las_decisiones(cfg)} (intento {cp['attempts']})")
    elif resume:
        log(cfg, f"retomo el issue #{n} desde la etapa '{checkpoints.ultima_etapa(cp)}' (intento {cp['attempts']})")

    # 1b. Decisiones mecanicas (borrar, ejecutable, cuerpo-pr): las hace el pipeline, no Aider.
    # A Aider solo le llegan las decisiones de texto libre.
    pasos_mecanicos, decs_libres = mecanicos.separar_decisiones(decs)
    if pasos_mecanicos:
        log(cfg, f"issue #{n}: {len(pasos_mecanicos)} decision(es) mecanica(s) y {len(decs_libres)} de texto libre para Aider")

    # 2. Ejecutar las etapas en orden: reclamar -> rama -> implementar/decisiones -> verificar -> publicar.
    run = etapas.Run(cfg, issue, state, cp, dry_run, resume, decisions=decs_libres)
    run.pasos_mecanicos = pasos_mecanicos
    run.report.decisiones_mecanicas = [p["origen"] for p in pasos_mecanicos]
    try:
        etapas.etapa_reclamar(run, restart=restart, continue_branch=continue_branch)
        etapas.etapa_preparar_rama(run, continue_branch=continue_branch)

        # Antes de Aider: asi Aider trabaja sobre el arbol ya corregido (por ejemplo, sin el archivo borrado).
        resultados_mec = mecanicos.aplicar_pasos_de_archivos(cfg, pasos_mecanicos, dry_run, run.branch) if pasos_mecanicos else []

        if continue_branch and not decs_libres and pasos_mecanicos:
            # Solo hay pasos mecanicos: no gastamos una llamada al modelo.
            log(cfg, f"issue #{n}: solo hay decisiones mecanicas; no llamo a Aider")
            hubo_cambios = git_ops.hay_trabajo(cfg) or mecanicos.cuerpo_pedido(pasos_mecanicos) is not None
        elif continue_branch:
            hubo_cambios = etapas.etapa_aplicar_decisiones(run)
        else:
            hubo_cambios = etapas.etapa_implementar(run)

        # Despues de Aider: si el modelo recreo un archivo borrado o perdio el modo, lo volvemos a aplicar.
        if pasos_mecanicos:
            resultados_mec = mecanicos.aplicar_pasos_de_archivos(cfg, pasos_mecanicos, dry_run, run.branch)
            run.resultados_mecanicos = resultados_mec
            if resultados_mec:
                hubo_cambios = hubo_cambios or git_ops.hay_trabajo(cfg)
        if not hubo_cambios and continue_branch and getattr(run, "decisiones_sin_cambios", False):
            # r13.2: ronda de decisiones sin ninguna edicion: salida distinta, sin push ni agente:fallo.
            etapas.decisiones_sin_cambios(run, "Aider no modifico ningun archivo, ni siquiera al reintentar")
        elif not hubo_cambios:
            etapas.sin_cambios(run, "Aider no modifico ningun archivo")
        else:
            etapas.etapa_verificar(run)
            # r13.4: si la verificacion (o el alcance de archivos) sigue fallando despues de los
            # intentos de arreglo, NO publicamos: no se pushea codigo roto ni fuera de alcance.
            if run.failure is not None and not run.dry_run:
                ajustes_r134.no_publicar_por_verificacion(run)
            else:
                etapas.etapa_publicar(run)
    except SafetyError:
        raise
    except Interrupted as e:
        etapas.rescatar(run, str(e))
    except AgentError as e:
        log(cfg, f"el issue #{n} se corto: {e.reason}")
        if e.log_text:
            log(cfg, f"detalle del error: {tail(e.log_text, 500)}")
        if run.branch and git_ops.hay_trabajo_seguro(cfg, run.branch):
            etapas.rescatar(run, e.reason, e.log_text)
        elif not run.branch:
            run.result = "sin_pr"
            run.failure = {"reason": e.reason, "log_text": e.log_text}
            run.cp["failure_reason"] = e.reason
            checkpoints.save_checkpoint(cfg, run.cp, dry_run)
            github.comment_issue(cfg, n, f"🤖 **El agente local no pudo empezar este issue.**\n\nMotivo: {e.reason}.", dry_run)
            github.set_labels(cfg, n, [LABEL_FAIL], [LABEL_DOING], dry_run)
        else:
            etapas.sin_cambios(run, e.reason)
    except Exception as e:
        log(cfg, f"error inesperado en el issue #{n}: {redact(repr(e))}")
        etapas.rescatar(run, f"error inesperado: {redact(repr(e))[:200]}")
    finally:
        # 3. Siempre dejamos reporte Markdown (data/agent/runs/) y resumen final, incluso ante cortes.
        # Despues de publicar: el cuerpo pedido se escribe al final, asi el pipeline no lo pisa.
        mecanicos.finalizar_cuerpo_pr(run)
        # r13: despues de publicar (y de las rondas de la cola, que pasan por aca) terminamos el PR:
        # diff minimo, capturas, plantilla y salir de borrador si el CI esta verde.
        try:
            if run.result == "decisiones_sin_cambios":
                log(cfg, "terminar: la ronda de decisiones no dejo cambios; no toco el PR")
            else:
                terminar.etapa_terminar_pr(run)
        except Exception as e:
            log(cfg, f"terminar: error inesperado, dejo el PR como esta: {redact(repr(e))[:200]}")
        etapas.finalizar_reporte(run)
        etapas.resumen_final(run)

    # r13.2: la cola de decisiones lee esto para saber si la ronda quedo sin cambios.
    cfg.resultado_corrida = run.result
    return run.result in ("pr_listo", "dry_run")


def run_cycle(cfg: Config, dry_run: bool = False, only: int | None = None, restart: bool = False,
              decisions: list[str] | None = None, polling: bool = False) -> None:
    """Un ciclo completo: recupera cortes, vigila CI de PRs propios, busca un issue y lo procesa.

    Antes de tocar nada toma el candado global (data/agent/run.lock): nunca hay dos corridas
    a la vez. En polling, si esta ocupado, saltea el ciclo; una corrida manual espera."""
    lock = candado.CandadoCorrida(cfg, modo="polling" if polling else "manual", issue=only)
    if not lock.tomar(esperar=not polling):
        return
    try:
        # r13.3: ya tenemos el candado, asi que podemos borrar restos de un corte anterior.
        if not dry_run:
            temporales.limpiar_restos(cfg)
        with temporales.usar(cfg):
            _run_cycle_con_candado(cfg, dry_run, only, restart, decisions, lock, polling=polling)
    finally:
        lock.soltar()


def _run_cycle_con_candado(cfg: Config, dry_run: bool, only: int | None, restart: bool,
                          decisions: list[str] | None, lock: candado.CandadoCorrida,
                          polling: bool = False) -> None:
    checkpoints.install_signal_handlers()
    state = checkpoints.load_state(cfg)
    if not dry_run:
        etapas.recover_interrupted(cfg, state, dry_run)
        checkpoints.save_state(cfg, state)

    # Primero miramos el CI de lo que ya abrimos: arreglar un PR en rojo es más barato que empezar otro.
    if state.get("watching"):
        github.vigilar_ci(cfg, state, dry_run)
        if not dry_run:
            checkpoints.save_state(cfg, state)

    # Cola de decisiones de Tito: solo en el ciclo automatico (polling) y en modo real.
    # Va antes de buscar issues nuevos para que el feedback de revision tenga prioridad.
    if polling and not dry_run and only is None:
        from . import cola_decisiones
        if cola_decisiones.procesar_cola(cfg, lock):
            return

    issue = github.buscar_issue(cfg, only, dry_run=dry_run, restart=restart, decisions=decisions)
    if not issue:
        log(cfg, "sin issues para el agente" if only is None else f"no hay nada para hacer con el issue #{only} (ver motivos arriba)")
        if dry_run:
            log(cfg, "DRY RUN: no se hizo push ni PR. No habia issue para trabajar.")
        return

    # Topes del equipo: máximo de issues por día y máximo de PRs abiertos simultáneos.
    retomando = bool(issue.get("_resume"))
    done = checkpoints.issues_today(cfg, state)
    if only is None and not retomando and done >= cfg.max_issues_per_day:
        log(cfg, f"llegue al limite de {cfg.max_issues_per_day} issues por dia ({done} hoy); no tomo otro")
        return
    if only is None and not retomando and cfg.max_open_prs > 0:
        abiertos = github.contar_prs_abiertos(cfg)
        if abiertos >= cfg.max_open_prs:
            log(cfg, f"hay {abiertos} PR(s) abiertos (tope MAX_OPEN_PRS={cfg.max_open_prs}); "
                     f"no tomo un issue nuevo hasta que se mergeen o cierren")
            return

    # Si esta corrida vino de la cola de decisiones de Tito, lo anotamos en el issue
    # para que procesar_issue lo copie al reporte de la corrida.
    origen = getattr(cfg, "origen_corrida", None)
    if origen:
        issue["_origen_cola"] = dict(origen)

    lock.anotar_issue(int(issue["number"]))
    github.ensure_labels(cfg, dry_run)
    if not dry_run:
        if not retomando:
            checkpoints.count_issue_today(cfg, state)  # retomar no gasta un issue nuevo del día
        state["current"] = {"issue": issue["number"], "started": now_local(cfg).isoformat()}
        checkpoints.save_state(cfg, state)
    try:
        procesar_issue(cfg, issue, state, dry_run, restart=restart, decisions=decisions)
    finally:
        if not dry_run:
            state["current"] = None
            checkpoints.save_state(cfg, state)


def _procesar_issue_puntual(cfg: Config, n: int, decisions: list[str]) -> bool:
    """Corre UN issue con decisiones, igual que `--issue N --decision ...`, pero SIN tomar el candado.

    Lo usa la cola de decisiones (cola_decisiones.py) desde dentro de un ciclo de polling que ya
    tiene el candado global. Devuelve True si el issue se proceso (aunque haya terminado con fallo
    registrado); False si no habia nada que hacer con ese issue (por ejemplo, ya no esta abierto)."""
    state = checkpoints.load_state(cfg)
    issue = github.buscar_issue(cfg, n, dry_run=False, restart=False, decisions=decisions)
    if not issue:
        log(cfg, f"cola: no hay nada para hacer con el issue #{n} (ver motivos arriba)")
        return False
    lock_issue = int(issue["number"])
    origen = getattr(cfg, "origen_corrida", None)
    if origen:
        issue["_origen_cola"] = dict(origen)
    github.ensure_labels(cfg, False)
    state["current"] = {"issue": lock_issue, "started": now_local(cfg).isoformat()}
    checkpoints.save_state(cfg, state)
    try:
        procesar_issue(cfg, issue, state, dry_run=False, restart=False, decisions=decisions)
    finally:
        state["current"] = None
        checkpoints.save_state(cfg, state)
    return True
