"""Interacción con GitHub vía `gh`: labels, comentarios, búsqueda de issues, PRs y vigilancia de CI.

Respeta las reglas del equipo:
- Nunca mergea PRs.
- `MAX_OPEN_PRS` (default 5): frena nuevos issues si ya hay 5 PRs abiertos.
- `AGENT_COMMENTS` (default false): no comenta en issues ni PRs salvo que se habilite.
- `pr_body` sigue la plantilla oficial `.github/pull_request_template.md`."""
from __future__ import annotations

import json
import re

from . import aider, config, verificacion
from .aider import es_resumen_valido, resumen_desde_issue
from .checkpoints import (
    es_retomable,
    issue_log_files,
    load_checkpoint,
    marcar_ci_en_checkpoint,
    ultima_etapa,
)
from .config import (
    AgentError,
    CONV_RE,
    Config,
    Deadline,
    FAIL_CONCLUSIONS,
    LABEL_DEFS,
    LABEL_DOING,
    LABEL_FAIL,
    LABEL_PR,
    LABEL_TODO,
    OK_CONCLUSIONS,
    env,
    log,
    now_local,
    redact,
    tail,
)
from .git_ops import (
    assert_agent_branch,
    changed_files,
    commit_cambios,
    commits_ahead,
    ensure_clone,
    git,
    push_rama,
)
from .prompts import cargar_decisiones_samuel
from .verificacion import archivos_para_fix

def gh_json(args: list[str], timeout: float = 90):
    proc = config.run(["gh", *args], timeout=timeout)
    if proc.returncode != 0:
        raise AgentError(f"gh {' '.join(args[:2])} fallo", redact(proc.stderr.strip()[:500]))
    return json.loads(proc.stdout or "null")


def gh_ok(cfg: Config, args: list[str], what: str, timeout: float = 90) -> bool:
    """Comando de gh que puede fallar sin romper todo (por ejemplo, labels sin permiso)."""
    proc = config.run(["gh", *args], timeout=timeout)
    if proc.returncode != 0:
        log(cfg, f"aviso: no pude {what}: {redact(proc.stderr.strip()[:200])}")
        return False
    return True



# ---------------------------------------------------------------- Labels

def ensure_labels(cfg: Config, dry_run: bool) -> None:
    """Crea los labels del agente si faltan. Si el token no puede, seguimos igual."""
    if dry_run:
        return
    try:
        existing = {l["name"] for l in gh_json(["label", "list", "-R", cfg.repo, "--limit", "200", "--json", "name"]) or []}
    except AgentError as e:
        log(cfg, f"aviso: no pude listar labels ({e.reason}); sigo sin crearlos")
        return
    for name, (color, desc) in LABEL_DEFS.items():
        if name not in existing:
            if gh_ok(cfg, ["label", "create", name, "-R", cfg.repo, "--color", color, "--description", desc], f"crear el label {name}"):
                log(cfg, f"cree el label '{name}'")


def set_labels(cfg: Config, number: int, add: list[str], remove: list[str], dry_run: bool) -> None:
    if dry_run:
        log(cfg, f"[dry-run] no cambio labels del issue #{number} (agregar {add or '-'}, quitar {remove or '-'})")
        return
    for lab in add:
        gh_ok(cfg, ["issue", "edit", str(number), "-R", cfg.repo, "--add-label", lab], f"agregar '{lab}' al issue #{number}")
    for lab in remove:
        gh_ok(cfg, ["issue", "edit", str(number), "-R", cfg.repo, "--remove-label", lab], f"quitar '{lab}' del issue #{number}")


def comment_issue(cfg: Config, number: int, body: str, dry_run: bool) -> None:
    body = redact(body)
    if not cfg.comments_enabled:
        log(cfg, f"[sin comentarios] AGENT_COMMENTS=false: no comento en el issue #{number} (el estado queda en labels/PR)")
        return
    if dry_run:
        log(cfg, f"[dry-run] no comento en el issue #{number}. Comentario que hubiera dejado:\n{body}")
        return
    gh_ok(cfg, ["issue", "comment", str(number), "-R", cfg.repo, "--body", body], f"comentar en el issue #{number}")


