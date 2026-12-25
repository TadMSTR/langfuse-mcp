"""Reply bounds, cursor resume, id rules, cost grouping, telemetry sinks and the HTTP token.

Each test here fails on the code before the change it covers, and the controls next to them
show the same path still works for an ordinary value.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

import langfuse_mcp.observability as obsv
from langfuse_mcp import server
from langfuse_mcp.client import LangfuseClient, LangfuseConfigError, LangfuseError
from langfuse_mcp.tools import generations

from .conftest import BASE_URL, METRICS_PATH, OBS_PATH, SCORES_PATH, obs, page, query
from .test_tools import WIN, call, ok

ROOT = Path(__file__).resolve().parent.parent


# ── reply size cap ────────────────────────────────────────────────────────────


async def test_reply_over_the_byte_cap_fails_the_call(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_REPLY_BYTES", "65536")
    big = page([obs("o1", input="x" * 70_000)])
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(big))
        client = LangfuseClient()
        with pytest.raises(LangfuseError, match="LANGFUSE_MCP_MAX_REPLY_BYTES"):
            await client.get(OBS_PATH)
        await client.close()


async def test_reply_under_the_byte_cap_is_read(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_REPLY_BYTES", "65536")
    small = page([obs("o1", input="x" * 60_000)])
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(small))
        client = LangfuseClient()
        body = await client.get(OBS_PATH)
        await client.close()
    assert body["data"][0]["input"] == "x" * 60_000


def test_reply_cap_below_minimum_refused_at_startup(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_REPLY_BYTES", "1024")
    with pytest.raises(LangfuseConfigError, match="LANGFUSE_MCP_MAX_REPLY_BYTES"):
        server._validate_startup()


# ── get_trace: per-page cut, page size, row ceiling, metadata ────────────────


async def test_paged_transform_runs_before_the_next_page_is_read(mock_env):
    events: list[str] = []

    def reply(request):
        n = len(events)
        events.append("get")
        return ok(page([obs(f"o{n}")], cursor=None if n else "next"))

    def transform(row):
        events.append(f"cut {row['id']}")
        return row

    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(side_effect=reply)
        client = LangfuseClient()
        p = await client.paged(OBS_PATH, {"limit": 1}, limit=10, transform=transform)
        await client.close()
    assert [r["id"] for r in p.rows] == ["o0", "o2"]
    assert events == ["get", "cut o0", "get", "cut o2"]


async def test_get_trace_reads_small_pages_and_stops_at_the_page_cap(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_PAGES", "3")
    n = iter(range(10_000))

    def reply(request):
        return ok(page([obs(f"o{next(n)}") for _ in range(100)], cursor=f"c{next(n)}"))

    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(side_effect=reply)
        out = await call("get_trace", trace_id="t1", **WIN)
    assert {query(c.request)["limit"] for c in o.calls} == {"100"}
    assert o.call_count == 3 and out["observation_count"] == 300
    assert out["truncated"] is True


async def test_get_trace_cuts_metadata_values(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_IO_CHARS", "5")
    row = obs("r", isRootObservation=True, metadata={"long": "sk-lf-0123456789", "short": "ok"})
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([row])))
        out = await call("get_trace", trace_id="t1", **WIN)
    (root,) = out["tree"]
    assert root["metadata"] == {"long": "sk-lf", "short": "ok"}
    assert root["metadata_truncated_keys"] == ["long"]


async def test_get_observation_does_not_cut_metadata(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_IO_CHARS", "5")
    row = obs("o1", metadata={"long": "x" * 500})
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([row])))
        out = await call("get_observation", observation_id="o1", **WIN)
    assert out["observation"]["metadata"]["long"] == "x" * 500


# ── a cursor is bound to its window ──────────────────────────────────────────

CURSOR_TOOLS = [
    ("list_traces", {}),
    ("list_generations", {}),
    ("get_session", {"session_id": "s1"}),
    ("list_scores", {}),
]


@pytest.mark.parametrize(("tool", "extra"), CURSOR_TOOLS)
@pytest.mark.parametrize(
    "window",
    [{}, {"from_timestamp": WIN["from_timestamp"]}, {"to_timestamp": WIN["to_timestamp"]}],
)
async def test_cursor_with_a_defaulted_window_is_refused(mock_env, tool, extra, window):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        routes = [mock.get(p) for p in (OBS_PATH, METRICS_PATH, SCORES_PATH)]
        out = await call(tool, cursor="abc", **window, **extra)
    assert "only valid for the window it came from" in out["error"]
    assert not any(r.called for r in routes)


@pytest.mark.parametrize(("tool", "extra"), CURSOR_TOOLS)
async def test_first_page_with_a_defaulted_window_still_works(mock_env, tool, extra):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([])))
        mock.get(SCORES_PATH).mock(return_value=ok(page([])))
        out = await call(tool, **extra)
    assert "error" not in out and out["window"]["defaulted"] is True


# ── list_traces keeps its rows when the cost lookup fails ────────────────────


async def test_list_traces_cost_failure_keeps_the_rows(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([obs("r1", "t1"), obs("r2", "t2")])))
        mock.get(METRICS_PATH).mock(return_value=httpx.Response(503))
        out = await call("list_traces", **WIN)
    assert [t["traceId"] for t in out["traces"]] == ["t1", "t2"]
    assert all(t["totalCost"] is None for t in out["traces"])
    assert "503" in out["costs_error"] and "error" not in out


async def test_list_traces_observation_failure_is_still_an_error(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(503))
        out = await call("list_traces", **WIN)
    assert out == {"error": "Langfuse error 503: Service Unavailable"}


# ── ids are caller-chosen strings ────────────────────────────────────────────

PLATFORM_IDS = ["ted@example.com", "team/agent+1", "session 42", "-leading-dash", "é"]


@pytest.mark.parametrize("value", PLATFORM_IDS)
async def test_platform_valid_ids_reach_upstream(mock_env, value):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([obs("o1")])))
        mock.get(METRICS_PATH).mock(return_value=ok({"data": []}))
        s = mock.get(SCORES_PATH).mock(return_value=ok(page([])))
        await call("list_traces", user_id=value, session_id=value, **WIN)
        await call("get_trace", trace_id=value, **WIN)
        await call("get_observation", observation_id=value, trace_id=value, **WIN)
        await call("get_session", session_id=value, **WIN)
        await call("list_scores", trace_id=value, **WIN)
    sent = [query(c.request) for c in o.calls]
    assert sent[0]["userId"] == value and sent[0]["sessionId"] == value
    assert sent[1]["traceId"] == value
    assert sent[2]["traceId"] == value and json.loads(sent[2]["filter"])[0]["value"] == value
    assert sent[3]["sessionId"] == value
    assert query(s.calls[0].request)["traceId"] == value


async def test_id_length_bound(mock_env):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([obs("o1")])))
        assert "error" not in await call("get_trace", trace_id="t" * 256, **WIN)
        out = await call("get_trace", trace_id="t" * 257, **WIN)
    assert "1-256 characters" in out["error"] and o.call_count == 1


# ── get_cost_summary grouping and cap ─────────────────────────────────────────


async def test_cost_summary_sums_groups_that_share_a_key(mock_env):
    data = [
        {"providedModelName": None, "count_count": 2, "sum_totalCost": 0.5},
        {"providedModelName": "", "count_count": 3, "sum_totalCost": 0.25},
        {"providedModelName": "opus", "count_count": 1, "sum_totalCost": 1.0},
    ]
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(METRICS_PATH).mock(return_value=ok({"data": data}))
        out = await call("get_cost_summary", **WIN)
    assert out["by_model"][generations.NO_MODEL]["call_count"] == 5
    assert out["by_model"][generations.NO_MODEL]["total_cost"] == 0.75
    assert out["totals"]["call_count"] == 6 and out["totals"]["total_cost"] == 1.75


async def test_cost_summary_reports_the_model_cap(mock_env):
    data = [{"providedModelName": f"m{i}", "count_count": 1} for i in range(1000)]
    with respx.mock(base_url=BASE_URL) as mock:
        m = mock.get(METRICS_PATH).mock(return_value=ok({"data": data}))
        out = await call("get_cost_summary", **WIN)
    assert json.loads(query(m.calls[0].request)["query"])["config"]["row_limit"] == 1000
    assert out["truncated"] is True and len(out["by_model"]) == 1000


# ── get_observation ──────────────────────────────────────────────────────────


async def test_get_observation_reports_more_matches_upstream(mock_env):
    rows = [obs("o1", f"t{i}") for i in range(10)]
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page(rows, cursor="more")))
        out = await call("get_observation", observation_id="o1", **WIN)
    assert len(out["observations"]) == 10 and out["truncated"] is True


async def test_get_observation_single_match_not_truncated(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([obs("o1")])))
        out = await call("get_observation", observation_id="o1", **WIN)
    assert out["truncated"] is False and out["observation"]["id"] == "o1"


async def test_get_observation_page_cap_on_empty_pages_is_not_not_found(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_PAGES", "2")
    n = iter(range(100))
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(side_effect=lambda r: ok(page([], cursor=f"c{next(n)}")))
        out = await call("get_observation", observation_id="o1", **WIN)
    assert "LANGFUSE_MCP_MAX_PAGES" in out["error"] and out["truncated"] is True
    assert "no observation" not in out["error"]


async def test_comma_keys_echo_is_bounded(mock_env):
    keys = [f"k{i}," + "x" * 250 for i in range(50)]
    out = await call("get_observation", observation_id="o1", expand_metadata=keys)
    assert "comma" in out["error"] and "and 49 more" in out["error"]
    assert len(out["error"]) < 200


# ── HTTP token ───────────────────────────────────────────────────────────────

_HTTP = {"LANGFUSE_MCP_PORT": "8512"}


@pytest.mark.parametrize("token", ["é" * 32, "tok\u00a0" + "a" * 20, "a" * 20 + "\x7f"])
def test_non_ascii_or_unprintable_token_refused(token):
    with pytest.raises(LangfuseConfigError, match="printable ASCII") as exc:
        server.load_http_config({**_HTTP, "LANGFUSE_MCP_API_TOKEN": token})
    assert token not in str(exc.value)


def test_hex_token_accepted():
    cfg = server.load_http_config({**_HTTP, "LANGFUSE_MCP_API_TOKEN": "ab" * 32})
    assert cfg is not None and cfg.token == "ab" * 32


@pytest.mark.parametrize(
    "token",
    ["short-secret", " " + "s" * 20, "s" * 20 + "\n"],
)
def test_token_never_in_a_config_error(token):
    with pytest.raises(LangfuseConfigError) as exc:
        server.load_http_config({**_HTTP, "LANGFUSE_MCP_API_TOKEN": token})
    assert token.strip() not in str(exc.value)


# ── upstream behaviour the client must not follow ─────────────────────────────


async def test_redirect_is_an_error_not_followed(mock_env):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        route = mock.get(OBS_PATH).mock(
            return_value=httpx.Response(302, headers={"Location": "http://elsewhere/"})
        )
        other = mock.get("http://elsewhere/")
        client = LangfuseClient()
        with pytest.raises(LangfuseError) as exc:
            await client.get(OBS_PATH)
        await client.close()
    assert exc.value.status_code == 302
    assert route.call_count == 1 and not other.called


async def test_logged_upstream_detail_is_capped(mock_env, capsys):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(500, text="E" * 5000))
        client = LangfuseClient()
        with pytest.raises(LangfuseError):
            await client.get(OBS_PATH)
        await client.close()
    logged = capsys.readouterr().out
    assert "E" * 500 in logged and "E" * 501 not in logged


# ── telemetry sinks ──────────────────────────────────────────────────────────


class _Span:
    def __init__(self, name, start_time):
        self.name, self.start, self.attrs, self.end_time = name, start_time, {}, None

    def set_attribute(self, k, v):
        self.attrs[k] = v

    def end(self, end_time):
        self.end_time = end_time


class _Tracer:
    def __init__(self):
        self.spans: list[_Span] = []

    def start_span(self, name, start_time):
        span = _Span(name, start_time)
        self.spans.append(span)
        return span


async def test_emit_metric_records_a_span_when_otel_is_configured(monkeypatch):
    tracer = _Tracer()
    monkeypatch.setattr(obsv, "_tracer", tracer)
    await obsv.emit_metric("langfuse_tool", {"tool": "get_trace"}, {"duration_s": 0.5})
    (span,) = tracer.spans
    assert span.name == "langfuse_tool.get_trace" and span.attrs["tool"] == "get_trace"
    assert span.end_time - span.start == pytest.approx(0.5e9, rel=0.01)


async def test_a_configured_sink_that_cannot_load_is_logged_once(monkeypatch, capsys):
    monkeypatch.setenv("INFLUXDB_URL", "http://influx.invalid:8181")
    monkeypatch.setitem(__import__("sys").modules, "influxdb_client_3", None)
    monkeypatch.setattr(obsv, "_influx_client", None)
    monkeypatch.setattr(obsv, "_warned", set())
    for _ in range(3):
        await obsv.emit_metric("langfuse_tool", {"tool": "x"}, {"duration_s": 0})
    assert capsys.readouterr().out.count("influxdb_init_failed") == 1


async def test_sink_failure_log_carries_no_exception_text(monkeypatch, capsys):
    secret = "nats://agent:s3cr3t-pass@nats.invalid:4222"

    async def refuse(url):
        raise OSError(f"could not connect to {url}")

    monkeypatch.setenv("NATS_URL", secret)
    monkeypatch.setattr(obsv, "_nats_client", None)
    monkeypatch.setattr(obsv, "_warned", set())
    fake_nats = type("nats", (), {"connect": staticmethod(refuse)})
    monkeypatch.setitem(__import__("sys").modules, "nats", fake_nats)
    await obsv.emit_metric("langfuse_tool", {"tool": "x"}, {"duration_s": 0})
    out = capsys.readouterr().out
    assert "nats_init_failed" in out and "OSError" in out
    assert "s3cr3t-pass" not in out


def test_influx_extra_provides_the_module_the_code_imports():
    text = (ROOT / "pyproject.toml").read_text()
    assert "influxdb3-python" in text and '"influxdb-client' not in text
    assert "from influxdb_client_3 import" in (ROOT / "langfuse_mcp/observability.py").read_text()


def test_telemetry_env_is_cleared_for_tests():
    import os

    for var in ("NATS_URL", "INFLUXDB_URL", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        assert var not in os.environ


# ── the compose example keeps its security settings ──────────────────────────


def test_compose_example_security_values():
    yaml = pytest.importorskip("yaml")
    svc = yaml.safe_load((ROOT / "deploy/docker-compose.langfuse-mcp.yml").read_text())
    svc = svc["services"]["langfuse-mcp"]
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["user"] == "65534:65534"
    assert all(str(p).startswith("127.0.0.1:") for p in svc["ports"])
    env = dict(e.split("=", 1) for e in svc["environment"])
    assert env["LANGFUSE_MCP_API_TOKEN"].startswith("${")  # never a literal token
    assert "*" not in env["LANGFUSE_MCP_ALLOWED_HOSTS"]
