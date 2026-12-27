"""OpenTelemetry tracing setup.

Spans are exported over OTLP only when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set
(the Collector, in-cluster). Without it the app still runs and tracing is a no-op,
so local `docker compose` works without the full observability stack.
"""

from __future__ import annotations

import os

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def setup_telemetry(app: FastAPI, service_name: str) -> None:
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        # Exporter reads endpoint + headers from standard OTEL_* env vars.
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))

    trace.set_tracer_provider(provider)
    # Trace user requests only. Probes and scrapes would fill Jaeger's small memory, and
    # per-message send/receive spans triple the number of spans without adding information.
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="healthz,metrics,admin", exclude_spans=["send", "receive"]
    )
    HTTPXClientInstrumentor().instrument()
