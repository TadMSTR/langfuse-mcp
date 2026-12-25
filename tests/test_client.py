"""
Tests for LangfuseClient — auth, error handling, the v4 path allowlist, cursor paging,
time windows and the env limits.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from langfuse_mcp import client as c
from langfuse_mcp.client import LangfuseClient, LangfuseConfigError, LangfuseError

from .conftest import (
    BASE_URL,
    METRICS_PATH,
    OBS_PATH,
    PUBLIC_KEY,
    SECRET_KEY,
    metrics_query,
    obs,
    page,
    query,
)

WINDOW = c.Window(
    datetime(2026, 12, 25, 20, tzinfo=UTC), datetime(2026, 12, 25, 21, tzinfo=UTC), False
)

# ── auth and construction ─────────────────────────────────────────────────────


async def test_basic_auth_sent(mock_env):
    expected = "Basic " + base64.b64encode(f"{PUBLIC_KEY}:{SECRET_KEY}".encode()).decode()
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([])))
        client = LangfuseClient()
        await client.get(OBS_PATH)
        assert route.calls[0].request.headers["authorization"] == expected
        await client.close()


async def test_trust_env_false_and_no_redirects(mock_env):
    client = LangfuseClient()
    assert client._http.trust_env is False
    assert client._http.follow_redirects is False
    await client.close()


@pytest.mark.parametrize("var", ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"])
def test_missing_key_raises_config_error(mock_env, monkeypatch, var):
    monkeypatch.delenv(var)
    with pytest.raises(LangfuseConfigError, match=var):
        LangfuseClient()


def test_get_client_is_a_singleton(mock_env):
    assert c.get_client() is c.get_client()


# ── errors and the path allowlist ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "body", "text", "reason"),
    [
        (404, {"error": "not found here"}, "not found here", "Not Found"),
        (400, {"message": "Invalid metric"}, "Invalid metric", "Bad Request"),
        (500, None, "boom: clickhouse at 10.0.0.5", "Internal Server Error"),
    ],
)
async def test_http_errors_raise_status_not_upstream_text(
    mock_env, capsys, status, body, text, reason
):
    """The caller gets the status and reason phrase; Langfuse's own text goes to the log."""
    with respx.mock(base_url=BASE_URL) as mock:
        resp = httpx.Response(status, json=body) if body else httpx.Response(status, text=text)
        mock.get(OBS_PATH).mock(return_value=resp)
        client = LangfuseClient()
        with pytest.raises(LangfuseError) as exc:
            await client.get(OBS_PATH)
        assert exc.value.status_code == status
        assert str(exc.value) == f"Langfuse error {status}: {reason}"
        assert text not in str(exc.value)
        assert text in capsys.readouterr().out  # logged for the operator
        await client.close()


async def test_non_json_reply_raises(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(200, text="<html>"))
        client = LangfuseClient()
        with pytest.raises(LangfuseError, match="non-JSON"):
            await client.get(OBS_PATH)
        await client.close()


@pytest.mark.parametrize(
    "path",
    [
        "/api/public/traces",
        "/api/public/observations",
        "/api/public/sessions",
        "/api/public/scores",
        "/api/public/v2/scores",
        "/api/public/metrics",
        "/api/public/v2/observations/x",
    ],
)
async def test_v1_and_unknown_paths_refused_before_any_request(mock_env, path):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        route = mock.get(path)
        client = LangfuseClient()
        with pytest.raises(LangfuseConfigError, match="not a v4 read path"):
            await client.get(path)
        assert not route.called
        await client.close()


async def test_params_encoded_not_interpolated(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([])))
        client = LangfuseClient()
        await client.get(OBS_PATH, params={"traceId": "t1&injected=x"})
        q = query(route.calls[0].request)
        assert "injected" not in q and q["traceId"] == "t1&injected=x"
        await client.close()


# ── cursor paging ─────────────────────────────────────────────────────────────


async def test_follows_cursor_through_an_empty_page(mock_env):
    """An empty page with a cursor is not the end (upstream contract)."""
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.get(OBS_PATH).mock(
            side_effect=[
                httpx.Response(200, json=page([obs("a")], cursor="c1")),
                httpx.Response(200, json=page([], cursor="c2")),
                httpx.Response(200, json=page([obs("b")])),
            ]
        )
        client = LangfuseClient()
        p = await client.observations(WINDOW, fields="core", limit=100)
        assert [r["id"] for r in p.rows] == ["a", "b"]
        assert p.truncated is False and p.cursor is None and p.pages == 3
        assert "cursor" not in query(route.calls[0].request)
        assert query(route.calls[1].request)["cursor"] == "c1"
        assert query(route.calls[2].request)["cursor"] == "c2"
        await client.close()


async def test_null_cursor_ends(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(
            return_value=httpx.Response(200, json={"data": [obs("a")], "meta": {"cursor": None}})
        )
        client = LangfuseClient()
        p = await client.observations(WINDOW, fields="core", limit=10)
        assert len(p.rows) == 1 and not p.truncated
        await client.close()


async def test_repeated_cursor_raises_instead_of_looping(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([], cursor="same")))
        client = LangfuseClient()
        with pytest.raises(LangfuseError, match="same cursor twice"):
            await client.observations(WINDOW, fields="core", limit=10)
        await client.close()


