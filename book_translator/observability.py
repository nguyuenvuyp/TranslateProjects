from __future__ import annotations

import time

from fastapi import FastAPI, Request
from fastapi.responses import Response
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select

from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase, TranslationJob


class PlatformMetrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "document_ai_http_requests_total", "HTTP requests", ["method", "path", "status"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "document_ai_http_request_duration_seconds", "HTTP request latency",
            ["method", "path"], registry=self.registry,
        )
        self.jobs = Gauge(
            "document_ai_jobs", "Current durable jobs", ["status"],
            registry=self.registry,
        )

    def observe_jobs(self, database: PlatformDatabase) -> None:
        with database.session() as session:
            rows = session.execute(
                select(TranslationJob.status, func.count()).group_by(TranslationJob.status)
            ).all()
        counts = dict(rows)
        for status in {"queued", "running", "succeeded", "review_required", "failed", "cancelled"}:
            self.jobs.labels(status=status).set(int(counts.get(status, 0)))


def configure_observability(
    app: FastAPI, settings: PlatformSettings, database: PlatformDatabase
) -> PlatformMetrics:
    metrics = PlatformMetrics()

    @app.middleware("http")
    async def prometheus_middleware(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)
        metrics.requests.labels(
            method=request.method, path=path, status=str(response.status_code)
        ).inc()
        metrics.latency.labels(method=request.method, path=path).observe(
            time.perf_counter() - started
        )
        return response

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics() -> Response:
        metrics.observe_jobs(database)
        return Response(generate_latest(metrics.registry), media_type="text/plain; version=0.0.4")

    if settings.otel_endpoint:
        provider = TracerProvider(resource=Resource.create({
            "service.name": settings.otel_service_name,
        }))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
            endpoint=settings.otel_endpoint, insecure=settings.otel_endpoint.startswith("http://")
        )))
        trace.set_tracer_provider(provider)
        FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
        SQLAlchemyInstrumentor().instrument(engine=database.engine, tracer_provider=provider)
    return metrics
