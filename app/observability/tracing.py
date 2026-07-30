"""OpenTelemetry 初始化与低基数、安全属性约束。"""

from __future__ import annotations

from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

from app.config.app_config import ObservabilityConfig

_configured = False
_SAFE_ATTRIBUTE_KEYS = frozenset(
    {
        "component",
        "operation",
        "outcome",
        "error.category",
        "http.method",
        "http.route",
        "http.status_code",
        "service.name",
    }
)


def safe_attributes(**attributes: Any) -> dict[str, str | int | float | bool]:
    """丢弃 SQL、提示词、用户标识等高基数或敏感属性。"""

    return {
        key: value
        for key, value in attributes.items()
        if key in _SAFE_ATTRIBUTE_KEYS and isinstance(value, (str, int, float, bool))
    }


def configure_tracing(config: ObservabilityConfig, *, service_name: str) -> bool:
    global _configured
    if _configured or not (config.enabled and config.tracing_enabled):
        return False

    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name}),
        sampler=ParentBased(TraceIdRatioBased(config.trace_sample_ratio)),
    )
    if config.otlp_endpoint:
        endpoint = config.otlp_endpoint.rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint += "/v1/traces"
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
        )
    trace.set_tracer_provider(provider)
    _configured = True
    return True


def tracer(name: str = "shopkeeper-agent") -> trace.Tracer:
    return trace.get_tracer(name)