async def test_stops_at_limit_and_reports_the_cursor(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.get(OBS_PATH).mock(
            side_effect=[
                httpx.Response(200, json=page([obs("a"), obs("b")], cursor="c1")),
                httpx.Response(200, json=page([obs("c")], cursor="c2")),
            ]
        )
        client = LangfuseClient()
        p = await client.observations(WINDOW, fields="core", limit=3)
        assert len(p.rows) == 3 and p.truncated and p.cursor == "c2"
        # the second request asks only for what is still missing
        assert query(route.calls[1].request)["limit"] == "1"
        await client.close()


async def test_page_cap_reports_truncated(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_PAGES", "2")
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(
            side_effect=[
                httpx.Response(200, json=page([obs("a")], cursor="c1")),
                httpx.Response(200, json=page([obs("b")], cursor="c2")),
            ]
        )
        client = LangfuseClient()
        p = await client.observations(WINDOW, fields="core", limit=5000)
        assert p.pages == 2 and p.truncated and p.cursor == "c2"
        await client.close()


@pytest.mark.parametrize(
    "body",
    [
        {"meta": {}},
        {"data": {}, "meta": {}},
        {"data": []},
        {"data": [], "meta": []},
        {"data": [], "meta": {"cursor": 5}},
        {"data": [], "meta": {"cursor": ""}},
        [],
    ],
)
async def test_wrong_page_shape_fails_closed(mock_env, body):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=body))
        client = LangfuseClient()
        with pytest.raises(LangfuseError, match="unexpected"):
            await client.observations(WINDOW, fields="core", limit=10)
        await client.close()


async def test_observation_params(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([])))
        client = LangfuseClient()
        await client.observations(
            WINDOW,
            fields="core,io",
            limit=5000,
            filters=[{"column": "id", "value": "x"}],
            traceId="t1",
            sessionId=None,
        )
        q = query(route.calls[0].request)
        assert q["fromStartTime"] == "2026-12-25T20:00:00.000Z"
        assert q["toStartTime"] == "2026-12-25T21:00:00.000Z"
        assert q["fields"] == "core,io" and q["traceId"] == "t1"
        assert q["limit"] == "1000"  # the v2 maximum
        assert "sessionId" not in q
        assert q["filter"] == '[{"column": "id", "value": "x"}]'
        await client.close()


async def test_metrics_sends_one_json_query(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        route = mock.get(METRICS_PATH).mock(
            return_value=httpx.Response(200, json={"data": [{"count_count": 3}, "junk"]})
        )
        client = LangfuseClient()
        rows = await client.metrics({"view": "observations"})
        assert rows == [{"count_count": 3}]
        assert metrics_query(route.calls[0].request) == {"view": "observations"}
        await client.close()


async def test_metrics_wrong_shape_raises(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(METRICS_PATH).mock(return_value=httpx.Response(200, json={"rows": []}))
        client = LangfuseClient()
        with pytest.raises(LangfuseError, match="unexpected"):
            await client.metrics({})
        await client.close()


# ── windows and limits ────────────────────────────────────────────────────────


def test_window_defaults_end_now_and_says_so():
    w = c.resolve_window(None, None, timedelta(hours=2))
    assert w.defaulted and w.end - w.start == timedelta(hours=2)
    assert abs((datetime.now(UTC) - w.end).total_seconds()) < 5
    assert w.as_dict()["defaulted"] is True


def test_window_explicit_is_not_defaulted_and_naive_is_utc():
    w = c.resolve_window("2026-12-01T00:00:00", "2026-12-02T00:00:00+01:00", timedelta(1))
    assert not w.defaulted and "defaulted" not in w.as_dict()
    assert w.as_dict() == {"from": "2026-12-01T00:00:00.000Z", "to": "2026-12-01T23:00:00.000Z"}


def test_window_only_start_given_ends_now():
    w = c.resolve_window("2026-12-01T00:00:00Z", None, timedelta(1))
    assert w.defaulted and w.start == datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("frm", "to", "msg"),
    [
        ("yesterday", None, "from_timestamp"),
        (None, "soon", "to_timestamp"),
        ("2026-12-02T00:00:00Z", "2026-12-01T00:00:00Z", "must be before"),
        ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z", "must be before"),
    ],
)
def test_bad_windows_refused(frm, to, msg):
    with pytest.raises(LangfuseConfigError, match=msg):
        c.resolve_window(frm, to, timedelta(1))


@pytest.mark.parametrize(
    ("fn", "var", "default"),
    [
        (c.max_pages, "LANGFUSE_MCP_MAX_PAGES", 20),
        (c.max_io_chars, "LANGFUSE_MCP_MAX_IO_CHARS", 2000),
        (c.max_observation_chars, "LANGFUSE_MCP_MAX_OBSERVATION_CHARS", 100_000),
    ],
)
def test_env_limits(monkeypatch, fn, var, default):
    monkeypatch.delenv(var, raising=False)
    assert fn() == default
    monkeypatch.setenv(var, " 7 ")
    assert fn() == 7
    monkeypatch.setenv(var, "lots")
    with pytest.raises(LangfuseConfigError, match=var):
        fn()
    monkeypatch.setenv(var, "-1")
    with pytest.raises(LangfuseConfigError, match="minimum"):
        fn()


def test_max_pages_minimum_is_one(monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_PAGES", "0")
    with pytest.raises(LangfuseConfigError, match="minimum of 1"):
        c.max_pages()
