"""Reporte legible en Markdown por cada corrida de issue (`data/agent/runs/issue-<n>-<fecha>.md`).

Pensado para que Samuel (y sus alumnos de 4Geeks) puedan abrir un solo archivo y entender
qué pasó en una corrida: línea de tiempo de etapas, llamadas al LLM con duración y tokens/costo,
archivos tocados, verificación, acciones de post-proceso, decisiones aplicadas y enlaces a logs."""
from __future__ import annotations

import datetime as dt
import os
import time

from .checkpoints import issue_log_files
from .config import Config, log, now_local, redact

from . import trazas


def _fmt_duracion(segundos: float) -> str:
    if segundos < 0:
        segundos = 0.0
    if segundos < 60:
        return f"{segundos:.1f}s"
    mins, segs = divmod(int(round(segundos)), 60)
    return f"{mins}m {segs:02d}s"


class RunReport:
    """Acumula eventos durante la corrida de un issue para volcarlos al reporte Markdown al final."""

    def __init__(self, cfg: Config, issue: dict, dry_run: bool, resume: bool = False) -> None:
        self.cfg = cfg
        self.issue_number = int(issue["number"])
        self.issue_title = (issue.get("title") or "").strip()
        self.mode = "dry-run" if dry_run else "real"
        self.resume = resume
        self.started_at: dt.datetime = now_local(cfg)
        self._started_mono: float = time.monotonic()
        self.branch: str = ""
        self.pr: dict | None = None
        self.final_status: str = "en_curso"
        self.draft_reasons: list[str] = []
        self.failure: dict | None = None
        self.decisions_applied: list[str] = []
        self.touched_files: list[str] = []
        self.unused_exports: list[dict] = []
        self.visual_files: list[str] = []
        self.open_decisions: list[str] = []
        self.timeline: list[dict] = []
        self.aider_calls: list[dict] = []
        self.verif_checks: list[dict] = []
        self.flaky_tests: list[str] = []
        self.env_failures: list[str] = []
        self.postprocess_actions: list[str] = []
        self.raw_logs: list[str] = []
        self.trace_url: str = ''   # link a la traza en Phoenix (solo si las trazas estan activas)
        self.replaced_prs: list[int] = []   # PRs anteriores del mismo issue que este PR reemplaza
        # Si la corrida la disparo la cola de decisiones de Tito: {pr, sha_revisado, ronda, tope, autor}
        self.decisiones_mecanicas: list[str] = []
        self.pasos_mecanicos: list[dict] = []
        self.origen_cola: dict | None = dict(issue["_origen_cola"]) if issue.get("_origen_cola") else None

    def registrar_etapa_inicio(self, etapa: str) -> None:
        """Marca el comienzo de una etapa. Hoy solo abre el span de la etapa en Phoenix (si hay trazas).

        Lo llama el decorador de etapas, asi cada etapa abre su span sin tocar su propio codigo."""
        trazas.etapa_inicio(etapa)

    def registrar_etapa(self, etapa: str, inicio: dt.datetime, duracion_s: float, resultado: str) -> None:
        # El mismo evento que arma la linea de tiempo del reporte cierra el span de la etapa.
        trazas.etapa_fin(etapa, resultado)
        self.timeline.append({
            "etapa": etapa,
            "inicio": inicio.strftime("%H:%M:%S"),
            "duracion": _fmt_duracion(duracion_s),
            "resultado": resultado,
        })

    def registrar_llamada_aider(self, etapa: str, modelo: str, duracion_s: float,
                                tokens_costo: str, log_file: str = "", prompt_file: str = "") -> None:
        self.aider_calls.append({
            "etapa": etapa,
            "modelo": modelo or "(sin modelo)",
            "duracion": _fmt_duracion(duracion_s),
            "tokens_costo": tokens_costo or "n/d",
        })
        for fn in (prompt_file, log_file):
            if fn and fn not in self.raw_logs:
                self.raw_logs.append(fn)

    def registrar_verificacion(self, checks: list[dict], flaky: list[str], env_failures: list[str]) -> None:
        self.verif_checks = list(checks)
        self.flaky_tests = list(flaky)
        self.env_failures = list(env_failures)

    def registrar_postproceso(self, accion: str) -> None:
        if accion and accion not in self.postprocess_actions:
            self.postprocess_actions.append(accion)


