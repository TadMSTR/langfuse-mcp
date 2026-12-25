"""Shared fixtures for langfuse-mcp tests."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest

import langfuse_mcp.client as client_module

BASE_URL = "http://localhost:3000"
PUBLIC_KEY = "pk-lf-test-abc123"
SECRET_KEY = "sk-lf-test-xyz789"

OBS_PATH = "/api/public/v2/observations"
METRICS_PATH = "/api/public/v2/metrics"
SCORES_PATH = "/api/public/v3/scores"


def query(request) -> dict[str, str]:
    """A recorded request's query string, one value per key."""
    return {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}


def metrics_query(request) -> dict:
    return json.loads(query(request)["query"])


def page(rows: list[dict], cursor: str | None = None) -> dict:
    meta: dict = {}
    if cursor is not None:
        meta["cursor"] = cursor
    return {"data": rows, "meta": meta}


def obs(oid: str, trace: str = "t1", parent: str | None = None, **kw) -> dict:
    """An Observations v2 row with the core group, plus whatever groups kw adds."""
    return {
        "id": oid,
        "traceId": trace,
        "startTime": kw.pop("startTime", "2026-12-25T20:00:00.000Z"),
        "endTime": "2026-12-25T20:00:01.000Z",
        "projectId": "p1",
        "parentObservationId": parent,
        "type": kw.pop("type", "SPAN"),
        **kw,
    }


@pytest.fixture(autouse=True)
def no_telemetry_sinks(monkeypatch):
    """A runner that exports these would otherwise send test events to a real sink."""
    for var in (
        "NATS_URL",
        "INFLUXDB_URL",
        "INFLUXDB_TOKEN",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "LANGFUSE_MCP_MAX_REPLY_BYTES",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def reset_client_singleton():
    client_module._client = None
    yield
    client_module._client = None


@pytest.fixture
def mock_env(monkeypatch):
    monkeypatch.setenv("LANGFUSE_BASE_URL", BASE_URL)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", PUBLIC_KEY)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("LOG_FILE", "")
    for var in (
        "LANGFUSE_MCP_MAX_PAGES",
        "LANGFUSE_MCP_MAX_IO_CHARS",
        "LANGFUSE_MCP_MAX_OBSERVATION_CHARS",
    ):
        monkeypatch.delenv(var, raising=False)
