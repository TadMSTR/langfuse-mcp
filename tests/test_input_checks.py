"""Free-text arguments, cursors and echoed values: checked before any upstream request."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from langfuse_mcp.tools import _common

from .conftest import BASE_URL, METRICS_PATH, OBS_PATH, SCORES_PATH, metrics_query, obs, page, query
from .test_tools import WIN, call

# Every tool argument that carries caller text upstream, other than the ids check_id covers.
TEXT_ARGS = [
    ("list_traces", "name", {}),
    ("list_generations", "model", {}),
    ("get_cost_summary", "model", {}),
    ("list_scores", "name", {}),
]
CURSOR_TOOLS = [
    ("list_traces", {}),
    ("list_generations", {}),
    ("get_session", {"session_id": "s1"}),
    ("list_scores", {}),
]

BAD_TEXT = [
    "a\nb",  # Cc: line feed
    "a\rb",  # Cc: carriage return
    "a\x00b",  # Cc: NUL
    "a\x1bb",  # Cc: escape
    "a\x85b",  # Cc: next line (C1)
    "a\u202eb",  # Cf: right-to-left override
    "a\u200bb",  # Cf: zero-width space
    "a\ufeffb",  # Cf: byte order mark
    "a\ud800b",  # Cs: lone surrogate; no query parameter can encode it
    "\udfff",  # Cs: lone low surrogate
    "x" * (_common.MAX_TEXT_CHARS + 1),
]
BAD_CURSOR = ["a b", "a\nb", "é", "a\u202eb", "x" * 4097]


def _no_upstream(mock):
    return [mock.get(p) for p in (OBS_PATH, METRICS_PATH, SCORES_PATH)]


@pytest.mark.parametrize(("tool", "arg", "extra"), TEXT_ARGS)
@pytest.mark.parametrize("value", BAD_TEXT)
async def test_bad_text_refused_without_a_request(mock_env, tool, arg, extra, value):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        routes = _no_upstream(mock)
        out = await call(tool, **{arg: value}, **extra)
    assert f"Invalid {arg}" in out["error"]
    assert not any(r.called for r in routes)
    assert len(out["error"]) < 200  # the refused value is quoted cut, never whole


@pytest.mark.parametrize(("tool", "extra"), CURSOR_TOOLS)
@pytest.mark.parametrize("value", BAD_CURSOR)
async def test_bad_cursor_refused_without_a_request(mock_env, tool, extra, value):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        routes = _no_upstream(mock)
        out = await call(tool, cursor=value, **extra)
    assert "Invalid cursor" in out["error"]
    assert not any(r.called for r in routes)


# The control: the same calls with ordinary values reach Langfuse, value intact. Without it,
# a check that refused everything would pass the tables above.
GOOD_TEXT = "Claude Code turn: café / opus-5.5 (v2) [x]"


@pytest.mark.parametrize(("tool", "arg", "extra"), TEXT_ARGS)
async def test_good_text_reaches_upstream(mock_env, tool, arg, extra):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        o = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([])))
        m = mock.get(METRICS_PATH).mock(return_value=httpx.Response(200, json={"data": []}))
        s = mock.get(SCORES_PATH).mock(return_value=httpx.Response(200, json=page([])))
        out = await call(tool, **{arg: GOOD_TEXT}, **extra)
    assert "error" not in out
    sent = [query(r.calls[0].request) for r in (o, m, s) if r.called]
    # JSON filters carry it escaped (json.dumps is ASCII-only); plain params carry it as is.
    forms = (GOOD_TEXT, json.dumps(GOOD_TEXT)[1:-1])
    assert sent and any(f in v for q in sent for v in q.values() for f in forms)


@pytest.mark.parametrize(("tool", "extra"), CURSOR_TOOLS)
async def test_good_cursor_reaches_upstream(mock_env, tool, extra):
    cursor = "eyJsYXN0IjoiMjAyNi0xMi0yNVQyMDowMDowMFoifQ=="
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        o = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([])))
        s = mock.get(SCORES_PATH).mock(return_value=httpx.Response(200, json=page([])))
        out = await call(tool, cursor=cursor, **WIN, **extra)
    assert "error" not in out
    (route,) = [r for r in (o, s) if r.called]
    assert query(route.calls[0].request)["cursor"] == cursor


async def test_empty_text_is_no_filter(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([])))
        out = await call("list_generations", model="", cursor="")
    assert "error" not in out
    q = query(o.calls[0].request)
    assert "filter" not in q and "cursor" not in q


@pytest.mark.parametrize("key", BAD_TEXT)
async def test_get_observation_bad_expand_key(mock_env, key):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        route = mock.get(OBS_PATH)
        out = await call("get_observation", observation_id="o1", expand_metadata=[key])
    assert "Invalid expand_metadata key" in out["error"]
    assert not route.called


async def test_get_observation_expand_key_count_capped(mock_env):
    keys = [f"k{i}" for i in range(_common.MAX_EXPAND_KEYS + 1)]
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        route = mock.get(OBS_PATH)
        out = await call("get_observation", observation_id="o1", expand_metadata=keys)
    assert f"at most {_common.MAX_EXPAND_KEYS} keys" in out["error"]
    assert not route.called


async def test_get_observation_expand_keys_at_cap_pass(mock_env):
    keys = [f"k{i}" for i in range(_common.MAX_EXPAND_KEYS)]
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page([obs("o1")])))
        out = await call("get_observation", observation_id="o1", expand_metadata=keys)
    assert "observation" in out
    assert query(o.calls[0].request)["expandMetadata"] == ",".join(keys)


# ── echoed values are bounded ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        # ids up to the length cap, refused for a control character: quoted cut
        ("get_trace", {"trace_id": "x" * 250 + "\n"}),
        ("list_traces", {"user_id": "u" * 250 + "\n"}),
        ("list_traces", {"from_timestamp": "n" * 5000}),
        ("get_observation", {"observation_id": "o1", "to_timestamp": "z" * 5000}),
    ],
)
async def test_refused_values_are_echoed_cut(mock_env, tool, args):
    out = await call(tool, **args)
    assert "error" in out and len(out["error"]) < 300
    assert "5000 characters" in out["error"] or "..." in out["error"]
    assert "x" * 65 not in out["error"] and "u" * 65 not in out["error"]


def test_echo_short_value_is_whole():
    assert _common.echo("abc") == "'abc'"


# ── list_traces cost lookup is chunked ────────────────────────────────────────


async def test_list_traces_cost_lookup_chunked(mock_env):
    n = 2 * 100 + 50
    roots = [obs(f"r{i}", f"t{i:04d}") for i in range(n)]

    def costs(request):
        ids = metrics_query(request)["filters"][0]["value"]
        rows = [{"traceId": t, "sum_totalCost": 1.0, "count_count": 1} for t in ids]
        return httpx.Response(200, json={"data": rows})

    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(200, json=page(roots)))
        m = mock.get(METRICS_PATH).mock(side_effect=costs)
        out = await call("list_traces", limit=1000)
    chunks = [metrics_query(c.request)["filters"][0]["value"] for c in m.calls]
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert [t for c in chunks for t in c] == sorted(f"t{i:04d}" for i in range(n))
    for c in m.calls:
        assert len(str(c.request.url)) < 16 * 1024
        assert metrics_query(c.request)["config"]["row_limit"] == len(
            metrics_query(c.request)["filters"][0]["value"]
        )
    assert all(t["totalCost"] == 1.0 for t in out["traces"]) and out["count"] == n