def comment_pr(cfg: Config, number: int, body: str, dry_run: bool) -> None:
    body = redact(body)
    if not cfg.comments_enabled:
        log(cfg, f"[sin comentarios] AGENT_COMMENTS=false: no comento en el PR #{number} (el estado queda en el PR/labels)")
        return
    if dry_run:
        log(cfg, f"[dry-run] no comento en el PR #{number}. Comentario que hubiera dejado:\n{body}")
        return
    gh_ok(cfg, ["pr", "comment", str(number), "-R", cfg.repo, "--body", body], f"comentar en el PR #{number}")




# ---------------------------------------------------------------- Paso 1: buscar_issue

def open_agent_branches(cfg: Config) -> dict[int, list[str]]:
    """PRs abiertos cuya rama empieza con agente/<n>-, agrupados por numero de issue."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,headRefName"]) or []
    found: dict[int, list[str]] = {}
    for pr in prs:
        m = re.match(r"^agente/(\d+)-", pr.get("headRefName") or "")
        if m:
            found.setdefault(int(m.group(1)), []).append(pr["headRefName"])
    return found


def contar_prs_abiertos(cfg: Config) -> int:
    """Cuenta los PRs abiertos en el repo para respetar el tope del equipo (MAX_OPEN_PRS, default 5).

    En los-lloroncitos/guachiman9 el agente usa la cuenta de Samuel y la regla del equipo limita
    los PRs abiertos simultaneos para no saturar las revisiones de Tito. Contamos todos los PRs
    abiertos del repo (en la practica, los de la cuenta del autor) antes de tomar un issue nuevo."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,author,headRefName"]) or []
    return len(prs)



def buscar_issue(cfg: Config, only: int | None = None, dry_run: bool = False,
                 restart: bool = False, decisions: list[str] | None = None) -> dict | None:
    """Elige UN issue, con prioridad para los que quedaron a medias (retomables).

    Candidato nuevo: abierto, con label `agente`, sin `agente:en-curso`/`agente:pr-abierto`
    y sin un PR abierto desde una rama agente/<n>-*.
    Retomable: tiene checkpoint sin terminar (y no un PR ya abierto), aunque tenga `agente:en-curso`.
    Con `only`, toma ese issue puntual (salvo que ya tenga `agente:pr-abierto` y su checkpoint este terminado)."""
    issues = gh_json(["issue", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                      "--json", "number,title,labels,createdAt"]) or []
    with_pr = open_agent_branches(cfg)
    retomables, nuevos = [], []
    for it in issues:
        n = int(it["number"])
        labels = {l["name"] for l in it.get("labels") or []}
        if only is not None:
            if n != only:
                continue
        elif LABEL_TODO not in labels:
            continue

        if not restart and es_retomable(cfg, n, dry_run):
            cp = load_checkpoint(cfg, n, dry_run) or {}
            if LABEL_PR in labels and cp.get("pr"):
                log(cfg, f"issue #{n}: ya tiene PR y su checkpoint esta terminado, lo salteo")
                continue
            log(cfg, f"issue #{n}: quedo a medias en un intento anterior (checkpoint en "
                     f"'{ultima_etapa(cp)}'); lo retomo desde ahi")
            it = {**it, "_resume": True}
            retomables.append(it)
            continue

        if only is None and LABEL_FAIL in labels and not restart:
            # Si fallo, no lo reintentamos solos: alguien tiene que revisar y sacar el label.
            log(cfg, f"issue #{n}: tiene '{LABEL_FAIL}', espero a que alguien lo revise y saque ese label")
            continue
        if LABEL_DOING in labels and not restart:
            log(cfg, f"issue #{n}: tiene '{LABEL_DOING}' pero no hay checkpoint para retomar; "
                     f"lo salteo (usa --issue {n} --restart para empezarlo de cero)")
            continue
        if only is not None and not restart:
            decs = cargar_decisiones_samuel(cfg, n, decisions)
            if decs and n in with_pr:
                branch = with_pr[n][0]
                # Si la corrida vino de la cola, el autor es quien encolo (por ejemplo Tito), no Samuel.
                autor = (getattr(cfg, "origen_corrida", None) or {}).get("autor") or "Samuel"
                log(cfg, f"issue #{n}: ya tiene PR abierto en rama '{branch}' y hay {len(decs)} decision(es) de {autor}; "
                         f"continuo sobre ese PR para aplicarlas")
                retomables.append({**it, "_resume": True, "_continue_branch": branch})
                continue
        if LABEL_PR in labels and not restart:
            log(cfg, f"issue #{n}: ya tiene '{LABEL_PR}', lo salteo")
            continue
        if n in with_pr and not restart:
            log(cfg, f"issue #{n}: ya hay un PR abierto desde {with_pr[n][0]}, lo salteo")
            continue
        nuevos.append(it)

    # Primero lo que quedo a medias: terminar cuesta menos que empezar de cero.
    grupo = retomables or nuevos
    if only is not None and not grupo:
        if not any(int(i["number"]) == only for i in issues):
            log(cfg, f"el issue #{only} no existe o no esta abierto")
        return None
    if not grupo:
        return None
    # El mas viejo primero: orden de llegada.
    grupo.sort(key=lambda i: (i.get("createdAt") or "", int(i["number"])))
    chosen = grupo[0]
    log(cfg, f"paso 1/6 buscar_issue: elegi el issue #{chosen['number']} '{chosen.get('title', '')}' "
             f"({len(grupo)} candidato(s){', retomando' if chosen.get('_resume') else ''})")
    full = gh_json(["issue", "view", str(chosen["number"]), "-R", cfg.repo,
                    "--json", "number,title,body,labels,comments,url"])
    if chosen.get("_resume"):
        full["_resume"] = True
    if chosen.get("_continue_branch"):
        full["_continue_branch"] = chosen["_continue_branch"]
    return full



