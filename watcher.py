#!/usr/bin/env python3
"""guachiman9 PR watcher.

Vigila los PRs de un repo de GitHub con `gh`, detecta cambios contra
state.json y, solo cuando hay algo accionable, avisa por webhook.
Solo usa la biblioteca estandar de Python.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

# statusCheckRollup pide permiso "Checks", que muchos tokens fine-grained no tienen.
# Si falla, se pide sin ese campo y el CI se lee desde la API de Actions.
PR_FIELDS_BASE = (
    "number,title,state,mergeable,mergeStateStatus,reviewDecision,"
    "latestReviews,comments,reviews,updatedAt,mergedAt,closedAt,isDraft,url,headRefOid,"
    # headRefName: saber si el PR viene del agente (rama agente/<n>-<slug>).
    # body y changedFiles: solo se usan en el aviso de revision de PRs del agente.
    "headRefName,body,changedFiles"
)
PR_FIELDS = PR_FIELDS_BASE.replace("reviewDecision,", "reviewDecision,statusCheckRollup,", 1)

FAIL_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
OK_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}

# Tipos de evento que despiertan al bot (webhook). El resto solo se registra.
ACTIONABLE_TYPES = {"ci_red", "changes_requested", "conflict", "ready_to_merge", "agent_pr_review"}

# El agente de issues abre sus PRs desde ramas agente/<n>-<slug>.
AGENT_BRANCH_PREFIX = "agente/"
# Clave de state.json donde guardamos, por PR del agente, los SHA que ya avisamos para revision.
AGENT_NOTIFIED_KEY = "agent_review_notified"
# Al actualizar, un PR del agente tocado hace menos de estas horas si recibe su aviso;
# los mas viejos se dan por vistos para no inundar al revisor con PRs que ya conoce.
AGENT_SEED_RECENT_HOURS = 2
# Para los PRs del agente, agent_pr_review reemplaza estos avisos: decide el revisor.
AGENT_REPLACED_TYPES = {"ci_red", "ci_green", "ready_to_merge"}
MOTIVO_MAX_CHARS = 200
MOTIVOS_MAX = 10


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class Config:
    def __init__(self) -> None:
        self.repo = env("REPO", "los-lloroncitos/guachiman9")
        self.webhook_url = env("WEBHOOK_URL")
        self.webhook_secret = env("WEBHOOK_SECRET")
        self.webhook_secret_file = env("WEBHOOK_SECRET_FILE", os.path.join(env("DATA_DIR", "/data"), ".webhook_secret"))
        self.llm_base_url = env("LLM_BASE_URL", "http://host.docker.internal:12434/engines/v1").rstrip("/")
        self.llm_model = env("LLM_MODEL", "ai/qwen3.5:9b")
        self.llm_enabled = env("LLM_ENABLED", "true").lower() not in ("0", "false", "no")
        self.llm_timeout = int(env("LLM_TIMEOUT", "120") or 120)
        self.poll_minutes = float(env("POLL_MINUTES", "15") or 15)
        self.active_hours = env("ACTIVE_HOURS", "09-24")
        self.tz_name = env("TZ_NAME", "America/Argentina/Buenos_Aires")
        self.data_dir = env("DATA_DIR", "/data")
        self.merged_limit = int(env("MERGED_LIMIT", "20") or 20)
        self.log_chars = int(env("CI_LOG_CHARS", "4000") or 4000)
        self.notify_baseline = env("NOTIFY_BASELINE", "false").lower() in ("1", "true", "yes")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)

    @property
    def state_path(self) -> str:
        return os.path.join(self.data_dir, "state.json")

    @property
    def events_path(self) -> str:
        return os.path.join(self.data_dir, "events.jsonl")


def now_local(cfg: Config) -> dt.datetime:
    return dt.datetime.now(cfg.tz)


def log(cfg: Config, msg: str) -> None:
    print(f"[{now_local(cfg).strftime('%Y-%m-%d %H:%M:%S %Z')}] {msg}", flush=True)


# ---------------------------------------------------------------- GitHub (gh)

def gh_json(args: list[str], timeout: int = 90):
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}... fallo: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout or "null")


def gh_text(args: list[str], timeout: int = 90) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        return ""
    return proc.stdout


_CI_SOURCE = {"mode": "rollup"}  # "rollup" o "actions"


def _list_prs(cfg: Config, state: str, limit: int) -> list[dict]:
    if _CI_SOURCE["mode"] == "rollup":
        try:
            return gh_json(["pr", "list", "-R", cfg.repo, "--state", state, "--limit", str(limit), "--json", PR_FIELDS]) or []
        except RuntimeError as e:
            if "statusCheckRollup" not in str(e) and "not accessible" not in str(e):
                raise
            _CI_SOURCE["mode"] = "actions"
    return gh_json(["pr", "list", "-R", cfg.repo, "--state", state, "--limit", str(limit), "--json", PR_FIELDS_BASE]) or []


def actions_rollup(cfg: Config, sha: str) -> list[dict]:
    """Ultimo run de cada workflow para ese commit, con forma de statusCheckRollup."""
    try:
        data = gh_json(["api", f"repos/{cfg.repo}/actions/runs?head_sha={sha}&per_page=50"]) or {}
    except Exception as e:
        log(cfg, f"no pude leer Actions para {sha[:7]}: {e}")
        return []
    latest: dict[str, dict] = {}
    for run in data.get("workflow_runs") or []:
        key = str(run.get("workflow_id") or run.get("name"))
        prev = latest.get(key)
        if prev is None or (run.get("created_at") or "", run.get("run_attempt") or 0) > (prev.get("created_at") or "", prev.get("run_attempt") or 0):
            latest[key] = run
    return [
        {
            "__typename": "CheckRun",
            "name": run.get("name"),
            "status": (run.get("status") or "").upper(),
            "conclusion": (run.get("conclusion") or "").upper(),
            "detailsUrl": f"https://github.com/{cfg.repo}/actions/runs/{run.get('id')}",
        }
        for run in latest.values()
    ]


def attach_ci(cfg: Config, pr: dict) -> dict:
    if "statusCheckRollup" not in pr and pr.get("headRefOid"):
        pr["statusCheckRollup"] = actions_rollup(cfg, pr["headRefOid"])
    return pr


def fetch_snapshot(cfg: Config) -> dict[str, dict]:
    prs: dict[str, dict] = {}
    open_prs = _list_prs(cfg, "open", 100)
    merged = _list_prs(cfg, "merged", cfg.merged_limit)
    for pr in merged + open_prs:
        # CI solo importa para PRs abiertos; para mergeados no gastamos llamadas.
        if pr.get("state") == "OPEN" or "statusCheckRollup" in pr:
            attach_ci(cfg, pr)
        prs[str(pr["number"])] = pr
    return prs


def fetch_inline_comments(cfg: Config, number: int) -> list[dict]:
    try:
        data = gh_json(["api", f"repos/{cfg.repo}/pulls/{number}/comments?per_page=100"]) or []
    except Exception:
        return []
    return [
        {
            "id": f"inline-{c.get('id')}",
            "author": (c.get("user") or {}).get("login", "?"),
            "createdAt": c.get("created_at"),
            "path": c.get("path"),
            "body": c.get("body") or "",
        }
        for c in data
    ]


def fetch_ci_failure_log(cfg: Config, pr: dict) -> str:
    run_ids: list[str] = []
    for chk in pr.get("statusCheckRollup") or []:
        if check_result(chk) != "failure":
            continue
        m = re.search(r"/actions/runs/(\d+)", chk.get("detailsUrl") or "")
        if m and m.group(1) not in run_ids:
            run_ids.append(m.group(1))
    chunks = []
    for rid in run_ids[:2]:
        out = gh_text(["run", "view", rid, "-R", cfg.repo, "--log-failed"])
        if not out:
            # Logs vencidos o check externo: al menos los pasos que fallaron.
            try:
                info = gh_json(["run", "view", rid, "-R", cfg.repo, "--json", "jobs"])
                for job in (info or {}).get("jobs") or []:
                    if job.get("conclusion") == "failure":
                        steps = [s["name"] for s in job.get("steps") or [] if s.get("conclusion") == "failure"]
                        chunks.append(f"Job '{job.get('name')}' fallo en pasos: {', '.join(steps) or '?'}")
            except Exception:
                pass
            continue
        lines = [ln for ln in out.splitlines() if re.search(r"(error|fail|FAIL|panic|--- FAIL|Error:|undefined:)", ln)]
        text = "\n".join(lines) if lines else out
        chunks.append(text)
    # Anotaciones de los checks fallidos (siguen disponibles aunque el log haya vencido)
    sha = pr.get("headRefOid")
    if sha:
        try:
            runs = gh_json(["api", f"repos/{cfg.repo}/commits/{sha}/check-runs?per_page=100"]) or {}
            for cr in runs.get("check_runs") or []:
                if (cr.get("conclusion") or "").upper() not in FAIL_CONCLUSIONS:
                    continue
                out = cr.get("output") or {}
                head = " - ".join(x for x in (out.get("title"), out.get("summary")) if x)
                if head:
                    chunks.append(f"Check '{cr.get('name')}': {head[:800]}")
                try:
                    anns = gh_json(["api", f"repos/{cfg.repo}/check-runs/{cr['id']}/annotations?per_page=30"]) or []
                except Exception:
                    anns = []
                for a in anns:
                    if a.get("annotation_level") in ("failure", "warning"):
                        chunks.append(f"{a.get('path')}:{a.get('start_line')}: {a.get('message')}")
        except Exception:
            pass
    if not chunks:
        chunks.append("Checks fallidos: " + ", ".join(c.get("name") or c.get("context") or "?" for c in pr.get("statusCheckRollup") or [] if check_result(c) == "failure"))
    joined = "\n".join(chunks)
    # gh antepone "job\tstep\t" a cada linea; lo dejamos, es corto.
    return joined[-cfg.log_chars:]


# ---------------------------------------------------------------- Normalizacion

def check_result(chk: dict) -> str:
    if chk.get("__typename") == "StatusContext":
        st = (chk.get("state") or "").upper()
        if st in ("SUCCESS",):
            return "success"
        if st in ("FAILURE", "ERROR"):
            return "failure"
        return "pending"
    status = (chk.get("status") or "").upper()
    concl = (chk.get("conclusion") or "").upper()
    if status and status != "COMPLETED":
        return "pending"
    if concl in FAIL_CONCLUSIONS:
        return "failure"
    if concl in OK_CONCLUSIONS:
        return "success"
    return "pending" if not concl else "success"


def ci_status(pr: dict) -> str:
    checks = pr.get("statusCheckRollup") or []
    if not checks:
        return "none"
    results = [check_result(c) for c in checks]
    if "failure" in results:
        return "failure"
    if "pending" in results:
        return "pending"
    return "success"


def collect_comments(cfg: Config, pr: dict, with_inline: bool) -> list[dict]:
    items = []
    for c in pr.get("comments") or []:
        items.append({
            "id": f"c-{c.get('id') or c.get('url') or (c.get('createdAt', '') + (c.get('author') or {}).get('login', ''))}",
            "author": (c.get("author") or {}).get("login", "?"),
            "createdAt": c.get("createdAt"),
            "body": c.get("body") or "",
        })
    for r in pr.get("reviews") or []:
        body = (r.get("body") or "").strip()
        if not body:
            continue
        items.append({
            "id": f"r-{r.get('id') or (r.get('submittedAt', '') + (r.get('author') or {}).get('login', ''))}",
            "author": (r.get("author") or {}).get("login", "?"),
            "createdAt": r.get("submittedAt"),
            "state": r.get("state"),
            "body": body,
        })
    if with_inline and pr.get("state") == "OPEN":
        items.extend(fetch_inline_comments(cfg, pr["number"]))
    return items


def summarize_pr(cfg: Config, pr: dict, with_inline: bool = True) -> dict:
    comments = collect_comments(cfg, pr, with_inline)
    return {
        "number": pr["number"],
        "title": pr.get("title", ""),
        "url": pr.get("url", ""),
        "state": pr.get("state"),
        "isDraft": bool(pr.get("isDraft")),
        "mergeable": pr.get("mergeable"),
        "reviewDecision": pr.get("reviewDecision") or "",
        "ci": ci_status(pr),
        "failed_checks": [c.get("name") or c.get("context") for c in pr.get("statusCheckRollup") or [] if check_result(c) == "failure"],
        "headRefOid": pr.get("headRefOid"),
        "headRefName": pr.get("headRefName") or "",
        "changedFiles": pr.get("changedFiles"),
        "comment_ids": sorted(i["id"] for i in comments),
        "updatedAt": pr.get("updatedAt"),
        "_comments": comments,
        "_raw": pr,
        "_body": pr.get("body") or "",
    }


def is_ready(s: dict) -> bool:
    return (
        s["state"] == "OPEN"
        and not s["isDraft"]
        and s["reviewDecision"] in ("APPROVED", "")  # "" = sin review (los PRs salen de la cuenta de Samuel)
        and s["mergeable"] == "MERGEABLE"
        and s["ci"] in ("success", "none")
    )


# ---------------------------------------------------------------- Estado

def load_state(cfg: Config) -> dict | None:
    try:
        with open(cfg.state_path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        log(cfg, "state.json corrupto; se toma como primera ejecucion")
        return None


def save_state(cfg: Config, snapshot: dict[str, dict], extra: dict | None = None) -> None:
    clean = {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in snapshot.items()}
    tmp = cfg.state_path + ".tmp"
    data = {"savedAt": dt.datetime.now(dt.timezone.utc).isoformat(), "prs": clean, **(extra or {})}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, cfg.state_path)


# ---------------------------------------------------------------- Diff

def diff_pr(prev: dict | None, cur: dict) -> list[dict]:
    events: list[dict] = []
    # head_ref va en todos los eventos: quien recibe el aviso sabe si el PR es del agente.
    base = {"pr": cur["number"], "title": cur["title"], "url": cur["url"], "head_ref": cur.get("headRefName") or ""}

    def add(kind: str, detail: str, **extra) -> None:
        events.append({**base, "type": kind, "detail": detail, **extra})

    if prev is None:
        if cur["state"] == "OPEN":
            add("pr_opened", "PR nuevo abierto")
            if cur["ci"] == "failure":
                add("ci_red", f"CI en rojo: {', '.join(cur['failed_checks'])}")
            if cur["reviewDecision"] == "CHANGES_REQUESTED":
                add("changes_requested", "Hay cambios pedidos")
            if cur["mergeable"] == "CONFLICTING":
                add("conflict", "Tiene conflictos con la rama base")
            if is_ready(cur):
                add("ready_to_merge", "CI ok y sin conflictos")
            if cur["_comments"]:
                add("review_comments", f"{len(cur['_comments'])} comentario(s)", comment_ids=cur["comment_ids"])
        elif cur["state"] == "MERGED":
            add("merged", "PR mergeado (abierto y mergeado entre dos revisiones)")
        return events

    if prev.get("state") != "MERGED" and cur["state"] == "MERGED":
        add("merged", "PR mergeado")
        return events
    if cur["state"] != "OPEN":
        if prev.get("state") == "OPEN" and cur["state"] == "CLOSED":
            add("closed", "PR cerrado sin merge")
        return events

    if prev.get("ci") != "failure" and cur["ci"] == "failure":
        add("ci_red", f"CI paso a rojo: {', '.join(cur['failed_checks'])}")
    elif prev.get("ci") in ("failure", "pending") and cur["ci"] == "success" and prev.get("ci") != cur["ci"]:
        if prev.get("ci") == "failure" or prev.get("headRefOid") == cur.get("headRefOid"):
            add("ci_green", "CI paso a verde")

    if prev.get("reviewDecision") != "CHANGES_REQUESTED" and cur["reviewDecision"] == "CHANGES_REQUESTED":
        add("changes_requested", "Un revisor pidio cambios")

    if prev.get("mergeable") != "CONFLICTING" and cur["mergeable"] == "CONFLICTING":
        add("conflict", "Aparecio un conflicto con la rama base")

    if not is_ready(prev_as_summary(prev)) and is_ready(cur):
        add("ready_to_merge", "CI ok y sin conflictos: listo para mergear")

    new_ids = sorted(set(cur["comment_ids"]) - set(prev.get("comment_ids") or []))
    if new_ids and any(e["type"] == "changes_requested" for e in events):
        # El texto de la review que pide cambios ya se resume en changes_requested.
        for e in events:
            if e["type"] == "changes_requested":
                e["comment_ids"] = new_ids
        new_ids = []
    if new_ids:
        add("review_comments", f"{len(new_ids)} comentario(s) nuevo(s)", comment_ids=new_ids)
    return events


def prev_as_summary(prev: dict) -> dict:
    return {
        "state": prev.get("state"),
        "isDraft": bool(prev.get("isDraft")),
        "reviewDecision": prev.get("reviewDecision") or "",
        "mergeable": prev.get("mergeable"),
        "ci": prev.get("ci"),
    }


# ---------------------------------------------------------------- PRs del agente

def is_agent_pr(s: dict) -> bool:
    return (s.get("headRefName") or "").startswith(AGENT_BRANCH_PREFIX)


def parse_issue_number(body: str, head_ref: str) -> int | None:
    """Issue que resuelve el PR: primero 'Closes #n' del cuerpo; si no esta, el numero de la rama agente/<n>-..."""
    m = re.search(r"\b(?:closes|fixes|resolves)\s*:?\s+#?(\d+)", body or "", flags=re.I)
    if not m:
        m = re.match(rf"{re.escape(AGENT_BRANCH_PREFIX)}(\d+)(?:-|$)", head_ref or "")
    return int(m.group(1)) if m else None


def incomplete_reasons(body: str) -> list[str]:
    """Vinetas bajo 'Trabajo incompleto' del cuerpo (solo en PRs borrador del agente).

    Se corta en el siguiente titulo '## ' o en '<details>' (ahi empieza el log de la falla,
    cuyas lineas no son motivos). Las vinetas de los logs del agente tampoco cuentan.
    """
    lines = (body or "").splitlines()
    start = next((i for i, ln in enumerate(lines) if "trabajo incompleto" in ln.lower()
                  and (ln.lstrip().startswith("#") or ln.lstrip().startswith("**"))), None)
    if start is None:
        return []
    reasons: list[str] = []
    in_code = False
    for ln in lines[start + 1:]:
        st = ln.strip()
        if st.startswith("\x60\x60\x60"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if st.startswith("## ") or st.startswith("<details"):
            break
        if st.lower().startswith("logs del agente"):
            break
        m = re.match(r"[-*]\s+(.*)", st)
        if m:
            text = m.group(1).strip()
            if len(text) > MOTIVO_MAX_CHARS:
                text = text[:MOTIVO_MAX_CHARS - 1].rstrip() + "…"
            reasons.append(text)
    return reasons[:MOTIVOS_MAX]


def ci_finished(ci: str) -> bool:
    # "none" = GitHub todavia no creo checks para ese commit (o el token no los ve): esperamos,
    # porque si avisaramos ahora el SHA quedaria marcado y nunca llegaria el aviso con el CI real.
    return ci in ("success", "failure")


def ci_label(cur: dict) -> str:
    if cur["ci"] == "failure":
        failed = [c for c in cur.get("failed_checks") or [] if c]
        return "rojo" + (": " + ", ".join(failed) if failed else "")
    return "verde"


def agent_review_event(cur: dict) -> dict:
    head_ref = cur.get("headRefName") or ""
    sha = (cur.get("headRefOid") or "")[:7]
    ci = ci_label(cur)
    draft = " (borrador)" if cur["isDraft"] else ""
    return {
        "pr": cur["number"], "title": cur["title"], "url": cur["url"], "head_ref": head_ref,
        "type": "agent_pr_review",
        "detail": f"PR del agente{draft} con codigo nuevo ({sha}) y CI terminado en {ci}: pedir revision",
        "head_sha": sha,
        "is_draft": cur["isDraft"],
        "ci": ci,
        "issue": parse_issue_number(cur.get("_body", ""), head_ref),
        "motivos_incompletos": incomplete_reasons(cur.get("_body", "")),
        "files_changed": cur.get("changedFiles"),
    }


def parse_gh_time(value: str | None) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def seed_agent_notified(cfg: Config, current: dict[str, dict], now: dt.datetime | None = None) -> dict[str, list[str]]:
    """Primera vuelta despues de actualizar: marcar como vistos los SHA actuales de los PRs del agente.

    Excepcion: PRs del agente abiertos y tocados en las ultimas AGENT_SEED_RECENT_HOURS horas,
    que quedan sin marcar para que reciban su aviso (uno solo) cuando termine su CI.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    notified: dict[str, list[str]] = {}
    recientes = []
    for num, cur in current.items():
        if not is_agent_pr(cur) or not cur.get("headRefOid"):
            continue
        upd = parse_gh_time(cur.get("updatedAt"))
        if cur["state"] == "OPEN" and upd is not None and now - upd <= dt.timedelta(hours=AGENT_SEED_RECENT_HOURS):
            recientes.append(num)
            continue
        notified[num] = [cur["headRefOid"]]
    log(cfg, f"actualizacion: aviso de revision de PRs del agente; marco como vistos {len(notified)} PR(s) del agente"
             + (f"; recientes (menos de {AGENT_SEED_RECENT_HOURS} h), se avisaran: "
                + ", ".join("#" + n for n in recientes) if recientes else ""))
    return notified


