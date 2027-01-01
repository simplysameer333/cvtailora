"""Sends the steps of each AI run to the guardrail's dashboard (Process mining, Eval).

A step is one thing CVTailora does for a user, such as "Score a CV", and holds the steps
inside it, down to each AI call. The dashboard draws the flow of a request from them.
Only names, times, models, token counts and the kind of an error are sent: never a text of a
CV, job advert, prompt, answer or error message.

Off unless GUARDRAIL_EVALS_ENABLED=true. Steps are sent in the background; a guardrail that
is down never slows or stops anything here.
"""
import functools
import logging
import os
from contextlib import contextmanager
from typing import Iterator, Optional

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from config import settings

logger = logging.getLogger("cvtailora.tracing")

# Seconds to send what is left when the server stops; a deploy must not wait for a guardrail that is down.
_FLUSH_SECONDS = 3

_provider: Optional[TracerProvider] = None
_tracer: trace.Tracer = trace.NoOpTracer()


def start(exporter: Optional[SpanExporter] = None) -> None:
    """Call once when the server starts. `exporter` is for tests."""
    global _provider, _tracer
    if not (settings.guardrail_evals_enabled and settings.guardrail_url and settings.guardrail_key):
        return
    if exporter is None:
        headers = {"Authorization": f"Bearer {settings.guardrail_key}"}
        if settings.guardrail_project:
            headers["X-Guardrail-Project"] = settings.guardrail_project
        exporter = OTLPSpanExporter(endpoint=f"{settings.guardrail_url.rstrip('/')}/v1/traces",
                                    headers=headers, timeout=_FLUSH_SECONDS)
    _provider = TracerProvider(resource=Resource.create({
        "service.name": "cvtailora",
        "service.version": os.getenv("RAILWAY_GIT_COMMIT_SHA", "local")[:12],
    }))
    _provider.add_span_processor(BatchSpanProcessor(exporter))
    _tracer = _provider.get_tracer("cvtailora")
    logger.info("[tracing] steps are sent to the guardrail")


def stop() -> None:
    """Send what is still waiting. Blocks for up to _FLUSH_SECONDS."""
    global _provider, _tracer
    if _provider:
        _provider.force_flush(_FLUSH_SECONDS * 1000)
        _provider.shutdown()
    _provider, _tracer = None, trace.NoOpTracer()


@contextmanager
def step(name: str, **facts) -> Iterator[trace.Span]:
    """One step, inside the step that is running now. Use `@traced` for a whole function."""
    # The library would add the error's message, which can quote a CV; fail() adds only its kind.
    with _tracer.start_as_current_span(name, attributes=facts, record_exception=False,
                                       set_status_on_exception=False) as span:
        try:
            yield span
        except BaseException as exc:   # also CancelledError: a run that hit its time limit
            fail(exc)
            raise


def traced(name: str):
    """Decorator: each call of this async function is a step."""
    def wrap(fn):
        @functools.wraps(fn)
        async def run(*args, **kwargs):
            with step(name):
                return await fn(*args, **kwargs)
        return run
    return wrap


def fail(exc: BaseException) -> None:
    """Mark the running step as failed. Needed only where an error is caught and not raised again."""
    span = trace.get_current_span()
    span.set_attribute("error.type", type(exc).__name__)
    span.set_status(trace.StatusCode.ERROR)


def trace_id() -> Optional[str]:
    """Id shared by all steps of this request, or None when nothing is traced."""
    context = trace.get_current_span().get_span_context()
    return trace.format_trace_id(context.trace_id) if context.is_valid else None
