"""OpenTelemetry -> Nasiko (OTLP/HTTP). Off unless ENABLE_TRACING=true, so a missing
collector never slows the demo. Token counts are ALSO written per step to the Relate graph
and the log, which is the evidence that does not depend on a trace backend."""
import contextlib
import os

_tracer = None


def setup():
    global _tracer
    if os.environ.get("ENABLE_TRACING", "").lower() != "true":
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": "lost-package-resolver"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
        endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318/v1/traces"))))
    trace.set_tracer_provider(provider)
    try:
        from openinference.instrumentation.crewai import CrewAIInstrumentor
        from openinference.instrumentation.openai import OpenAIInstrumentor
        CrewAIInstrumentor().instrument(tracer_provider=provider)
        OpenAIInstrumentor().instrument(tracer_provider=provider)
    except Exception as e:  # tracing must never break the worker
        print(f">>> tracing: instrumentors not loaded: {e}", flush=True)
    _tracer = trace.get_tracer("lost-package-resolver")
    print(">>> tracing: exporting to", os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"), flush=True)


@contextlib.contextmanager
def span(name: str, **attrs):
    if _tracer is None:
        yield None
        return
    with _tracer.start_as_current_span(name, attributes=attrs) as s:
        yield s
