#!/usr/bin/env python3
"""CLI del agente de issues de los-lloroncitos/guachiman9.

Punto de entrada fino (argparse + loop) que delega toda la lógica en el paquete
`guachiman_agent/` (empezá leyendo `guachiman_agent/pipeline.py`).

Modos de uso:
  python agent.py                         # loop cada POLL_MINUTES en horario activo
  python agent.py --once                  # corre un solo ciclo y termina
  python agent.py --issue 203 --dry-run   # trabaja solo en local: sin push, PR ni labels
  python agent.py --issue 203             # corrida real (retoma checkpoint si quedó a medias)
  python agent.py --issue 203 --restart   # descarta el checkpoint y empieza de cero
  python agent.py --issue 195 --decision "audio.music apagada por defecto"
  python agent.py --list-models           # lista los modelos del proxy y termina
"""
from __future__ import annotations

import argparse
import sys
import time

from guachiman_agent import (
    aider,
    checkpoints,
    config,
    candado,
    etapas,
    git_ops,
    github,
    pipeline,
    postproceso,
    prompts,
    reporte,
    verificacion,
)
from guachiman_agent.aider import *  # noqa: F401,F403
from guachiman_agent.candado import *  # noqa: F401,F403
from guachiman_agent.checkpoints import *  # noqa: F401,F403
from guachiman_agent.config import *  # noqa: F401,F403
from guachiman_agent.etapas import *  # noqa: F401,F403
from guachiman_agent.git_ops import *  # noqa: F401,F403
from guachiman_agent.github import *  # noqa: F401,F403
from guachiman_agent.pipeline import *  # noqa: F401,F403
from guachiman_agent.postproceso import *  # noqa: F401,F403
from guachiman_agent.prompts import *  # noqa: F401,F403
from guachiman_agent.reporte import *  # noqa: F401,F403
from guachiman_agent.verificacion import *  # noqa: F401,F403
from guachiman_agent.verificacion import _solo_fallos_conocidos_de_entorno  # noqa: F401


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Agente que toma issues con label 'agente' y abre PRs.")
    ap.add_argument("--once", action="store_true", help="corre un solo ciclo y termina (ignora ACTIVE_HOURS)")
    ap.add_argument("--dry-run", action="store_true", help="trabaja solo en local: sin push, sin PR, sin labels ni comentarios")
    ap.add_argument("--issue", type=int, help="procesa este issue puntual (aunque no tenga el label 'agente')")
    ap.add_argument("--restart", action="store_true", help="descarta el checkpoint del issue y empieza de cero")
    ap.add_argument("--decision", action="append", default=[],
                    help="decision vinculante de Samuel para el issue (repetible; tambien se lee data/agent/decisiones/issue-<n>.md)")
    ap.add_argument("--list-models", action="store_true", help="lista los modelos del proxy (GET {base}/v1/models) y termina")
    args = ap.parse_args(argv)

    cfg = config.Config()
    if args.list_models:
        return aider.list_models(cfg)
    github.check_gh_auth(cfg)
    checkpoints.install_signal_handlers()
    modo = "DRY-RUN (solo local)" if args.dry_run else "REAL (push y PR)"
    config.log(
        cfg,
        f"arranque del agente: modo {modo}, issue={args.issue if args.issue is not None else '(cola)'}"
        f"{', restart' if args.restart else ''}, logs en {cfg.logs_dir}",
    )

    if args.once or args.issue is not None or args.dry_run or args.restart:
        try:
            # Corrida manual: si otra corrida tiene el candado, espera. `--once` sin --issue es
            # un ciclo de polling, asi que saltea igual que el loop.
            pipeline.run_cycle(cfg, dry_run=args.dry_run, only=args.issue, restart=args.restart,
                               decisions=args.decision, polling=args.issue is None)
            return 0
        except checkpoints.Interrupted as e:
            config.log(cfg, f"corte: {e}")
            return 130
        except config.AgentError as e:
            config.log(cfg, f"error en el ciclo: {e.reason} {config.tail(e.log_text, 500)}")
            return 1
        except Exception as e:  # no dejamos morir el contenedor sin explicar por qué
            config.log(cfg, f"error inesperado en el ciclo: {config.redact(repr(e))}")
            return 1

    config.log(
        cfg,
        f"agente iniciado: repo={cfg.repo} cada {cfg.poll_minutes:g} min, horario {cfg.active_hours} {cfg.tz_name}, "
        f"modelo={cfg.model or '(falta AGENT_MODEL)'} proxy={aider.normalize_api_base(cfg.api_base)}, "
        f"max {cfg.max_issues_per_day} issues/dia, {cfg.issue_timeout_min} min por issue",
    )
    while True:
        if config.in_active_hours(cfg):
            try:
                pipeline.run_cycle(cfg, polling=True)
            except checkpoints.Interrupted as e:
                config.log(cfg, f"corte pedido ({e}); salgo del loop")
                return 0
            except Exception as e:
                config.log(cfg, f"error inesperado en el ciclo: {config.redact(repr(e))}")
        try:
            time.sleep(cfg.poll_minutes * 60)
        except checkpoints.Interrupted as e:
            config.log(cfg, f"corte pedido ({e}); salgo del loop")
            return 0


if __name__ == "__main__":
    sys.exit(main())
