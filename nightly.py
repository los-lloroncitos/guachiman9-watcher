#!/usr/bin/env python3
"""Revision nocturna de guachiman9.

Una vez por noche (03:00 ART) lee los PRs mergeados y los issues abiertos en las
ultimas 24 h del repo, le pide a un modelo local chico (qwen3.5:9b) que busque
riesgos, labels y duplicados, y deja un resumen Markdown en
data/nightly/YYYY-MM-DD.md. Si hubo novedades, lo manda por el mismo webhook
firmado que usa el watcher.

Reutiliza del watcher la configuracion, el acceso a gh y la firma del webhook,
asi hay una sola implementacion de cada cosa.

Solo usa la biblioteca estandar de Python.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request

import watcher as w

DEFAULT_SINCE_HOURS = 24
DEFAULT_RUN_AT = "03:00"
DIFF_CHARS = 6000          # recorte del diff por PR: un modelo de 9B se pierde con diffs enormes
BODY_CHARS = 1500          # recorte de descripciones
ISSUE_BODY_FOR_DUP = 400   # para comparar duplicados alcanza con el principio del cuerpo
MAX_DUP_CANDIDATES = 5
SCHEDULER_TICK_SECONDS = 30
RETRY_AFTER_ERROR_MINUTES = 15


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class NightlyConfig(w.Config):
    """Config del watcher + lo propio de la revision nocturna (todo por env/.env)."""

    def __init__(self) -> None:
        super().__init__()
        self.run_at = env("NIGHTLY_AT", DEFAULT_RUN_AT)
        self.diff_chars = int(env("NIGHTLY_DIFF_CHARS", str(DIFF_CHARS)) or DIFF_CHARS)
        self.llm_timeout = int(env("NIGHTLY_LLM_TIMEOUT", env("LLM_TIMEOUT", "300")) or 300)

    @property
    def nightly_dir(self) -> str:
        return os.path.join(self.data_dir, "nightly")

    @property
    def last_run_path(self) -> str:
        return os.path.join(self.nightly_dir, ".last_run")


log = w.log


# ---------------------------------------------------------------- Utilidades de tiempo

def parse_gh_time(value: str | None) -> dt.datetime | None:
    """GitHub devuelve fechas ISO en UTC ('...Z'); las pasamos a datetime con zona."""
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_hhmm(spec: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return 3, 0
    return int(m.group(1)), int(m.group(2))


# ---------------------------------------------------------------- 1. Recoleccion (GitHub)

def collect_merged_prs(cfg: NightlyConfig, since: dt.datetime) -> list[dict]:
    """PRs mergeados desde 'since', con archivos, estadisticas y diff recortado."""
    listed = w.gh_json([
        "pr", "list", "-R", cfg.repo, "--state", "merged", "--limit", "100",
        "--json", "number,title,body,mergedAt,url,additions,deletions,changedFiles,files",
    ]) or []
    prs = []
    for pr in listed:
        merged = parse_gh_time(pr.get("mergedAt"))
        if merged is None or merged < since:
            continue
        diff = w.gh_text(["pr", "diff", str(pr["number"]), "-R", cfg.repo])
        prs.append({
            "number": pr["number"],
            "title": pr.get("title") or "",
            "body": (pr.get("body") or "")[:BODY_CHARS],
            "url": pr.get("url") or f"https://github.com/{cfg.repo}/pull/{pr['number']}",
            "merged_at": merged,
            "additions": pr.get("additions") or 0,
            "deletions": pr.get("deletions") or 0,
            "changed_files": pr.get("changedFiles") or len(pr.get("files") or []),
            "files": [f.get("path", "") for f in pr.get("files") or []],
            "diff": truncate_diff(diff, cfg.diff_chars),
            "diff_truncated": len(diff) > cfg.diff_chars,
        })
    prs.sort(key=lambda p: p["merged_at"])
    return prs


def truncate_diff(diff: str, limit: int) -> str:
    """Recorta el diff por archivo, no por caracteres sueltos.

    Cortar a mitad de un archivo deja al modelo con un fragmento sin contexto;
    en cambio, omitir archivos enteros y decir cuales se omitieron es mas claro.
    Si un solo archivo ya supera el limite, se corta ese archivo.
    """
    if len(diff) <= limit:
        return diff
    parts = re.split(r"(?m)^(?=diff --git )", diff)
    kept, used, omitted = [], 0, []
    for part in parts:
        if not part:
            continue
        if used + len(part) <= limit:
            kept.append(part)
            used += len(part)
        else:
            m = re.match(r"diff --git a/(\S+)", part)
            omitted.append(m.group(1) if m else "?")
            if not kept:  # el primer archivo ya es mas grande que el limite
                kept.append(part[:limit] + "\n... (archivo cortado)\n")
    if omitted:
        kept.append(f"\n... diff recortado; archivos omitidos: {', '.join(omitted)}\n")
    return "".join(kept)


def _issue_from_gh(cfg: NightlyConfig, it: dict) -> dict:
    return {
        "number": it["number"],
        "title": it.get("title") or "",
        "body": it.get("body") or "",
        "labels": [l.get("name", "") for l in it.get("labels") or []],
        "state": (it.get("state") or "").upper(),
        "created_at": parse_gh_time(it.get("createdAt")),
        "url": it.get("url") or f"https://github.com/{cfg.repo}/issues/{it['number']}",
    }


def collect_new_issues(cfg: NightlyConfig, since: dt.datetime) -> list[dict]:
    """Issues (no PRs) creados desde 'since', esten abiertos o ya cerrados."""
    listed = w.gh_json([
        "issue", "list", "-R", cfg.repo, "--state", "all", "--limit", "200",
        "--json", "number,title,body,labels,createdAt,state,url",
    ]) or []
    issues = [_issue_from_gh(cfg, it) for it in listed]
    issues = [i for i in issues if i["created_at"] and i["created_at"] >= since]
    issues.sort(key=lambda i: i["created_at"])
    return issues


def collect_open_issues(cfg: NightlyConfig) -> list[dict]:
    """Todos los issues abiertos: es el universo donde buscamos duplicados."""
    listed = w.gh_json([
        "issue", "list", "-R", cfg.repo, "--state", "open", "--limit", "500",
        "--json", "number,title,body,labels,createdAt,state,url",
    ]) or []
    return [_issue_from_gh(cfg, it) for it in listed]


def collect_labels(cfg: NightlyConfig) -> list[dict]:
    """Labels existentes en el repo: el modelo solo puede sugerir de esta lista."""
    return w.gh_json(["label", "list", "-R", cfg.repo, "--limit", "100", "--json", "name,description"]) or []


# ---------------------------------------------------------------- 2a. Pre-filtro lexico

STOPWORDS = {
    "para", "como", "pero", "este", "esta", "esto", "esos", "esas", "desde", "hasta", "cuando",
    "donde", "porque", "tambien", "sobre", "entre", "cada", "todo", "toda", "todos", "todas",
    "feat", "fix", "chore", "the", "and", "with", "that", "from", "this", "una", "uno", "unos",
    "del", "las", "los", "que", "por", "con", "sin", "mas", "sus", "hay", "ser", "son",
}


def normalize_tokens(text: str) -> set[str]:
    """Palabras significativas: minusculas, sin tildes, de 3+ letras y sin palabras vacias."""
    text = unicodedata.normalize("NFKD", (text or "").lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return {t for t in re.findall(r"[a-z0-9]+", text) if len(t) >= 3 and t not in STOPWORDS}


def lexical_similarity(a: dict, b: dict) -> float:
    """Parecido barato entre dos issues, de 0 a 1.

    Combina dos medidas complementarias:
    - Jaccard de palabras: cuantas palabras comparten sobre el total (detecta mismo tema
      aunque este redactado distinto).
    - difflib sobre los titulos: parecido letra a letra (detecta titulos casi iguales).
    """
    ta = normalize_tokens(a["title"] + " " + a["body"][:ISSUE_BODY_FOR_DUP])
    tb = normalize_tokens(b["title"] + " " + b["body"][:ISSUE_BODY_FOR_DUP])
    jaccard = len(ta & tb) / len(ta | tb) if ta and tb else 0.0
    titles = difflib.SequenceMatcher(None, a["title"].lower(), b["title"].lower()).ratio()
    return 0.6 * jaccard + 0.4 * titles


def duplicate_candidates(issue: dict, open_issues: list[dict], limit: int = MAX_DUP_CANDIDATES) -> list[dict]:
    """Elige pocos candidatos a duplicado antes de molestar al modelo.

    Por que pre-filtrar: comparar el issue nuevo contra los ~30 abiertos en una sola
    llamada le daria a un modelo de 9B un contexto largo donde se confunde y mezcla
    numeros. Con 5 candidatos como maximo, la pregunta es corta y concreta.
    Ademas es gratis: no gasta inferencia.
    """
    scored = []
    for other in open_issues:
        if other["number"] == issue["number"]:
            continue
        scored.append((lexical_similarity(issue, other), other))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [dict(other, _score=round(score, 3)) for score, other in scored[:limit] if score >= 0.15]


# ---------------------------------------------------------------- 2b. Modelo local

def llm_chat(cfg: NightlyConfig, system_prompt: str, user_prompt: str, max_tokens: int = 500) -> str | None:
    """Llamada al endpoint OpenAI-compatible (Docker Model Runner). None si falla.

    Igual que el watcher: se pide sin razonamiento (reasoning_effort none) porque
    qwen3.5 "piensa" por defecto y eso multiplica el tiempo y los tokens. Si el
    servidor rechaza ese parametro (HTTP 400/422), se reintenta sin el.
    """
    if not cfg.llm_enabled:
        return None
    url = cfg.llm_base_url + "/chat/completions"
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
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
        payload = {"model": cfg.llm_model, "messages": messages, "temperature": 0.2,
                   "max_tokens": max_tokens, "stream": False, **extra}
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=cfg.llm_timeout) as resp:
                data = json.loads(resp.read().decode())
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            return w._strip_thinking(msg.get("content") or "")
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and extra:
                continue
            log(cfg, f"LLM respondio HTTP {e.code}")
            return None
        except Exception as e:
            log(cfg, f"LLM no disponible ({type(e).__name__})")
            return None
    return None


def parse_json_object(text: str | None) -> dict | None:
    """Extrae el primer objeto JSON de la respuesta (a veces viene con texto alrededor)."""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


PR_SYSTEM = (
    "Sos un revisor senior de codigo Go (juego con raylib-go). Buscas bugs o riesgos en un PR ya mergeado. "
    "Respondé SOLO con JSON valido, sin markdown, con esta forma: "
    '{"riesgos": ["...", "..."]}. Entre 1 y 3 riesgos concretos, en espanol, cada uno en una linea. '
    'Si no ves nada raro, respondé {"riesgos": []}. No inventes problemas que el diff no muestre.'
)

ISSUE_SYSTEM = (
    "Sos un asistente que ordena issues de un juego en Go. "
    "Respondé SOLO con JSON valido, sin markdown, con esta forma: "
    '{"labels": ["..."], "duplicados": [{"numero": 123, "motivo": "..."}]}. '
    "labels: hasta 3 nombres copiados EXACTAMENTE de la lista de labels existentes. "
    "duplicados: solo candidatos que sean realmente el mismo pedido o bug; si ninguno lo es, []. "
    "Los motivos, en espanol y en una linea."
)


def analyze_pr(cfg: NightlyConfig, pr: dict) -> list[str] | None:
    """Una llamada por PR. Devuelve lista de riesgos ([] = nada raro) o None si el LLM fallo.

    Por que una llamada por item: con un modelo de 9B, meter todos los PRs del dia en
    un solo prompt llena la ventana de contexto, baja la calidad y hace que mezcle
    hallazgos entre PRs. Separado, cada respuesta es corta y facil de validar.
    """
    files = "\n".join(f"- {f}" for f in pr["files"][:40])
    prompt = (
        f"PR #{pr['number']}: {pr['title']}\n"
        f"Cambios: +{pr['additions']} -{pr['deletions']} en {pr['changed_files']} archivos\n"
        f"Descripcion:\n{pr['body'] or '(sin descripcion)'}\n\n"
        f"Archivos:\n{files}\n\n"
        f"Diff{' (recortado)' if pr['diff_truncated'] else ''}:\n{pr['diff'] or '(sin diff)'}\n\n"
        "Que posibles bugs o riesgos ves? Respondé con el JSON pedido."
    )
    out = llm_chat(cfg, PR_SYSTEM, prompt)
    if out is None:
        return None
    obj = parse_json_object(out)
    if obj is not None and isinstance(obj.get("riesgos"), list):
        risks = [str(r).strip().lstrip("-• ").strip() for r in obj["riesgos"] if str(r).strip()]
        return [r for r in risks if r.lower().strip(". ") not in ("nada raro", "ninguno", "ninguno.")][:3]
    # El modelo no devolvio JSON: usamos sus lineas tal cual, sin inventar estructura.
    lines = [l.strip().lstrip("-•* ").strip() for l in out.splitlines() if l.strip()]
    return [l for l in lines if l.lower().strip(". ") != "nada raro"][:3]


def analyze_issue(cfg: NightlyConfig, issue: dict, labels: list[dict], candidates: list[dict]) -> dict | None:
    """Una llamada por issue nuevo: labels sugeridos + confirmacion de duplicados.

    Valida la respuesta contra los datos reales: solo acepta labels que existen y
    duplicados que estaban entre los candidatos. Asi un modelo chico no puede
    "alucinar" un label nuevo o un numero de issue que no le mostramos.
    """
    label_list = "\n".join(f"- {l['name']}: {l.get('description') or ''}" for l in labels)
    if candidates:
        cand_text = "\n\n".join(
            f"#{c['number']}: {c['title']}\n{c['body'][:ISSUE_BODY_FOR_DUP]}" for c in candidates
        )
    else:
        cand_text = "(ninguno)"
    prompt = (
        f"Issue nuevo #{issue['number']}: {issue['title']}\n"
        f"Labels actuales: {', '.join(issue['labels']) or '(ninguno)'}\n"
        f"Descripcion:\n{issue['body'][:BODY_CHARS] or '(sin descripcion)'}\n\n"
        f"Labels existentes en el repo:\n{label_list}\n\n"
        f"Candidatos a duplicado (issues abiertos parecidos):\n{cand_text}\n\n"
        "Sugerí labels y decí cuales candidatos son duplicados reales. Respondé con el JSON pedido."
    )
    out = llm_chat(cfg, ISSUE_SYSTEM, prompt, max_tokens=400)
    if out is None:
        return None
    obj = parse_json_object(out)
    if obj is None:
        return {"labels": [], "duplicates": [], "llm_unparsed": True}

    by_lower = {l["name"].lower(): l["name"] for l in labels}
    current = {l.lower() for l in issue["labels"]}
    suggested = []
    for name in obj.get("labels") or []:
        real = by_lower.get(str(name).strip().lower())
        if real and real.lower() not in current and real not in suggested:
            suggested.append(real)

    cand_numbers = {c["number"] for c in candidates}
    dups = []
    for d in obj.get("duplicados") or obj.get("duplicates") or []:
        if isinstance(d, dict):
            num, reason = d.get("numero", d.get("number")), str(d.get("motivo") or d.get("reason") or "")
        else:
            num, reason = d, ""
        try:
            num = int(str(num).lstrip("#"))
        except ValueError:
            continue
        if num in cand_numbers:
            dups.append({"number": num, "reason": reason.strip()})
    return {"labels": suggested[:3], "duplicates": dups}


# ---------------------------------------------------------------- 3. Resumen Markdown

def fmt_local(cfg: NightlyConfig, when: dt.datetime | None) -> str:
    return when.astimezone(cfg.tz).strftime("%d/%m %H:%M") if when else "?"


def render_markdown(cfg: NightlyConfig, result: dict) -> str:
    lines = [
        f"# Revisión nocturna de {cfg.repo} — {result['date']}",
        "",
        f"Ventana: últimas {result['since_hours']:g} h (desde {fmt_local(cfg, result['since'])} ART).",
        "",
    ]
    if not result["llm_used"]:
        lines += ["> ⚠️ El modelo local no estuvo disponible (o está deshabilitado): lista sin análisis.", ""]
    c = result["counts"]
    lines += [
        f"**PRs mergeados:** {c['merged_prs']} · **Issues nuevos:** {c['new_issues']} · "
        f"**Posibles duplicados:** {c['possible_duplicates']}",
        "",
        "## PRs mergeados",
        "",
    ]
    if not result["merged_prs"]:
        lines += ["Ninguno en la ventana.", ""]
    for pr in result["merged_prs"]:
        lines.append(f"### [#{pr['number']}]({pr['url']}) {pr['title']}")
        lines.append(
            f"Mergeado {fmt_local(cfg, pr['merged_at'])} · +{pr['additions']} −{pr['deletions']} · "
            f"{pr['changed_files']} archivo(s)"
        )
        if pr["files"]:
            shown = ", ".join(f"\x60{f}\x60" for f in pr["files"][:12])
            more = f" y {len(pr['files']) - 12} más" if len(pr["files"]) > 12 else ""
            lines.append(f"Archivos: {shown}{more}")
        lines.append("")
        risks = pr.get("risks")
        if risks is None:
            lines.append("- _Sin análisis (modelo no disponible)._")
        elif not risks:
            lines.append("- nada raro")
        else:
            lines += [f"- {r}" for r in risks]
        lines.append("")

    lines += ["## Issues nuevos", ""]
    if not result["new_issues"]:
        lines += ["Ninguno en la ventana.", ""]
    titles = {i["number"]: i["title"] for i in result["open_issues"]}
    for issue in result["new_issues"]:
        state = " (cerrado)" if issue["state"] == "CLOSED" else ""
        lines.append(f"### [#{issue['number']}]({issue['url']}) {issue['title']}{state}")
        lines.append(f"Abierto {fmt_local(cfg, issue['created_at'])} · Labels actuales: "
                     + (", ".join(f"\x60{l}\x60" for l in issue["labels"]) or "ninguno"))
        lines.append("")
        a = issue.get("analysis")
        if a is None:
            cands = issue.get("candidates") or []
            hint = ", ".join(f"#{x['number']}" for x in cands[:3])
            lines.append("- _Sin análisis (modelo no disponible)._"
                         + (f" Parecidos por texto: {hint}." if hint else ""))
        else:
            lines.append("- Labels sugeridos: " + (", ".join(f"\x60{l}\x60" for l in a["labels"]) or "ninguno"))
            if a["duplicates"]:
                for d in a["duplicates"]:
                    reason = f": {d['reason']}" if d["reason"] else ""
                    lines.append(f"- Posible duplicado de #{d['number']} «{titles.get(d['number'], '')}»{reason}")
            else:
                lines.append("- Posibles duplicados: ninguno")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------- Orquestacion

def build_review(cfg: NightlyConfig, since_hours: float, now: dt.datetime | None = None) -> dict:
    """Pasos 1 y 2: recolectar y analizar. Devuelve todo lo necesario para el resumen."""
    now = now or w.now_local(cfg)
    since = now - dt.timedelta(hours=since_hours)
    log(cfg, f"recolectando desde {fmt_local(cfg, since)} ART")
    merged = collect_merged_prs(cfg, since)
    new_issues = collect_new_issues(cfg, since)
    open_issues = collect_open_issues(cfg) if new_issues else []
    labels = collect_labels(cfg) if new_issues else []
    log(cfg, f"{len(merged)} PR(s) mergeado(s), {len(new_issues)} issue(s) nuevo(s), {len(open_issues)} abierto(s)")

    llm_ok = True
    llm_calls = 0
    for pr in merged:
        # Si el modelo ya fallo una vez, no insistimos con cada item (cada intento espera el timeout).
        if llm_ok:
            llm_calls += 1
            pr["risks"] = analyze_pr(cfg, pr)
            if pr["risks"] is None:
                llm_ok = False
        else:
            pr["risks"] = None

    dup_count = 0
    for issue in new_issues:
        issue["candidates"] = duplicate_candidates(issue, open_issues)
        if llm_ok:
            llm_calls += 1
            issue["analysis"] = analyze_issue(cfg, issue, labels, issue["candidates"])
            if issue["analysis"] is None:
                llm_ok = False
        else:
            issue["analysis"] = None
        if issue["analysis"] and issue["analysis"]["duplicates"]:
            dup_count += 1

    llm_used = llm_ok and cfg.llm_enabled
    if (merged or new_issues) and not llm_used:
        log(cfg, "sin analisis del LLM: el resumen sale como lista cruda")
    if not llm_used:
        # Degradacion pareja: si algo quedo a medias, todo el resumen se presenta como lista cruda.
        for pr in merged:
            pr["risks"] = None
        for issue in new_issues:
            issue["analysis"] = None
        dup_count = 0
        llm_calls = 0

    return {
        "date": now.strftime("%Y-%m-%d"),
        "since": since,
        "since_hours": since_hours,
        "merged_prs": merged,
        "new_issues": new_issues,
        "open_issues": open_issues,
        "llm_used": llm_used,
        "counts": {
            "merged_prs": len(merged),
            "new_issues": len(new_issues),
            "open_issues": len(open_issues),
            "possible_duplicates": dup_count,
            "prs_with_risks": sum(1 for p in merged if p.get("risks")),
            "llm_calls": llm_calls,
        },
    }


def webhook_payload(cfg: NightlyConfig, result: dict, markdown: str) -> dict:
    return {"events": [{
        "type": "nightly_summary",
        "repo": cfg.repo,
        "date": result["date"],
        "summary_markdown": markdown,
        "counts": result["counts"],
        "llm_used": result["llm_used"],
    }]}


def run_nightly(cfg: NightlyConfig, dry_run: bool = False, since_hours: float = DEFAULT_SINCE_HOURS,
                now: dt.datetime | None = None) -> dict:
    """Corre la revision completa: recolecta, analiza, escribe el .md y (si corresponde) avisa."""
    result = build_review(cfg, since_hours, now)
    markdown = render_markdown(cfg, result)
    os.makedirs(cfg.nightly_dir, exist_ok=True)
    path = os.path.join(cfg.nightly_dir, f"{result['date']}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(markdown)
    log(cfg, f"resumen escrito en {path}")

    has_news = bool(result["merged_prs"] or result["new_issues"])
    if not has_news:
        log(cfg, "sin PRs mergeados ni issues nuevos: no se envia webhook")
        result["posted"] = False
    elif dry_run or not cfg.webhook_url:
        log(cfg, "dry-run: no se envia webhook")
        result["posted"] = False
    else:
        status = w.post_webhook(cfg, webhook_payload(cfg, result, markdown))
        result["posted"] = status is not None and 200 <= status < 300
        log(cfg, f"webhook {'enviado' if result['posted'] else 'NO entregado'} (HTTP {status})")
    result["markdown"] = markdown
    result["path"] = path
    return result


# ---------------------------------------------------------------- Planificador

def read_last_run(cfg: NightlyConfig) -> str:
    try:
        with open(cfg.last_run_path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def write_last_run(cfg: NightlyConfig, date: str) -> None:
    os.makedirs(cfg.nightly_dir, exist_ok=True)
    with open(cfg.last_run_path, "w", encoding="utf-8") as f:
        f.write(date)


def is_due(cfg: NightlyConfig, now: dt.datetime, last_run: str) -> bool:
    """Toca correr si ya paso la hora de hoy y todavia no corrio hoy.

    Por que asi y no "dormir hasta las 03:00": si la Mac se durmio o el contenedor
    se reinicio justo a esa hora, un sleep largo puede saltearse el momento. Mirar
    cada pocos segundos "ya paso la hora y falta la corrida de hoy?" recupera solo
    las corridas perdidas, y guardar la fecha en disco evita repetirla al reiniciar.
    """
    hh, mm = parse_hhmm(cfg.run_at)
    scheduled = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return now >= scheduled and last_run != now.strftime("%Y-%m-%d")


def scheduler_loop(cfg: NightlyConfig, dry_run: bool, since_hours: float,
                   sleep=time.sleep, clock=None, max_ticks: int | None = None) -> None:
    log(cfg, f"revision nocturna iniciada: repo={cfg.repo}, corre a las {cfg.run_at} {cfg.tz_name}, "
             f"webhook={'configurado' if cfg.webhook_url else 'dry-run'}")
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        now = clock() if clock else w.now_local(cfg)
        if is_due(cfg, now, read_last_run(cfg)):
            try:
                res = run_nightly(cfg, dry_run=dry_run, since_hours=since_hours, now=now)
                # El dia se marca aunque el webhook falle: el .md ya quedo en disco,
                # y reintentar repetiria las llamadas al modelo y podria duplicar avisos.
                write_last_run(cfg, now.strftime("%Y-%m-%d"))
                if not res["posted"] and cfg.webhook_url and not dry_run and (res["merged_prs"] or res["new_issues"]):
                    log(cfg, "el resumen quedo en disco aunque el webhook no se entrego")
            except Exception as e:
                # Por ejemplo GitHub caido: no marcamos el dia y reintentamos mas tarde.
                log(cfg, f"error en la revision nocturna: {e}; reintento en {RETRY_AFTER_ERROR_MINUTES} min")
                sleep(RETRY_AFTER_ERROR_MINUTES * 60)
                continue
        sleep(SCHEDULER_TICK_SECONDS)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Revision nocturna de PRs e issues de guachiman9")
    ap.add_argument("--once", action="store_true", help="correr ahora, sin esperar el horario")
    ap.add_argument("--dry-run", action="store_true", help="no enviar el webhook")
    ap.add_argument("--since-hours", type=float, default=DEFAULT_SINCE_HOURS,
                    help=f"ventana hacia atras en horas (default {DEFAULT_SINCE_HOURS})")
    ap.add_argument("--print", action="store_true", help="imprimir el resumen Markdown al terminar")
    args = ap.parse_args(argv)

    cfg = NightlyConfig()
    if not env("GH_TOKEN") and not env("GITHUB_TOKEN"):
        log(cfg, "aviso: GH_TOKEN no esta definido; gh solo funciona si ya tiene sesion")

    if args.once:
        try:
            res = run_nightly(cfg, dry_run=args.dry_run, since_hours=args.since_hours)
        except Exception as e:
            log(cfg, f"error en la revision nocturna: {e}")
            return 1
        if args.print or args.dry_run:
            print("\n" + res["markdown"], flush=True)
        return 0

    scheduler_loop(cfg, dry_run=args.dry_run, since_hours=args.since_hours)
    return 0


if __name__ == "__main__":
    sys.exit(main())

