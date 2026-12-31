"""Paquete del agente de issues de Guachiman9.

Organizado por responsabilidad para facilitar la lectura (y su uso en clase):
- `config`: variables de entorno, Config, redact, log y ejecución de procesos (`run`).
- `checkpoints`: estado diario, señales de corte y checkpoints atómicos.
- `git_ops`: clonado, ramas `agente/`, commits y push seguro.
- `postproceso`: saneamiento de rutas, gofmt, espacios finales, CRLF/LF y ruido de formato.
- `verificacion`: gofmt -l, go vet/test/build/smoke, flaky, entorno contenedor y alcance Go.
- `prompts`: prompts para Aider, cableado por área y decisiones de Samuel.
- `aider`: invocación de Aider, parseo de tokens/costo y validación de resúmenes.
- `github`: interacción con `gh` (labels, PRs con plantilla del equipo, CI).
- `reporte`: reporte Markdown por corrida en `data/agent/runs/`.
- `etapas`: una función por etapa del flujo.
- `trazas`: trazas opcionales hacia Arize Phoenix (span raíz por corrida, etapas y llamadas a Aider).
- `aider_otel`: arranque de Aider con instrumentación de litellm para las trazas.
- `candado`: candado global de corridas y carpeta de trabajo por issue.
- `temporales`: carpetas temporales en el volumen de datos y su limpieza.
- `pipeline`: receta corta (`procesar_issue` y `run_cycle`) que orquesta las etapas."""
from . import (
    aider,
    candado,
    checkpoints,
    config,
    etapas,
    git_ops,
    github,
    pipeline,
    postproceso,
    prompts,
    reporte,
    verificacion,
)

__all__ = [
    "aider",
    "checkpoints",
    "config",
    "etapas",
    "git_ops",
    "github",
    "pipeline",
    "postproceso",
    "prompts",
    "reporte",
    "verificacion",
]