def collect_agent_reviews(cfg: Config, current: dict[str, dict], notified: dict[str, list[str]]) -> list[dict]:
    """Un agent_pr_review por cada SHA nuevo de un PR abierto del agente, cuando su CI termino."""
    events = []
    for num, cur in current.items():
        if cur["state"] != "OPEN" or not is_agent_pr(cur):
            continue
        sha = cur.get("headRefOid") or ""
        if not sha or sha in notified.get(num, []):
            continue
        if not ci_finished(cur["ci"]):
            log(cfg, f"PR del agente #{num} ({sha[:7]}): CI {cur['ci']}, espero a que termine para pedir revision")
            continue
        events.append(agent_review_event(cur))
        notified.setdefault(num, []).append(sha)
        log(cfg, f"PR del agente #{num}: codigo nuevo {sha[:7]} con CI terminado ({ci_label(cur)}); pido revision")
    return events


def drop_replaced_for_agent(cfg: Config, events: list[dict], current: dict[str, dict]) -> list[dict]:
    """Saca ci_red, ci_green y ready_to_merge de los PRs del agente: agent_pr_review los reemplaza."""
    kept = []
    for ev in events:
        cur = current.get(str(ev["pr"]))
        if cur is not None and is_agent_pr(cur) and ev["type"] in AGENT_REPLACED_TYPES:
            log(cfg, f"PR del agente #{ev['pr']}: omito {ev['type']} (lo reemplaza el aviso de revision agent_pr_review)")
            continue
        kept.append(ev)
    return kept


