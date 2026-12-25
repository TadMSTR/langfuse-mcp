"""
Observability setup — structlog (always on) + optional InfluxDB/OTEL/NATS.

Each backend is gated on its env var. Missing env var = backend disabled.
No import errors if optional packages are absent.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any

import structlog


def configure_logging() -> None:
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    log_file = os.environ.get("LOG_FILE", "/opt/appdata/langfuse-mcp/logs/langfuse-mcp.log")

    shared_processors = [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
    ]

    stderr_handler: logging.Handler = logging.StreamHandler(sys.stderr)
    handlers: list[logging.Handler] = [stderr_handler]
    if log_file:
        log_dir = os.path.dirname(log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        handlers.append(logging.FileHandler(log_file))

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    for h in handlers:
        root_logger.addHandler(h)
    root_logger.setLevel(getattr(logging, log_level, logging.INFO))

    formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
        foreign_pre_chain=shared_processors,
    )
    for h in handlers:
        h.setFormatter(formatter)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


# ---------------------------------------------------------------------------
# OTEL tracing (opt-in)
# ---------------------------------------------------------------------------

_tracer = None


def get_tracer():
    global _tracer
    if _tracer is not None:
        return _tracer
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return None
    try:
        from opentelemetry import trace  # type: ignore
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter,  # type: ignore
        )
        from opentelemetry.sdk.resources import Resource  # type: ignore
        from opentelemetry.sdk.trace import TracerProvider  # type: ignore
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # type: ignore

        resource = Resource.create({"service.name": "langfuse-mcp"})
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        trace.set_tracer_provider(provider)
        _tracer = trace.get_tracer("langfuse-mcp")
    except Exception:
        _warn_once("otel")
    return _tracer


def _emit_span(measurement: str, tags: dict[str, str], fields: dict[str, Any]) -> None:
    """One span per tool call, back-dated by the call's duration_s."""
    tracer = get_tracer()
    if tracer is None:
        return
    try:
        end_ns = time.time_ns()
        start_ns = end_ns - int(float(fields.get("duration_s", 0)) * 1e9)
        name = f"{measurement}.{tags.get('tool', 'unknown')}"
        span = tracer.start_span(name, start_time=start_ns)
        for k, v in {**tags, **fields}.items():
            span.set_attribute(k, v)
        span.end(end_time=end_ns)
    except Exception:
        _warn_once("otel_span")


# A sink that is configured but can't load is reported once, not on every tool call.
_warned: set[str] = set()


def _warn_once(sink: str) -> None:
    """Call from an except block. Logs the exception's class only: a sink's connect or
    import error can carry its URL or token (NATS_URL with a password, INFLUXDB_TOKEN)."""
    if sink not in _warned:
        _warned.add(sink)
        exc = sys.exc_info()[0]
        structlog.get_logger().warning(
            f"{sink}_init_failed", error_type=exc.__name__ if exc else None
        )


_influx_client = None


def _get_influx():
    global _influx_client
    if _influx_client is not None:
        return _influx_client
    url = os.environ.get("INFLUXDB_URL", "")
    if not url:
        return None
    try:
        from influxdb_client_3 import InfluxDBClient3

        _influx_client = InfluxDBClient3(
            host=url,
            token=os.environ.get("INFLUXDB_TOKEN", ""),
            database=os.environ.get("INFLUXDB_BUCKET", "langfuse-mcp"),
        )
    except Exception:
        _warn_once("influxdb")
    return _influx_client


_nats_client = None


async def _get_nats():
    global _nats_client
    if _nats_client is not None:
        return _nats_client
    url = os.environ.get("NATS_URL", "")
    if not url:
        return None
    try:
        import nats

        _nats_client = await nats.connect(url)
    except Exception:
        _warn_once("nats")
    return _nats_client


async def emit_metric(
    measurement: str,
    tags: dict[str, str],
    fields: dict[str, Any],
) -> None:
    _emit_span(measurement, tags, fields)
    influx = _get_influx()
    if influx:
        try:
            from influxdb_client_3 import Point

            p = Point(measurement)
            for k, v in tags.items():
                p = p.tag(k, v)
            for k, v in fields.items():
                p = p.field(k, v)
            influx.write(record=p)
        except Exception:
            pass

    nats_client = await _get_nats()
    if nats_client:
        try:
            import json

            prefix = os.environ.get("NATS_SUBJECT_PREFIX", "langfuse")
            tool = tags.get("tool", "unknown")
            subject = f"{prefix}.tool.{tool}"
            payload = json.dumps({"measurement": measurement, "tags": tags, "fields": fields})
            await nats_client.publish(subject, payload.encode())
        except Exception:
            pass
