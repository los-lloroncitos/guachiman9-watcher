"""Arranque de Aider CON trazas: `python -m guachiman_agent.aider_otel <argumentos de aider>`.

Por qué existe: Aider es un subproceso aparte. Para ver sus llamadas reales al LLM
(prompt, respuesta, tokens, costo) hay que instrumentar litellm **dentro** de ese proceso.
Este módulo hace tres cosas y después le pasa el control a Aider tal cual:

1. Lee `GUACHIMAN_TRACEPARENT`: el span 'aider: <intento>' del agente padre.
2. Configura el exportador hacia Phoenix (mismo endpoint y proyecto que el agente).
3. Activa `LiteLLMInstrumentor`, que envuelve `litellm.completion` (lo que usa Aider).

Si algo falla, Aider corre igual sin trazas. Con las trazas apagadas el agente ni siquiera
usa este módulo: llama directamente a `aider`.
"""
from __future__ import annotations

import os
import sys


def preparar_trazas() -> bool:
    if os.environ.get("GUACHIMAN_AIDER_TRACING") != "1":
        return False
    try:
        from opentelemetry import context as context_api
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        from phoenix.otel import register
        from openinference.instrumentation.litellm import LiteLLMInstrumentor

        os.environ.setdefault("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "3")
        provider = register(
            endpoint=os.environ.get("PHOENIX_COLLECTOR_ENDPOINT") or None,
            project_name=os.environ.get("PHOENIX_PROJECT_NAME") or None,
            protocol="http/protobuf",
            batch=True,       # en lote: no frena cada respuesta del LLM
            verbose=False,
        )
        LiteLLMInstrumentor().instrument(tracer_provider=provider)

        # Nos colgamos del span del padre para que las llamadas al LLM queden dentro de la corrida.
        padre = os.environ.get("GUACHIMAN_TRACEPARENT", "")
        if padre:
            context_api.attach(TraceContextTextMapPropagator().extract({"traceparent": padre}))

        # Al terminar Aider, mandamos lo que quede en el lote.
        import atexit
        atexit.register(lambda: provider.force_flush(timeout_millis=5000))
        return True
    except Exception as e:  # nunca impedimos que Aider trabaje
        print(f"[trazas] Aider sigue sin trazas: {e!r}", file=sys.stderr)
        return False


def main() -> None:
    preparar_trazas()
    from aider.main import main as aider_main
    aider_main()


if __name__ == "__main__":
    main()