def renderizar_reporte_md(cfg: Config, report: RunReport) -> str:
    """Genera el contenido Markdown en español del reporte de corrida."""
    total_dur = _fmt_duracion(time.monotonic() - report._started_mono)
    fecha_txt = report.started_at.strftime("%Y-%m-%d %H:%M:%S %Z")

    if report.pr and report.pr.get("url"):
        pr_url = report.pr["url"]
        if report.pr.get("draft"):
            motivos = []
            if report.failure and report.failure.get("reason"):
                motivos.append(report.failure["reason"])
            motivos.extend(report.draft_reasons)
            motivo_txt = "; ".join(motivos) if motivos else "borrador"
            pr_line = f"{pr_url} (**borrador** — {motivo_txt})"
        else:
            pr_line = f"{pr_url} (listo para revisión)"
    elif report.mode == "dry-run":
        pr_line = "ninguno (dry-run)"
    else:
        motivo = (report.failure or {}).get("reason") or "sin PR"
        pr_line = f"ninguno ({motivo})"

    lines = [
        f"# Reporte de corrida — Issue #{report.issue_number}",
        "",
        f"- **Issue:** #{report.issue_number} — {report.issue_title or '(sin título)'}",
        f"- **Modo:** `{report.mode}`{' (retomado)' if report.resume else ''}",
        f"- **Inicio:** {fecha_txt} (duración total: {total_dur})",
        f"- **Rama:** `{report.branch or '(sin rama)'}`",
        f"- **PR:** {pr_line}",
        f"- **Estado final:** `{report.final_status}`",
    ]
    if report.trace_url:
        lines.append(f"- **Traza en Phoenix:** {report.trace_url}")
    if report.origen_cola:
        o = report.origen_cola
        lines.append(
            f"- **Origen:** cola de decisiones de {o.get('autor') or 'tito'} "
            f"(PR #{o.get('pr')}, revisado en `{(o.get('sha_revisado') or '')[:7]}`, "
            f"ronda automática {o.get('ronda')}; tope blando {o.get('tope')}"
            + (f", tope duro {o.get('duro')}" if o.get("duro") else "") + ")"
            + (f" — {o.get('motivo_auto')}" if o.get("motivo_auto") else "")
        )
    else:
        lines.append("- **Origen:** corrida manual o ciclo de polling (no vino de la cola de decisiones)")
    lines += [
        "",
        "## Línea de tiempo de etapas",
        "",
    ]
    if report.timeline:
        lines += [
            "| Etapa | Inicio | Duración | Resultado |",
            "|---|---|---|---|",
        ]
        for row in report.timeline:
            lines.append(f"| `{row['etapa']}` | {row['inicio']} | {row['duracion']} | {row['resultado']} |")
    else:
        lines.append("_Sin etapas registradas._")

    lines += ["", "## Llamadas al LLM / Aider", ""]
    if report.aider_calls:
        lines += [
            "| Etapa | Modelo | Duración | Tokens / Costo |",
            "|---|---|---|---|",
        ]
        for c in report.aider_calls:
            lines.append(f"| `{c['etapa']}` | `{c['modelo']}` | {c['duracion']} | {c['tokens_costo']} |")
    else:
        lines.append("_No se llamó a Aider en esta corrida._")

    lines += ["", "## Archivos tocados", ""]
    if report.touched_files:
        lines += [f"- `{f}`" for f in report.touched_files]
    else:
        lines.append("_Ningún archivo modificado en la rama._")

    lines += ["", "## Verificación", ""]
    if report.verif_checks:
        lines += [
            "| Check | Resultado |",
            "|---|---|",
        ]
        for ch in report.verif_checks:
            lines.append(f"| `{ch['check']}` | {ch['resultado']} |")
    else:
        lines.append("_No se ejecutó la verificación en esta corrida._")
    if report.flaky_tests:
        lines.append(f"- **Tests inestables (flaky):** {', '.join(f'`{t}`' for t in report.flaky_tests)}")
    if report.env_failures:
        lines.append(f"- **Fallos conocidos de entorno del contenedor (CI decide):** {', '.join(f'`{t}`' for t in report.env_failures)}")
    if report.unused_exports:
        lines.append("- **Alcance Go (exportados sin uso fuera de tests):** " +
                     ", ".join(f"`{x['name']}` ({x['file']})" for x in report.unused_exports))
    if report.visual_files:
        lines.append("- **Cambio visual (faltan capturas con `scripts/pr-shots.sh`):** " +
                     ", ".join(f"`{f}`" for f in report.visual_files))

    lines += ["", "## Acciones de post-proceso", ""]
    if report.postprocess_actions:
        lines += [f"- {a}" for a in report.postprocess_actions]
    else:
        lines.append("_Sin correcciones automáticas de post-proceso._")

    if report.replaced_prs:
        lines += ["", "## PRs reemplazados", "",
                  "Reemplaza a " + ", ".join(f"#{p}" for p in report.replaced_prs)
                  + (" (en dry-run no se cerro ninguno)." if report.mode == "dry-run"
                     else ": PRs anteriores del agente para el mismo issue, cerrados sin comentarios.")]

    if report.decisiones_mecanicas or report.pasos_mecanicos:
        lines += ["", "## Pasos mecánicos (sin modelo)", ""]
        if report.pasos_mecanicos:
            for r in report.pasos_mecanicos:
                lines.append(f"- {'OK' if r.get('ok') else 'FALLO'}: {r.get('detalle')}")
        else:
            lines += [f"- pedido: {d}" for d in report.decisiones_mecanicas]

    lines += ["", "## Decisiones de Samuel aplicadas", ""]
    if report.decisions_applied:
        lines += [f"- {d}" for d in report.decisions_applied]
    elif report.open_decisions:
        lines.append("_Sin decisiones cargadas; quedaron abiertas en el issue:_")
        lines += [f"- {d}" for d in report.open_decisions]
    else:
        lines.append("_Ninguna._")

    lines += ["", "## Logs crudos", ""]
    day_log = f"agente-{report.started_at.strftime('%Y%m%d')}.log"
    all_logs = list(report.raw_logs)
    for fn in issue_log_files(cfg, report.issue_number):
        if fn not in all_logs:
            all_logs.append(fn)
    lines.append(f"- Log principal: `{os.path.join(cfg.logs_dir, day_log)}`")
    for fn in all_logs[-10:]:
        lines.append(f"- `{os.path.join(cfg.logs_dir, fn)}`")

    return redact("\n".join(lines) + "\n")


def escribir_reporte_run(cfg: Config, report: RunReport) -> str:
    """Escribe el reporte Markdown en `data/agent/runs/issue-<n>-<YYYYMMDD-HHMMSS>.md`."""
    os.makedirs(cfg.runs_dir, exist_ok=True)
    stamp = report.started_at.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(cfg.runs_dir, f"issue-{report.issue_number}-{stamp}.md")
    content = renderizar_reporte_md(cfg, report)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)
    log(cfg, f"reporte de corrida escrito en {path}")
    return path