# ---------------------------------------------------------------- LLM

SYSTEM_PROMPT = (
    "Sos un asistente que resume eventos de pull requests de un juego en Go. "
    "Respondé SOLO con un JSON valido, sin markdown, con esta forma: "
    '{"resumen": "2 o 3 lineas en espanol", "clasificacion": "bloqueante|menor|informativo"}. '
    "bloqueante = hay que corregir algo antes de mergear; menor = detalle opcional; "
    "informativo = no requiere accion."
)


def _strip_thinking(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"^.*?</think>", "", text, flags=re.S)
    return text.strip()


def parse_llm_json(text: str) -> tuple[str, str] | None:
    text = _strip_thinking(text)
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            resumen = str(obj.get("resumen") or obj.get("summary") or "").strip()
            clas = str(obj.get("clasificacion") or obj.get("classification") or "").strip().lower()
            if clas not in ("bloqueante", "menor", "informativo"):
                clas = ""
            if resumen:
                return resumen, clas
        except json.JSONDecodeError:
            pass
    return (text[:400], "") if text else None


def llm_chat(cfg: Config, user_prompt: str) -> str | None:
    if not cfg.llm_enabled:
        return None
    url = cfg.llm_base_url + "/chat/completions"
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_prompt}]
    variants = [
        {"reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}},
        {"reasoning_effort": "none"},
        {},
    ]
    headers = {"Content-Type": "application/json"}
    key = env("LLM_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    for extra in variants:
        payload = {"model": cfg.llm_model, "messages": messages, "temperature": 0.2, "max_tokens": 400, "stream": False, **extra}
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=cfg.llm_timeout) as resp:
                data = json.loads(resp.read().decode())
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            return msg.get("content") or ""
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and extra:
                continue  # parametro no soportado: reintentar sin el
            log(cfg, f"LLM respondio HTTP {e.code}; uso resumen crudo")
            return None
        except Exception as e:  # conexion rechazada, timeout, DNS
            log(cfg, f"LLM no disponible ({type(e).__name__}); uso resumen crudo")
            return None
    return None


def enrich_with_llm(cfg: Config, ev: dict, cur: dict | None) -> None:
    """Agrega summary/classification. Si el LLM falla, deja un resumen crudo."""
    context = ""
    if ev["type"] == "ci_red" and cur is not None:
        context = fetch_ci_failure_log(cfg, cur["_raw"])
        ev["raw_excerpt"] = context[-1500:]
    elif ev["type"] in ("review_comments", "changes_requested") and cur is not None:
        ids = set(ev.get("comment_ids") or [])
        sel = [c for c in cur["_comments"] if not ids or c["id"] in ids]
        if ev["type"] == "changes_requested" and not sel:
            sel = cur["_comments"][-3:]
        context = "\n\n".join(f"@{c['author']}: {c['body'][:1200]}" for c in sel[-6:])
        ev["raw_excerpt"] = context[:1500]

    default_class = {
        "ci_red": "bloqueante", "changes_requested": "bloqueante", "conflict": "bloqueante",
        "ready_to_merge": "informativo", "merged": "informativo", "ci_green": "informativo",
    }.get(ev["type"], "menor")

    raw_summary = ev["detail"] + (": " + context.strip().replace("\n", " ")[:300] if context.strip() else "")
    ev["summary"] = raw_summary
    ev["classification"] = default_class
    ev["llm"] = False

    if ev["type"] not in ("ci_red", "review_comments", "changes_requested") or not context.strip():
        return
    prompt = (
        f"PR #{ev['pr']}: {ev['title']}\nEvento: {ev['type']} ({ev['detail']})\n\n"
        f"Contenido:\n{context[:cfg.log_chars]}\n\nResumi en 2-3 lineas en espanol que pasa y que habria que hacer."
    )
    out = llm_chat(cfg, prompt)
    if out is None:
        return
    parsed = parse_llm_json(out)
    if not parsed:
        return
    resumen, clas = parsed
    ev["summary"] = resumen
    if clas:
        ev["classification"] = clas
    ev["llm"] = True


# ---------------------------------------------------------------- Salida

def append_events(cfg: Config, events: list[dict]) -> None:
    with open(cfg.events_path, "a", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def load_webhook_secret(cfg: Config) -> str:
    """WEBHOOK_SECRET, o si esta vacio el contenido de WEBHOOK_SECRET_FILE. Nunca se loguea."""
    if cfg.webhook_secret:
        return cfg.webhook_secret
    try:
        with open(cfg.webhook_secret_file, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def sign_body(secret: str, body: bytes, ts: int | None = None) -> str:
    """Firma estilo Stripe: t=<unix>,v1=<hex HMAC-SHA256("<t>.<body>")>."""
    t = int(time.time()) if ts is None else int(ts)
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def post_webhook(cfg: Config, payload: dict) -> int | None:
    """POST firmado. Devuelve el status HTTP, o None si fallo la conexion."""
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "guachiman9-watcher"}
    secret = load_webhook_secret(cfg)
    if secret:
        headers["X-Watcher-Signature"] = sign_body(secret, body)
    elif cfg.webhook_url:
        log(cfg, "aviso: no hay secreto de webhook (WEBHOOK_SECRET / WEBHOOK_SECRET_FILE); se envia sin firma")
    req = urllib.request.Request(cfg.webhook_url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        log(cfg, f"webhook respondio HTTP {e.code}")
        return e.code
    except Exception as e:
        log(cfg, f"webhook fallo: {type(e).__name__}")
        return None


def send_webhook(cfg: Config, events: list[dict]) -> bool:
    status = post_webhook(cfg, {"events": events})
    ok = status is not None and 200 <= status < 300
    if ok:
        log(cfg, f"webhook enviado: {len(events)} evento(s), HTTP {status}")
    else:
        log(cfg, f"webhook NO entregado ({len(events)} evento(s))")
    return ok


def test_webhook(cfg: Config) -> int:
    if not cfg.webhook_url:
        log(cfg, "WEBHOOK_URL vacio: no hay nada que probar")
        return 1
    log(cfg, f"secreto de firma: {'presente' if load_webhook_secret(cfg) else 'AUSENTE'}")
    status = post_webhook(cfg, {"events": [], "test": True})
    log(cfg, f"POST de prueba -> HTTP {status}")
    return 0 if status is not None and 200 <= status < 300 else 1


# ---------------------------------------------------------------- Ciclo

def run_cycle(cfg: Config, dry_run: bool = False) -> list[dict]:
    os.makedirs(cfg.data_dir, exist_ok=True)
    state = load_state(cfg)
    prev_prs: dict[str, dict] = (state or {}).get("prs", {})
    fetched = fetch_snapshot(cfg)

    # PRs que estaban abiertos y ya no aparecen (mergeados hace rato o cerrados)
    for num, prev in prev_prs.items():
        if num not in fetched and prev.get("state") == "OPEN":
            try:
                fields = PR_FIELDS if _CI_SOURCE["mode"] == "rollup" else PR_FIELDS_BASE
                try:
                    fetched[num] = gh_json(["pr", "view", num, "-R", cfg.repo, "--json", fields])
                except RuntimeError:
                    fetched[num] = gh_json(["pr", "view", num, "-R", cfg.repo, "--json", PR_FIELDS_BASE])
                attach_ci(cfg, fetched[num])
            except Exception:
                pass

    current = {num: summarize_pr(cfg, pr) for num, pr in fetched.items()}

    if state is None and not cfg.notify_baseline:
        # Instalacion nueva: los PRs del agente que ya existen se dan por vistos.
        seen = {num: [c["headRefOid"]] for num, c in current.items() if is_agent_pr(c) and c.get("headRefOid")}
        save_state(cfg, current, {AGENT_NOTIFIED_KEY: seen})
        log(cfg, f"primera ejecucion: estado inicial guardado ({len(current)} PRs), sin avisos")
        return []

    # Estado guardado por una version anterior (sin la clave): primera vuelta despues de actualizar.
    upgrading = state is not None and AGENT_NOTIFIED_KEY not in state
    if upgrading:
        notified = seed_agent_notified(cfg, current)
    elif state is None:
        # NOTIFY_BASELINE=true en una instalacion nueva: igual no pedimos revision de PRs viejos del agente.
        notified = {num: [c["headRefOid"]] for num, c in current.items() if is_agent_pr(c) and c.get("headRefOid")}
    else:
        notified = {k: list(v) for k, v in (state.get(AGENT_NOTIFIED_KEY) or {}).items()}
    extra = lambda: {AGENT_NOTIFIED_KEY: notified}

    # Atajo: si updatedAt no cambio en ningun PR, no hay nada nuevo.
    if state is not None:
        unchanged = all(n in prev_prs for n in current)
        if unchanged and all(prev_prs.get(n, {}).get("updatedAt") == c["updatedAt"] for n, c in current.items()):
            # mergeable puede cambiar sin tocar updatedAt (p.ej. la base avanzo): lo revisamos igual abajo solo si difiere
            if all(prev_prs.get(n, {}).get("mergeable") == c["mergeable"] for n, c in current.items()) and \
                    all(prev_prs.get(n, {}).get("ci") == c["ci"] for n, c in current.items()):
                # Aunque nada cambio, puede quedar un SHA del agente sin avisar (p. ej. uno reciente
                # que estaba con el CI pendiente en la vuelta de actualizacion).
                pending_agent = any(
                    c["state"] == "OPEN" and is_agent_pr(c) and c.get("headRefOid")
                    and c["headRefOid"] not in notified.get(n, [])
                    for n, c in current.items()
                )
                if not pending_agent:
                    save_state(cfg, {**prev_prs, **current}, extra())
                    log(cfg, f"sin cambios ({sum(1 for c in current.values() if c['state']=='OPEN')} PRs abiertos)")
                    return []

    events: list[dict] = []
    for num, cur in current.items():
        events.extend(diff_pr(prev_prs.get(num), cur))
    events = drop_replaced_for_agent(cfg, events, current)
    events.extend(collect_agent_reviews(cfg, current, notified))

    if not events:
        save_state(cfg, {**prev_prs, **current}, extra())
        log(cfg, f"sin cambios relevantes ({sum(1 for c in current.values() if c['state']=='OPEN')} PRs abiertos)")
        return []

    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    for ev in events:
        enrich_with_llm(cfg, ev, current.get(str(ev["pr"])))
        ev["ts"] = ts
        ev["repo"] = cfg.repo
        ev["actionable"] = ev["type"] in ACTIONABLE_TYPES or (
            ev["type"] == "review_comments" and ev.get("classification") == "bloqueante"
        )
        ev.pop("comment_ids", None)

    # Si en la misma vuelta hay un comentario bloqueante, el "listo" sale igual pero con advertencia:
    # el comentario puede ser viejo y ya estar resuelto por un commit posterior (paso con el #249).
    blocked = {ev["pr"] for ev in events if ev["type"] == "review_comments" and ev["actionable"]}
    for ev in events:
        if ev["type"] == "ready_to_merge" and ev["pr"] in blocked:
            ev["summary"] += " (ojo: hay un comentario de review marcado como bloqueante; verificar si sigue vigente)"
            ev["needs_check"] = True

    append_events(cfg, events)
    for ev in events:
        flag = "ACCIONABLE" if ev["actionable"] else "info"
        log(cfg, f"[{flag}] PR #{ev['pr']} {ev['type']} ({ev['classification']}): {ev['summary'][:300]}")

    actionable = [ev for ev in events if ev["actionable"]]
    if actionable:
        if dry_run or not cfg.webhook_url:
            log(cfg, f"dry-run: {len(actionable)} evento(s) accionable(s) NO enviados (WEBHOOK_URL vacio o --dry-run)")
        else:
            send_webhook(cfg, actionable)

    save_state(cfg, {**prev_prs, **current}, extra())
    return events


def parse_active_hours(spec: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", spec or "")
    if not m:
        return 0, 24
    return int(m.group(1)), int(m.group(2))


def in_active_hours(cfg: Config, when: dt.datetime | None = None) -> bool:
    start, end = parse_active_hours(cfg.active_hours)
    h = (when or now_local(cfg)).hour
    if start == end or (start == 0 and end >= 24):
        return True
    if start < end:
        return start <= h < end
    return h >= start or h < end  # rango que cruza medianoche


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Vigila PRs y avisa solo cuando hay algo accionable.")
    ap.add_argument("--once", action="store_true", help="corre un solo ciclo y termina (ignora ACTIVE_HOURS)")
    ap.add_argument("--dry-run", action="store_true", help="nunca envia webhook, solo registra")
    ap.add_argument("--reset-state", action="store_true", help="borra state.json antes de correr")
    ap.add_argument("--test-webhook", action="store_true", help='envia un POST firmado {"events":[],"test":true} y termina')
    args = ap.parse_args(argv)

    cfg = Config()
    if args.test_webhook:
        return test_webhook(cfg)
    if args.reset_state:
        try:
            os.remove(cfg.state_path)
        except FileNotFoundError:
            pass

    if not env("GH_TOKEN") and not env("GITHUB_TOKEN"):
        log(cfg, "aviso: GH_TOKEN no esta definido; gh solo funciona si ya tiene sesion")

    if args.once:
        try:
            run_cycle(cfg, dry_run=args.dry_run)
            return 0
        except Exception as e:
            log(cfg, f"error en el ciclo: {e}")
            return 1

    log(cfg, f"watcher iniciado: repo={cfg.repo} cada {cfg.poll_minutes:g} min, horario {cfg.active_hours} {cfg.tz_name}, "
             f"webhook={'configurado' if cfg.webhook_url else 'dry-run'}, LLM={cfg.llm_base_url} modelo={cfg.llm_model}")
    sleeping_logged = False
    while True:
        if in_active_hours(cfg):
            sleeping_logged = False
            try:
                run_cycle(cfg, dry_run=args.dry_run)
            except Exception as e:
                log(cfg, f"error en el ciclo (se reintenta en el proximo): {e}")
        elif not sleeping_logged:
            log(cfg, f"fuera de horario activo ({cfg.active_hours}); en pausa")
            sleeping_logged = True
        time.sleep(max(60.0, cfg.poll_minutes * 60))


if __name__ == "__main__":
    sys.exit(main())