def pr_title(issue: dict) -> str:
    """Titulo `<type>(scope): ... (#n)`, siguiendo como titula Roger sus PRs."""
    n = int(issue["number"])
    title = (issue.get("title") or "").strip()
    title = re.sub(rf"\s*\(#{n}\)\s*$", "", title)
    if not CONV_RE.match(title):
        labels = {l["name"] for l in issue.get("labels") or []}
        kind = "fix" if "bug" in labels else "feat"
        scope = next((l for l in ("gameplay", "look", "ui", "audio", "fx", "anim", "tech-debt") if l in labels), "")
        title = f"{kind}({scope}): {title}" if scope else f"{kind}: {title}"
    return f"{title} (#n)".replace("(#n)", f"(#{n})")


GO_STANDARD_METHODS = {
    "String", "Error", "MarshalJSON", "UnmarshalJSON", "MarshalText", "UnmarshalText",
    "ServeHTTP", "Read", "Write", "Close", "Len", "Less", "Swap", "Format", "GoString",
    "Scan", "Value",
}
GO_EXPORTED_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Z][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\("
)



def pr_body(cfg: Config, issue: dict, summary: str, branch: str, failure: dict | None = None,
            draft_reasons: list[str] | None = None, flaky_tests: list[str] | None = None,
            visual_files: list[str] | None = None, open_decisions: list[str] | None = None,
            unused_exports: list[dict] | None = None, touched_files: list[str] | None = None,
            env_failures: list[str] | None = None, applied_decisions: list[str] | None = None,
            replaced_prs: list[int] | None = None, cuerpo_pedido: bool = False) -> str:
    """Cuerpo del PR siguiendo la plantilla oficial del equipo (.github/pull_request_template.md).

    Si `failure` o `draft_reasons` vienen, explica claramente por que quedo en borrador."""
    n = int(issue["number"])
    title = (issue.get("title") or f"issue #{n}").strip()
    summary = (summary or "").strip()
    if not es_resumen_valido(summary):
        summary = ""
    draft_reasons = list(draft_reasons or [])
    flaky_tests = list(flaky_tests or [])
    env_failures = list(env_failures or [])
    applied_decisions = list(applied_decisions or [])
    visual_files = list(visual_files or [])
    open_decisions = list(open_decisions or [])
    unused_exports = list(unused_exports or [])
    touched_files = list(touched_files or [])
    asset_files = [f for f in touched_files if f.startswith("assets/")]

    is_draft = bool(failure or draft_reasons)
    fallback_resumen = resumen_desde_issue(issue)
    resumen_corto = summary.splitlines()[0][:240] if summary else fallback_resumen

    if visual_files:
        capturas_txt = (
            "Pendiente de capturas (cambio visual detectado en "
            + ", ".join(f"`{f}`" for f in visual_files[:5])
            + "). Queda en borrador hasta sumar 1 a 3 capturas del cambio concreto con:\n"
            + "`scripts/pr-shots.sh --edit <n° de PR> \"/tmp/shots/x.png=qué se ve\"`."
        )
    else:
        capturas_txt = "N/A (cambio sin efecto visual directo)."

    if asset_files:
        assets_txt = "\n".join(f"- `{f}` (revisar licencia y créditos si corresponde)" for f in asset_files[:10])
    else:
        assets_txt = "Sin assets nuevos."

    riesgo = "Medio" if (is_draft or visual_files) else "Bajo"
    riesgo_motivo = (
        "PR en borrador generado por el agente local; revisar los motivos pendientes abajo antes de marcarlo listo."
        if is_draft else
        "Cambio acotado al issue con verificacion local en verde; requiere revision humana antes de mergear."
    )

    if failure:
        step = failure.get("failed_step") or "verificacion local"
        verif_line = f"- Verificacion en el contenedor del agente: fallo `{step}` (ver detalle abajo)."
    else:
        verif_line = "- Verificado en el contenedor del agente: `go vet ./...`, `go test ./...` y `go build ./cmd/client`."

    lines = [
        "## Qué cambia para el jugador",
        resumen_corto,
        "",
        "## Por qué",
        f"Resuelve el issue #{n}: {title}.",
        "",
    ]
    # Si una decision pide el cuerpo del PR y el cambio no toca Go, los pasos genericos
    # de go test / go run no aplican (caso #291: solo scripts y workflow).
    toca_go = any(f.endswith(".go") for f in touched_files)
    if cuerpo_pedido and not toca_go:
        lines += [
            "## Cómo probarlo",
            f"Verificar los criterios de aceptacion del issue #{n} sobre los archivos tocados.",
        ]
    else:
        lines += [
            "## Cómo probarlo (2 minutos)",
            "1. Ejecutar `go test ./...` en el repo.",
            "2. Correr el cliente (`go run ./cmd/client`) en el modo/escena correspondiente al issue.",
            f"3. Verificar los criterios de aceptacion del issue #{n}.",
        ]
    lines += [
        "",
        "## Capturas / clip",
        capturas_txt,
        "",
        "## Assets",
        assets_txt,
        "",
        "## Riesgo",
        f"{riesgo} — {riesgo_motivo}",
        "",
        "---",
        "",
        "## Detalle técnico",
        f"- Rama `{branch}`, creada desde `{cfg.base_branch}`.",
        verif_line,
    ]
    if touched_files:
        lines.append("- Archivos tocados: " + ", ".join(f"`{f}`" for f in touched_files[:15]))
    if flaky_tests:
        lines.append(
            "- Tests inestables (flaky) detectados en verificacion local (fallaron en el primer intento y pasaron al reintentar): "
            + ", ".join(f"`{t}`" for t in flaky_tests)
        )
    if env_failures:
        lines.append(
            "- Tests de entorno del contenedor (fallan solo dentro del contenedor del agente; el CI de GitHub decide): "
            + ", ".join(f"`{t}`" for t in env_failures)
        )
    if applied_decisions and not cuerpo_pedido:
        lines += ["- Decisiones de Samuel aplicadas:"]
        lines += [f"  - {d}" for d in applied_decisions]
    if summary:
        lines += ["", "### Resumen del agente", summary[:3000]]

    if is_draft:
        logs = issue_log_files(cfg, n)
        lines += ["", "## ⚠️ Trabajo incompleto (PR en borrador)", ""]
        if failure:
            lines.append(f"- Fallo de verificacion/ejecucion: **{failure.get('reason', 'desconocido')}**.")
            if failure.get("failed_step"):
                lines.append(f"- Paso que fallo: `{failure['failed_step']}`")
        for r in draft_reasons:
            lines.append(f"- {r}")
        if unused_exports:
            lines += ["", "Funciones/metodos Go exportados nuevos sin llamadas fuera de `*_test.go`:"]
            lines += [f"- `{x['name']}` en `{x['file']}`" for x in unused_exports[:15]]
        if open_decisions:
            lines += ["", "Decisiones abiertas reservadas a Samuel (confirmar antes de mergear):"]
            lines += [f"- {d}" for d in open_decisions]
        lines += [
            "",
            "Queda como borrador para que una persona lo revise y lo termine. "
            "Cuando este bien, se puede marcar como listo para revision.",
        ]
        if failure and failure.get("log_text"):
            lines += ["", "<details><summary>Final de la salida que fallo</summary>", "", "```",
                      redact(tail(failure["log_text"], 3000).strip()), "```", "</details>"]
        if logs:
            lines += ["", "Logs del agente (en la Mac mini, `data/agent/logs/`):", ""]
            lines += [f"- `{name}`" for name in logs[-8:]]
            lines += [f"- `agente-{now_local(cfg).strftime('%Y%m%d')}.log` (log principal)"]

    if replaced_prs:
        # Sin comentarios en GitHub: el aviso de reemplazo va en el cuerpo del PR nuevo.
        lines += ["", "Reemplaza a " + ", ".join(f"#{p}" for p in replaced_prs)
                  + " (PR anterior del agente para el mismo issue, cerrado sin comentarios)."]

    lines += [
        "",
        "> 🤖 PR generado por el agente local de la Mac mini (Aider + modelo del proxy de 4Geeks). "
        "Necesita revision humana (Tito) antes de mergear: revisar el codigo, las capturas y el checklist de la plantilla.",
        "",
        f"Closes #{n}",
    ]
    return "\n".join(lines)



def buscar_pr_de_rama(cfg: Config, branch: str) -> dict | None:
    """PR abierto cuya rama es exactamente `branch`, si existe. Evita abrir PRs duplicados."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,url,headRefName,isDraft"]) or []
    for pr in prs:
        if pr.get("headRefName") == branch:
            return pr
    return None


def abrir_o_actualizar_pr(cfg: Config, issue: dict, branch: str, summary: str, dry_run: bool,
                         draft: bool, failure: dict | None = None,
                         pr_meta: dict | None = None) -> dict | None:
    """Abre el PR de la rama, o actualiza el que ya exista (por ejemplo un borrador abierto antes).

    - `draft=True`: PR en borrador (trabajo incompleto, para revisar igual).
    - `draft=False`: PR listo para revision. Si antes era borrador, lo marca como listo.
    """
    assert_agent_branch(branch)
    n = int(issue["number"])
    title = pr_title(issue)
    meta = pr_meta or {}
    body = pr_body(
        cfg, issue, summary, branch, failure,
        draft_reasons=meta.get("draft_reasons"),
        flaky_tests=meta.get("flaky_tests"),
        visual_files=meta.get("visual_files"),
        open_decisions=meta.get("open_decisions"),
        unused_exports=meta.get("unused_exports"),
        touched_files=meta.get("touched_files"),
        env_failures=meta.get("env_failures"),
        applied_decisions=meta.get("applied_decisions"),
        replaced_prs=meta.get("replaced_prs"),
        cuerpo_pedido=bool(meta.get("cuerpo_pedido")),
    )
    tipo = "borrador" if draft else "listo para revision"
    if dry_run:
        log(cfg, f"[dry-run] paso 5/6 abrir_pr: no abro PR ({tipo}). Titulo: {title}\n{body}")
        diff = git(cfg, "diff", "--stat", f"origin/{cfg.base_branch}...HEAD", check=False).stdout
        log(cfg, f"[dry-run] cambios en la rama {branch}:\n{diff.strip() or '(sin commits)'}")
        return None

    existente = buscar_pr_de_rama(cfg, branch)
    if existente:
        num = int(existente["number"])
        gh_ok(cfg, ["pr", "edit", str(num), "-R", cfg.repo, "--title", title, "--body", body],
              f"actualizar el PR #{num}")
        if draft and not existente.get("isDraft"):
            gh_ok(cfg, ["pr", "ready", str(num), "-R", cfg.repo, "--undo"], f"pasar el PR #{num} a borrador")
        elif not draft and existente.get("isDraft"):
            gh_ok(cfg, ["pr", "ready", str(num), "-R", cfg.repo], f"marcar el PR #{num} como listo")
        url = existente.get("url") or ""
        log(cfg, f"paso 5/6 abrir_pr: el PR #{num} ya existia para {branch}; lo actualice ({tipo}) {url}")
        return {"number": num, "url": url, "draft": draft}

    cmd = ["gh", "pr", "create", "-R", cfg.repo, "--base", cfg.base_branch, "--head", branch,
           "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    proc = config.run(cmd, timeout=120)
    if proc.returncode != 0:
        # Carrera o PR creado a mano: si GitHub dice que ya existe, lo buscamos y actualizamos.
        existente = buscar_pr_de_rama(cfg, branch)
        if existente:
            return abrir_o_actualizar_pr(cfg, issue, branch, summary, dry_run, draft, failure, pr_meta=pr_meta)
        raise AgentError("no pude abrir el PR", redact(proc.stderr.strip()))
    url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    m = re.search(r"/pull/(\d+)", url)
    num = int(m.group(1)) if m else None
    log(cfg, f"paso 5/6 abrir_pr: abri el PR #{num} ({tipo}) '{title}' {url}")
    return {"number": num, "url": url, "draft": draft}


def abrir_pr(cfg: Config, issue: dict, branch: str, summary: str, dry_run: bool) -> dict | None:
    """Version original: push + PR listo. Se mantiene para quien la use; el flujo nuevo usa
    `abrir_o_actualizar_pr`, que ademas evita duplicados."""
    n = int(issue["number"])
    if dry_run:
        return abrir_o_actualizar_pr(cfg, issue, branch, summary, dry_run=True, draft=False)
    push_rama(cfg, branch, dry_run=False)
    pr = abrir_o_actualizar_pr(cfg, issue, branch, summary, dry_run=False, draft=False)
    sha = git(cfg, "rev-parse", "HEAD").stdout.strip()
    return {"issue": n, "pr": pr["number"] if pr else None, "branch": branch, "sha": sha,
            "ci_attempts": 0, "url": pr["url"] if pr else ""}


# ---------------------------------------------------------------- Paso 6: vigilar_ci

def ci_state(cfg: Config, sha: str) -> tuple[str, list[dict]]:
    """Estado del CI de un commit segun la API de Actions (el token no tiene permiso Checks).

    Devuelve ('pending' | 'success' | 'failure' | 'none', runs fallidos).
    """
    data = gh_json(["api", f"repos/{cfg.repo}/actions/runs?head_sha={sha}&per_page=50"]) or {}
    latest: dict[str, dict] = {}
    for r in data.get("workflow_runs") or []:
        key = str(r.get("workflow_id") or r.get("name"))
        prev = latest.get(key)
        if prev is None or (r.get("created_at") or "", r.get("run_attempt") or 0) > (prev.get("created_at") or "", prev.get("run_attempt") or 0):
            latest[key] = r
    runs = list(latest.values())
    if not runs:
        return "none", []
    if any((r.get("status") or "") != "completed" for r in runs):
        return "pending", []
    failed = [r for r in runs if (r.get("conclusion") or "").lower() in FAIL_CONCLUSIONS]
    if failed:
        return "failure", failed
    return "success", []


def failed_log(cfg: Config, runs: list[dict]) -> str:
    chunks = []
    for r in runs[:2]:
        proc = config.run(["gh", "run", "view", str(r.get("id")), "-R", cfg.repo, "--log-failed"], timeout=180)
        text = proc.stdout or ""
        errs = [ln for ln in text.splitlines() if re.search(r"(error|fail|FAIL|panic|--- FAIL|undefined:|##\\[error\\])", ln)]
        chunks.append(f"Workflow '{r.get('name')}':\n" + ("\n".join(errs) if errs else text or "(sin log disponible)"))
    return redact(tail("\n\n".join(chunks), cfg.log_chars))



def vigilar_ci(cfg: Config, state: dict, dry_run: bool) -> None:
    """Revisa el CI de los PRs que abrio el agente. Si esta en rojo, le pide a Aider
    que lo arregle (hasta MAX_CI_ATTEMPTS veces) y vuelve a pushear. Si sigue en rojo
    despues de eso, pasa el PR a borrador: sigue visible para revisar, pero avisa que no esta listo."""
    watching = state.get("watching") or []
    if not watching:
        return
    still = []
    for w in watching:
        pr = w.get("pr")
        try:
            info = gh_json(["pr", "view", str(pr), "-R", cfg.repo, "--json", "state,headRefOid"]) or {}
        except AgentError as e:
            log(cfg, f"no pude leer el PR #{pr}: {e.reason}")
            still.append(w)
            continue
        if info.get("state") != "OPEN":
            log(cfg, f"paso 6/6 vigilar_ci: el PR #{pr} ya no esta abierto ({info.get('state')}); dejo de vigilarlo")
            continue
        sha = info.get("headRefOid") or w.get("sha")
        status, failed = ci_state(cfg, sha)
        if status in ("pending", "none"):
            log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} con CI {status}, lo miro en la proxima vuelta")
            still.append(w)
            continue
        if status == "success":
            log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} con CI en verde. Queda para que lo revise Tito")
            marcar_ci_en_checkpoint(cfg, int(w["issue"]), "success", dry_run)
            continue
        # CI en rojo
        attempts = int(w.get("ci_attempts", 0))
        if attempts >= cfg.max_ci_attempts:
            log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} sigue en rojo despues de {attempts} intento(s); "
                     f"lo paso a borrador y lo dejo para revision humana")
            if not w.get("gave_up_comment") and not dry_run:
                gh_ok(cfg, ["pr", "ready", str(pr), "-R", cfg.repo, "--undo"], f"pasar el PR #{pr} a borrador")
                comment_pr(
                    cfg, int(pr),
                    f"🤖 El agente local intento arreglar el CI {attempts} vez/veces y sigue en rojo. "
                    f"Pase el PR a borrador. Queda para revision humana.",
                    dry_run=False,
                )
                set_labels(cfg, int(w["issue"]), [LABEL_FAIL, LABEL_PR], [LABEL_DOING], dry_run)
                w["gave_up_comment"] = True
            marcar_ci_en_checkpoint(cfg, int(w["issue"]), "failure", dry_run)
            continue
        log(cfg, f"paso 6/6 vigilar_ci: PR #{pr} con CI en rojo; intento arreglarlo ({attempts + 1}/{cfg.max_ci_attempts})")
        w["ci_attempts"] = attempts + 1
        try:
            arreglar_ci(cfg, w, failed, dry_run)
            still.append(w)
        except AgentError as e:
            log(cfg, f"no pude arreglar el CI del PR #{pr}: {e.reason}")
            still.append(w)
    state["watching"] = still


def arreglar_ci(cfg: Config, w: dict, failed: list[dict], dry_run: bool) -> None:
    branch = w["branch"]
    assert_agent_branch(branch)
    deadline = Deadline(cfg.issue_timeout_min)
    # El arreglo de CI tambien trabaja en la carpeta propia del issue de ese PR.
    from . import candado
    candado.usar_carpeta_del_issue(cfg, int(w["issue"]))
    ensure_clone(cfg)
    git(cfg, "fetch", "--prune", "origin", timeout=600)
    git(cfg, "checkout", "--force", "-B", branch, f"origin/{branch}")
    log_text = failed_log(cfg, failed)
    issue = {"number": w["issue"], "title": f"arreglar CI del PR #{w.get('pr')}"}
    fix_files = archivos_para_fix(cfg, log_text)
    msg = (f"The CI of pull request #{w.get('pr')} (branch {branch}) failed. "
           "Fix the problem directly in the repository files so the CI passes (`go vet ./...`, `go test ./...`, build and smoke test). "
           "The relevant files are already added to the chat; edit them directly instead of asking to add files.\n\n"
           + (f"Files added to chat: {', '.join(fix_files)}\n\n" if fix_files else "")
           + f"Failing CI log:\n```\n{log_text}\n```")
    aider.implementar(cfg, issue, msg, deadline, f"ci-fix-{w['ci_attempts']}", files=fix_files)
    ok, out = verificacion.verificar(cfg, deadline)
    commit_cambios(cfg, branch, f"fix: arreglar CI del PR #{w.get('pr')} (agente local)")
    if commits_ahead(cfg) == 0:
        return
    # r13.4: tampoco subimos un arreglo de CI que no pasa la puerta antes del push.
    from . import ajustes_r134
    if ok:
        ok, out = ajustes_r134.verificar_antes_de_push(cfg, deadline)
    if not ok:
        log(cfg, f"el arreglo del CI del PR #{w.get('pr')} no pasa la verificacion local; NO lo pusheo")
        return
    push_rama(cfg, branch, dry_run)
    w["sha"] = git(cfg, "rev-parse", "HEAD").stdout.strip()


def check_gh_auth(cfg: Config) -> None:
    if not env("GH_TOKEN") and not env("GITHUB_TOKEN"):
        log(cfg, "aviso: GH_TOKEN no esta definido; gh y git solo funcionan si ya hay sesion")




def buscar_prs_anteriores_del_issue(cfg: Config, issue_number: int, branch: str) -> list[dict]:
    """PRs abiertos del agente para el MISMO issue pero desde OTRA rama agente/<n>-*.

    Caso real: #284 y #287 eran dos PRs del issue #195 desde ramas distintas, y #284 seguia
    contando para el tope de 5 PRs abiertos aunque ya estaba reemplazado. Solo miramos ramas
    `agente/<n>-`: nunca tocamos PRs de otras personas ni de otros issues."""
    prs = gh_json(["pr", "list", "-R", cfg.repo, "--state", "open", "--limit", "200",
                   "--json", "number,url,headRefName,isDraft"]) or []
    patron = re.compile(rf"^agente/{int(issue_number)}-")
    anteriores = []
    for pr in prs:
        head = pr.get("headRefName") or ""
        if patron.match(head) and head != branch:
            anteriores.append({"number": int(pr["number"]), "url": pr.get("url") or "", "branch": head})
    return sorted(anteriores, key=lambda p: p["number"])


def cerrar_prs_reemplazados(cfg: Config, anteriores: list[dict], nuevo_pr: dict | None,
                            issue_number: int, dry_run: bool) -> list[int]:
    """Cierra los PRs anteriores del mismo issue SIN comentar (regla del equipo: sin comentarios).

    `gh pr close` sin `--comment` no publica nada. No borramos la rama remota: cerrar alcanza
    para liberar el lugar en el tope de PRs y deja el trabajo viejo disponible por si hace falta.
    En dry-run solo contamos que habria cerrado."""
    cerrados: list[int] = []
    reemplazo = f"#{nuevo_pr['number']}" if nuevo_pr and nuevo_pr.get("number") else "el PR nuevo"
    for pr in anteriores:
        num = pr["number"]
        if dry_run:
            log(cfg, f"[dry-run] cerraria el PR #{num} ({pr['branch']}), reemplazado por {reemplazo} del issue #{issue_number}, sin comentario")
            cerrados.append(num)
            continue
        if gh_ok(cfg, ["pr", "close", str(num), "-R", cfg.repo], f"cerrar el PR reemplazado #{num}"):
            log(cfg, f"cerre el PR #{num} ({pr['branch']}): lo reemplaza {reemplazo} del issue #{issue_number} (sin comentario)")
            cerrados.append(num)
        else:
            log(cfg, f"aviso: no pude cerrar el PR reemplazado #{num}; sigue abierto y cuenta para el tope")
    return cerrados
