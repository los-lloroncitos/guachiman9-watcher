"""Trazas de observabilidad con Arize Phoenix (open source, auto-hospedado en Docker).

Idea para clase: una *traza* es el árbol de pasos de UNA corrida. Cada paso es un *span*
(con inicio, duración, atributos y errores). OpenTelemetry (OTel) es el estándar que
genera y envía los spans; OpenInference agrega convenciones para apps con LLM
(tipo de span, modelo, tokens, costo); Phoenix los recibe por OTLP y los dibuja.

    corrida issue #195                      <- span raíz (uno por corrida)
    ├── etapa: reclamar
    ├── etapa: preparar_rama
    ├── etapa: implementar
    │   └── aider: implementacion           <- una llamada al subproceso Aider
    │       ├── completion                  <- llamadas reales al LLM (desde el proceso Aider)
    │       └── completion
    ├── etapa: verificar
    └── etapa: publicar

Todo es **opt-in**: si no está `AGENT_TRACING=true` (ni `PHOENIX_COLLECTOR_ENDPOINT`),
o si Phoenix no responde, todas las funciones de este módulo no hacen nada y el agente
funciona exactamente igual que antes. Ninguna función de trazas puede tirar abajo una corrida.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

from .config import Config, env, env_bool, log, redact

PROJECT_DEFAULT = "guachiman9-agente"
ENDPOINT_DEFAULT = "http://phoenix:6006/v1/traces"   # nombre del servicio en docker compose
UI_DEFAULT = "http://localhost:6006"                 # lo que abre Samuel en el navegador de la Mac

# Variables que el proceso Aider lee para saber que tiene que mandar sus llamadas al LLM.
ENV_AIDER_ON = "GUACHIMAN_AIDER_TRACING"
ENV_AIDER_PARENT = "GUACHIMAN_TRACEPARENT"

# Estado global del proceso (hay una sola corrida a la vez: el agente trabaja un issue por vez).
_S: dict = {"checked": False, "enabled": False, "provider": None, "tracer": None, "endpoint": ""}
_RUN: dict = {"span": None, "token": None, "trace_id": "", "stages": {}}
_LOCK = threading.Lock()


# ---------------------------------------------------------------- ¿Está prendido?

def pedido_por_configuracion() -> bool:
    """True si el usuario pidió trazas. `AGENT_TRACING` manda; si no está, alcanza con definir el endpoint."""
    raw = env("AGENT_TRACING")
    if raw:
        return env_bool("AGENT_TRACING", False)
    return bool(env("PHOENIX_COLLECTOR_ENDPOINT"))


def endpoint_collector() -> str:
    ep = env("PHOENIX_COLLECTOR_ENDPOINT") or ENDPOINT_DEFAULT
    ep = ep.rstrip("/")
    # Phoenix acepta OTLP HTTP en /v1/traces; si nos dan solo la base, la completamos.
    if not ep.endswith("/v1/traces"):
        ep += "/v1/traces"
    return ep


def _base_http(endpoint: str) -> str:
    p = urllib.parse.urlsplit(endpoint)
    return f"{p.scheme}://{p.netloc}"


def phoenix_responde(endpoint: str, timeout: float = 2.0) -> bool:
    """Chequeo rápido de salud ANTES de activar nada.

    Por qué: si Phoenix está apagado, el exportador de OTel reintentaría cada envío y llenaría
    los logs de errores (y podría demorar el cierre). Mejor preguntar una vez y, si no contesta,
    seguir sin trazas."""
    try:
        with urllib.request.urlopen(_base_http(endpoint) + "/healthz", timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def activo() -> bool:
    """Decide una sola vez por proceso si las trazas están activas (y las inicializa)."""
    with _LOCK:
        if _S["checked"]:
            return _S["enabled"]
        _S["checked"] = True
        if not pedido_por_configuracion():
            return False
        cfg = Config()
        ep = endpoint_collector()
        if not phoenix_responde(ep):
            log(cfg, f"trazas: Phoenix no responde en {_base_http(ep)}; sigo sin trazas (el agente funciona igual)")
            return False
        try:
            # Import perezoso: si las librerías no están instaladas y las trazas están apagadas, no molesta.
            from phoenix.otel import register

            # Si Phoenix se cae a mitad de camino, que cada envío espere poco.
            os.environ.setdefault("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "3")
            provider = register(
                endpoint=ep,
                project_name=env("PHOENIX_PROJECT_NAME") or PROJECT_DEFAULT,
                protocol="http/protobuf",
                batch=False,      # exporta cada span al cerrarse: simple de seguir y no se pierden al salir
                verbose=False,
                set_global_tracer_provider=True,
            )
            _S["provider"] = provider
            _S["tracer"] = provider.get_tracer("guachiman_agent")
            _S["endpoint"] = ep
            _S["enabled"] = True
            log(cfg, f"trazas: activadas, mando spans a {ep} (proyecto '{env('PHOENIX_PROJECT_NAME') or PROJECT_DEFAULT}')")
        except Exception as e:
            log(cfg, f"trazas: no pude inicializar OpenTelemetry ({redact(repr(e))[:200]}); sigo sin trazas")
            _S["enabled"] = False
        return _S["enabled"]


def _oi():
    from openinference.semconv.trace import OpenInferenceSpanKindValues, SpanAttributes
    return SpanAttributes, OpenInferenceSpanKindValues


def _set(span, key: str, value) -> None:
    """Asigna un atributo si tiene valor y es de un tipo que OTel acepta."""
    if span is None or value is None or value == "":
        return
    if not isinstance(value, (str, bool, int, float)):
        value = str(value)
    try:
        span.set_attribute(key, value)
    except Exception:
        pass


# ---------------------------------------------------------------- Span raíz: una corrida

def iniciar_corrida(cfg: Config, issue: dict, dry_run: bool, resume: bool = False) -> None:
    """Abre el span raíz de la corrida de un issue (número de issue, modelo, modo)."""
    if not activo():
        return
    try:
        from opentelemetry import context as context_api, trace as trace_api

        SpanAttributes, Kinds = _oi()
        n = int(issue["number"])
        span = _S["tracer"].start_span(f"corrida issue #{n}")
        _set(span, SpanAttributes.OPENINFERENCE_SPAN_KIND, Kinds.AGENT.value)
        _set(span, "guachiman.issue", n)
        _set(span, "guachiman.issue_titulo", (issue.get("title") or "")[:200])
        _set(span, SpanAttributes.LLM_MODEL_NAME, cfg.model)
        _set(span, "guachiman.modo", "dry-run" if dry_run else "real")
        _set(span, "guachiman.retomado", bool(resume))
        _set(span, SpanAttributes.INPUT_VALUE, f"#{n} {(issue.get('title') or '').strip()}")
        # Lo dejamos como contexto actual para que las etapas (y Aider) queden colgadas de él.
        token = context_api.attach(trace_api.set_span_in_context(span))
        _RUN.update(span=span, token=token, stages={},
                    trace_id=format(span.get_span_context().trace_id, "032x"))
    except Exception as e:
        log(cfg, f"trazas: no pude abrir la traza de la corrida ({redact(repr(e))[:200]})")


def cerrar_corrida(run) -> str:
    """Cierra etapas que quedaron abiertas y el span raíz. Devuelve el link a la traza (o '')."""
    span = _RUN.get("span")
    if span is None:
        return ""
    url = ""
    try:
        from opentelemetry import context as context_api, trace as trace_api

        SpanAttributes, _ = _oi()
        for nombre, abierto in list(_RUN["stages"].items()):
            abierto.end()
            _RUN["stages"].pop(nombre, None)
        rep = run.report
        _set(span, "guachiman.resultado", run.result or rep.final_status)
        _set(span, "guachiman.rama", run.branch)
        if run.pr and run.pr.get("url"):
            _set(span, "guachiman.pr", run.pr["url"])
        _set(span, "guachiman.llamadas_aider", len(rep.aider_calls))
        if rep.touched_files:
            _set(span, "guachiman.archivos_tocados", ", ".join(rep.touched_files[:30]))
        _set(span, SpanAttributes.OUTPUT_VALUE, run.result or rep.final_status)
        if run.failure and run.failure.get("reason"):
            _set(span, "guachiman.fallo", str(run.failure["reason"])[:500])
        if _RUN.get("token") is not None:
            context_api.detach(_RUN["token"])
        span.end()
        try:
            _S["provider"].force_flush(timeout_millis=5000)
        except Exception:
            pass
        url = link_traza(_RUN.get("trace_id", ""))
        if url:
            log(run.cfg, f"trazas: traza de la corrida en Phoenix: {url}")
    except Exception as e:
        log(run.cfg, f"trazas: no pude cerrar la traza ({redact(repr(e))[:200]})")
    finally:
        _RUN.update(span=None, token=None, stages={})
    return url


# ---------------------------------------------------------------- Spans de etapa

def etapa_inicio(nombre: str, inicio_epoch_ns: int | None = None) -> None:
    """Abre el span de una etapa. Lo llama `RunReport.registrar_etapa_inicio` al empezar cada etapa."""
    if _RUN.get("span") is None:
        return
    try:
        SpanAttributes, Kinds = _oi()
        span = _S["tracer"].start_span(f"etapa: {nombre}", start_time=inicio_epoch_ns)
        _set(span, SpanAttributes.OPENINFERENCE_SPAN_KIND, Kinds.CHAIN.value)
        _set(span, "guachiman.etapa", nombre)
        anterior = _RUN["stages"].pop(nombre, None)
        if anterior is not None:
            anterior.end()
        _RUN["stages"][nombre] = span
    except Exception:
        pass


def etapa_fin(nombre: str, resultado: str) -> None:
    """Cierra el span de la etapa y le anota el resultado que también va al reporte Markdown."""
    span = _RUN["stages"].pop(nombre, None)
    if span is None:
        return
    try:
        from opentelemetry.trace import Status, StatusCode

        _set(span, "guachiman.resultado", resultado)
        if (resultado or "").upper().startswith(("FALLO", "ERROR")):
            span.set_status(Status(StatusCode.ERROR, resultado[:200]))
        span.end()
    except Exception:
        pass


def _span_actual_padre():
    """Las llamadas a Aider cuelgan de la etapa en curso (la última abierta), o del span raíz."""
    if _RUN["stages"]:
        return list(_RUN["stages"].values())[-1]
    return _RUN.get("span")


# ---------------------------------------------------------------- Llamadas a Aider

def _parse_tokens(texto: str) -> dict:
    """Convierte '12k sent, 1.5k received. Cost: $0.02 message, $0.05 session.' en números."""
    import re

    def num(s: str) -> float:
        s = s.strip().lower()
        mult = 1.0
        if s.endswith("k"):
            mult, s = 1_000.0, s[:-1]
        elif s.endswith("m"):
            mult, s = 1_000_000.0, s[:-1]
        return float(s.replace(",", "")) * mult

    out: dict = {}
    try:
        m = re.search(r"([\d.,]+\s*[kKmM]?)\s*sent", texto or "")
        if m:
            out["prompt"] = int(num(m.group(1)))
        m = re.search(r"([\d.,]+\s*[kKmM]?)\s*received", texto or "")
        if m:
            out["completion"] = int(num(m.group(1)))
        m = re.search(r"Cost:\s*\$([\d.]+)\s*message", texto or "")
        if m:
            out["cost"] = float(m.group(1))
    except Exception:
        return {}
    return out


class LlamadaAider:
    """Span 'aider: <intento>' que envuelve UNA ejecución del subproceso Aider.

    Aider corre como **subproceso**, así que el instrumentador de litellm no puede vivir en
    nuestro proceso. Solución: cuando las trazas están activas lanzamos Aider a través de
    `guachiman_agent.aider_otel`, que activa el instrumentador de litellm DENTRO del proceso
    Aider y le pasa (por variable de entorno, en formato W3C `traceparent`) el contexto de
    este span. Así cada llamada real al LLM aparece como hija de 'aider: <intento>'.
    Además este span guarda el resultado, los archivos cambiados y los tokens/costo que
    Aider imprime, que sirven aunque el instrumentador interno falle."""

    def __init__(self, cfg: Config, intento: str, archivos_contexto: int = 0) -> None:
        self.cfg = cfg
        self.intento = intento
        self.archivos_contexto = archivos_contexto
        self.span = None
        self.t0 = time.monotonic()
        self.inicio_ns = time.time_ns()

    def __enter__(self) -> "LlamadaAider":
        if _RUN.get("span") is None:
            return self
        try:
            from opentelemetry import trace as trace_api

            SpanAttributes, Kinds = _oi()
            padre = _span_actual_padre()
            ctx = trace_api.set_span_in_context(padre) if padre is not None else None
            self.span = _S["tracer"].start_span(f"aider: {self.intento}", context=ctx, start_time=self.inicio_ns)
            _set(self.span, SpanAttributes.OPENINFERENCE_SPAN_KIND, Kinds.TOOL.value)
            _set(self.span, SpanAttributes.TOOL_NAME, "aider")
            _set(self.span, "guachiman.intento", self.intento)
            _set(self.span, SpanAttributes.LLM_MODEL_NAME, self.cfg.model)
            if self.archivos_contexto:
                _set(self.span, "guachiman.archivos_en_contexto", self.archivos_contexto)
        except Exception:
            self.span = None
        return self

    def comando_y_entorno(self, cmd: list[str]) -> tuple[list[str], dict[str, str]]:
        """Si hay traza, cambia `aider ...` por `python -m guachiman_agent.aider_otel ...`
        y agrega las variables para que el proceso hijo sepa a qué span colgarse."""
        if self.span is None:
            return cmd, {}
        try:
            from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

            carrier: dict[str, str] = {}
            from opentelemetry import trace as trace_api
            TraceContextTextMapPropagator().inject(carrier, context=trace_api.set_span_in_context(self.span))
            if "traceparent" not in carrier:
                return cmd, {}
            nuevo = [sys.executable, "-m", "guachiman_agent.aider_otel", *cmd[1:]]
            extra = {
                ENV_AIDER_ON: "1",
                ENV_AIDER_PARENT: carrier["traceparent"],
                "PHOENIX_COLLECTOR_ENDPOINT": _S["endpoint"],
                "PHOENIX_PROJECT_NAME": env("PHOENIX_PROJECT_NAME") or PROJECT_DEFAULT,
                # El repo clonado es el cwd de Aider: agregamos /app para que encuentre el paquete.
                "PYTHONPATH": os.pathsep.join(
                    [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
                    + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
                ),
            }
            return nuevo, extra
        except Exception:
            return cmd, {}

    def terminar(self, returncode: int | None, tokens_costo: str = "", archivos: list[str] | None = None,
                 error: str = "") -> None:
        if self.span is None:
            return
        try:
            from opentelemetry.trace import Status, StatusCode

            SpanAttributes, _ = _oi()
            _set(self.span, "guachiman.codigo_salida", returncode)
            _set(self.span, "guachiman.tokens_costo_aider", tokens_costo)
            nums = _parse_tokens(tokens_costo)
            # Totales según Aider (suma de todas sus llamadas al LLM en esta ejecución).
            if "prompt" in nums:
                _set(self.span, "guachiman.aider_tokens_enviados", nums["prompt"])
            if "completion" in nums:
                _set(self.span, "guachiman.aider_tokens_recibidos", nums["completion"])
            if "cost" in nums:
                _set(self.span, "guachiman.aider_costo_usd", nums["cost"])
            if archivos is not None:
                _set(self.span, "guachiman.archivos_modificados", ", ".join(archivos[:30]) or "(ninguno)")
                _set(self.span, SpanAttributes.OUTPUT_VALUE, f"{len(archivos)} archivo(s) modificado(s)")
            if returncode not in (0, None) or error:
                self.span.set_status(Status(StatusCode.ERROR, (error or f"codigo {returncode}")[:200]))
            self.span.end()
        except Exception:
            pass
        finally:
            self.span = None

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.span is not None:  # salió por excepción antes de terminar()
            self.terminar(None, error=repr(exc) if exc else "interrumpido")
        return False


# ---------------------------------------------------------------- Link desde el reporte

def link_traza(trace_id: str) -> str:
    """Arma la URL de la traza en la UI de Phoenix: <UI>/projects/<id>/traces/<trace_id>.

    La UI usa el id interno del proyecto (no el nombre), así que lo buscamos por nombre en la API."""
    if not trace_id:
        return ""
    ui = (env("PHOENIX_UI_URL") or UI_DEFAULT).rstrip("/")
    nombre = env("PHOENIX_PROJECT_NAME") or PROJECT_DEFAULT
    base_api = _base_http(_S.get("endpoint") or endpoint_collector())
    try:
        with urllib.request.urlopen(base_api + "/v1/projects?limit=100", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for p in data.get("data", []):
            if p.get("name") == nombre:
                return f"{ui}/projects/{p['id']}/traces/{trace_id}"
    except Exception:
        pass
    # Sin id de proyecto igual dejamos algo útil: la portada y el id de la traza para buscarla.
    return f"{ui}/ (buscar trace_id {trace_id})"


def etapa_trazada(nombre: str):
    """Decorador de las funciones de etapa: abre el span al entrar y se asegura de cerrarlo al salir.

    El cierre normal lo hace el gancho del reporte (registrar_etapa), que además conoce el
    resultado. Si la etapa sale por una excepción (corte, error de Aider) ese gancho no corre,
    así que acá cerramos el span con el error para que la traza no quede abierta."""
    def decorador(fn):
        @functools.wraps(fn)
        def wrapper(run, *args, **kwargs):
            try:
                run.report.registrar_etapa_inicio(nombre)
            except Exception:
                pass
            try:
                return fn(run, *args, **kwargs)
            except BaseException as e:
                etapa_fin(nombre, "ERROR (" + type(e).__name__ + ")")
                raise
            finally:
                # Red de seguridad: si la etapa terminó sin registrar su resultado, igual cerramos.
                if nombre in _RUN["stages"]:
                    etapa_fin(nombre, "terminada")
        return wrapper
    return decorador
