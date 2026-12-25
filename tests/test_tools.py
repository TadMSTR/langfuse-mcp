"""The eight tools against respx-mocked Langfuse v4 read APIs."""

from __future__ import annotations

import httpx
import pytest
import respx

from langfuse_mcp.server import mcp
from langfuse_mcp.tools import _common

from .conftest import BASE_URL, METRICS_PATH, OBS_PATH, SCORES_PATH, metrics_query, obs, page, query

WIN = {"from_timestamp": "2026-12-25T00:00:00Z", "to_timestamp": "2026-12-26T00:00:00Z"}


async def call(tool: str, /, **args) -> dict:
    r = await mcp.call_tool(tool, args)
    d = r.structured_content
    return d["result"] if isinstance(d, dict) and set(d) == {"result"} else d


def ok(json):
    return httpx.Response(200, json=json)


# ── registration ──────────────────────────────────────────────────────────────


async def test_eight_read_only_tools():
    tools = {t.name: t for t in await mcp.list_tools()}
    assert sorted(tools) == [
        "get_cost_summary",
        "get_observation",
        "get_session",
        "get_trace",
        "list_generations",
        "list_scores",
        "list_sessions",
        "list_traces",
    ]
    for t in tools.values():
        assert t.annotations.read_only_hint is True, t.name
        assert t.annotations.idempotent_hint is True, t.name


# ── list_traces ───────────────────────────────────────────────────────────────


async def test_list_traces_roots_plus_one_cost_query(mock_env):
    roots = [
        obs("r1", "t1", traceName="Turn 1", tags=["cc"], sessionId="s1", userId="", latency=2.5),
        obs("r2", "t2", name="Turn 2", sessionId="", userId="u"),
    ]
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page(roots, cursor="next")))
        m = mock.get(METRICS_PATH).mock(
            return_value=ok({"data": [{"traceId": "t1", "sum_totalCost": 0.5, "count_count": 7}]})
        )
        out = await call("list_traces", name="Turn 1", user_id="u", limit=2, **WIN)
    q = query(o.calls[0].request)
    assert q["isRootObservation"] == "true" and q["userId"] == "u" and q["limit"] == "2"
    assert "traceName" in q["filter"] and "Turn 1" in q["filter"]
    assert q["fields"] == "core,basic,metrics,trace_context"
    mq = metrics_query(m.calls[0].request)
    assert mq["dimensions"] == [{"field": "traceId"}]
    assert mq["filters"][0]["value"] == ["t1", "t2"]
    assert mq["config"]["row_limit"] == 2
    t1, t2 = out["traces"]
    assert t1 == {
        "traceId": "t1",
        "traceName": "Turn 1",
        "startTime": "2026-12-25T20:00:00.000Z",
        "endTime": "2026-12-25T20:00:01.000Z",
        "latency": 2.5,
        "tags": ["cc"],
        "sessionId": "s1",
        "userId": None,
        "environment": None,
        "totalCost": 0.5,
        "observationCount": 7,
    }
    assert t2["traceName"] == "Turn 2" and t2["totalCost"] is None and t2["sessionId"] is None
    assert out["truncated"] is True and out["cursor"] == "next" and out["count"] == 2
    assert out["window"] == {"from": "2026-12-25T00:00:00.000Z", "to": "2026-12-26T00:00:00.000Z"}


async def test_list_traces_empty_skips_metrics_and_states_default_window(mock_env):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([])))
        m = mock.get(METRICS_PATH)
        out = await call("list_traces")
    assert not m.called
    assert out["traces"] == [] and out["truncated"] is False and "cursor" not in out
    assert out["window"]["defaulted"] is True


async def test_list_traces_resumes_from_cursor(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([])))
        await call("list_traces", cursor="abc", **WIN)
    assert query(o.calls[0].request)["cursor"] == "abc"


async def test_list_traces_bad_ids_refused_without_a_request(mock_env):
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        route = mock.get(OBS_PATH)
        assert "Invalid session_id" in (await call("list_traces", session_id="a\tb"))["error"]
        assert "Invalid user_id" in (await call("list_traces", user_id="x\n"))["error"]
    assert not route.called


# ── get_trace ─────────────────────────────────────────────────────────────────


async def test_get_trace_builds_the_tree_and_cuts_io(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_IO_CHARS", "5")
    rows = [  # newest first, as v2 returns them
        obs("g2", parent="s1", type="GENERATION", startTime="2026-12-25T20:00:03Z", totalCost=0.2),
        obs("g1", parent="s1", type="GENERATION", startTime="2026-12-25T20:00:02Z", totalCost=0.1),
        obs("orphan", parent="gone", startTime="2026-12-25T20:00:04Z"),
        obs("s1", parent="root", startTime="2026-12-25T20:00:01Z", inputPrice="0.000005"),
        obs(
            "root",
            startTime="2026-12-25T20:00:00Z",
            isRootObservation=True,
            traceName="Turn 1",
            tags=["cc"],
            input="0123456789",
            output="ok",
        ),
    ]
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page(rows)))
        out = await call("get_trace", trace_id="t1", **WIN)
    q = query(o.calls[0].request)
    assert q["traceId"] == "t1" and "io" in q["fields"] and "metadata" in q["fields"]
    assert q["limit"] == "100"
    assert out["trace_name"] == "Turn 1" and out["tags"] == ["cc"]
    assert out["observation_count"] == 5
    assert out["total_cost"] == pytest.approx(0.3)
    root, orphan = out["tree"]
    assert (root["id"], orphan["id"]) == ("root", "orphan")
    assert root["input"] == "01234" and root["input_truncated_chars"] == 5
    assert root["output"] == "ok" and "output_truncated_chars" not in root
    (s1,) = root["children"]
    assert s1["inputPrice"] == 0.000005
    assert [g["id"] for g in s1["children"]] == ["g1", "g2"]  # oldest first


async def test_get_trace_not_in_window(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([])))
        out = await call("get_trace", trace_id="t1")
    assert "no observations for trace 't1'" in out["error"]
    assert out["window"]["defaulted"] is True


async def test_get_trace_without_a_root_uses_first_row(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([obs("a", traceName="T")])))
        out = await call("get_trace", trace_id="t1")
    assert out["trace_name"] == "T"


async def test_get_trace_truncated_at_page_cap(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_PAGES", "1")
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([obs("a")], cursor="more")))
        out = await call("get_trace", trace_id="t1")
    assert out["truncated"] is True and out["cursor"] == "more"


async def test_get_trace_bad_id(mock_env):
    assert "Invalid trace_id" in (await call("get_trace", trace_id="x\x00"))["error"]
    assert "Invalid trace_id" in (await call("get_trace", trace_id=""))["error"]


async def test_get_trace_upstream_error_is_an_envelope(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(500, json={"error": "boom"}))
        out = await call("get_trace", trace_id="t1")
    assert out == {"error": "Langfuse error 500: Internal Server Error"}


# ── get_observation ───────────────────────────────────────────────────────────


async def test_get_observation_filters_on_id_and_returns_full_content(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_OBSERVATION_CHARS", "4")
    row = obs(
        "o1",
        input="abcdefgh",
        output="xy",
        metadata={"short": "v", "long": "z" * 200, "n": 3},
        totalPrice="1.5",
    )
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([row])))
        out = await call(
            "get_observation", observation_id="o1", trace_id="t1", expand_metadata=["a", "b"], **WIN
        )
    q = query(o.calls[0].request)
    assert '"column": "id"' in q["filter"] and '"value": "o1"' in q["filter"]
    assert q["traceId"] == "t1" and q["expandMetadata"] == "a,b"
    # io in the field set is what makes Langfuse read metadata from its full table
    assert {"io", "metadata"} <= set(q["fields"].split(","))
    ob = out["observation"]
    assert ob["input"] == "abcd" and ob["input_truncated_chars"] == 4 and ob["output"] == "xy"
    assert ob["totalPrice"] == 1.5
    assert ob["metadata_possibly_truncated"] == ["long"]


async def test_get_observation_without_expand_sends_none(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([obs("o1", metadata={"k": "v"})])))
        out = await call("get_observation", observation_id="o1")
    assert "expandMetadata" not in query(o.calls[0].request)
    assert "traceId" not in query(o.calls[0].request)
    assert "metadata_possibly_truncated" not in out["observation"]


async def test_get_observation_matches_in_two_traces(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([obs("o1", "t1"), obs("o1", "t2")])))
        out = await call("get_observation", observation_id="o1")
    assert [r["traceId"] for r in out["observations"]] == ["t1", "t2"]


async def test_get_observation_not_found(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=ok(page([])))
        out = await call("get_observation", observation_id="o1")
    assert "no observation 'o1'" in out["error"] and "window" in out


@pytest.mark.parametrize(
    ("args", "msg"),
    [
        ({"observation_id": "o\u202e1"}, "Invalid observation_id"),
        ({"observation_id": "o1", "trace_id": "t\n"}, "Invalid trace_id"),
        ({"observation_id": "o1", "expand_metadata": ["a,b"]}, "comma"),
    ],
)
async def test_get_observation_bad_arguments(mock_env, args, msg):
    assert msg in (await call("get_observation", **args))["error"]


async def test_get_observation_bad_window(mock_env):
    out = await call("get_observation", observation_id="o1", from_timestamp="nope")
    assert "from_timestamp" in out["error"]


# ── list_generations / get_cost_summary ───────────────────────────────────────


async def test_list_generations(mock_env):
    row = obs("g1", type="GENERATION", inputPrice="0.000003", outputPrice=None, totalPrice="x")
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([row])))
        out = await call("list_generations", model="claude-opus-5-5", **WIN)
    q = query(o.calls[0].request)
    assert q["type"] == "GENERATION" and "usage" in q["fields"] and "model" in q["fields"]
    assert '"column": "model"' in q["filter"]
    (g,) = out["data"]
    assert g["inputPrice"] == 0.000003 and g["outputPrice"] is None and g["totalPrice"] is None
    assert out["count"] == 1 and out["truncated"] is False


async def test_list_generations_no_model_no_filter(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page([])))
        await call("list_generations")
    assert "filter" not in query(o.calls[0].request)


async def test_list_generations_error_envelope(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(404, json={"message": "gone"}))
        assert (await call("list_generations"))["error"] == "Langfuse error 404: Not Found"


async def test_cost_summary_is_one_metrics_query(mock_env):
    data = [
        {
            "providedModelName": "opus",
            "count_count": 3,
            "sum_inputTokens": 1000,
            "sum_outputTokens": 10,
            "sum_totalTokens": 1010,
            "sum_totalCost": 0.12345678,
        },
        {"providedModelName": None, "count_count": 2, "sum_totalCost": 0},
    ]
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        o = mock.get(OBS_PATH)
        m = mock.get(METRICS_PATH).mock(return_value=ok({"data": data}))
        out = await call("get_cost_summary", model="opus", **WIN)
    assert not o.called and m.call_count == 1
    mq = metrics_query(m.calls[0].request)
    assert mq["view"] == "observations" and mq["dimensions"] == [{"field": "providedModelName"}]
    assert {f["column"] for f in mq["filters"]} == {"type", "providedModelName"}
    assert {x["measure"] for x in mq["metrics"]} == {
        "count",
        "inputTokens",
        "outputTokens",
        "totalTokens",
        "totalCost",
    }
    assert out["by_model"]["opus"] == {
        "call_count": 3,
        "input_tokens": 1000,
        "output_tokens": 10,
        "total_tokens": 1010,
        "total_cost": 0.123457,
    }
    assert out["by_model"]["(no model)"]["call_count"] == 2
    assert out["truncated"] is False
    assert out["totals"] == {
        "call_count": 5,
        "input_tokens": 1000,
        "output_tokens": 10,
        "total_tokens": 1010,
        "total_cost": 0.123457,
    }


async def test_cost_summary_default_window_is_seven_days(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        m = mock.get(METRICS_PATH).mock(return_value=ok({"data": []}))
        out = await call("get_cost_summary")
    mq = metrics_query(m.calls[0].request)
    assert [f["column"] for f in mq["filters"]] == ["type"]
    assert out["window"]["defaulted"] is True and out["totals"]["total_cost"] == 0


async def test_cost_summary_error_envelope(mock_env):
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(METRICS_PATH).mock(return_value=httpx.Response(400, json={"message": "bad"}))
        assert "400" in (await call("get_cost_summary"))["error"]


# ── sessions ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("order_by", "field"),
    [("count", "count_count"), ("cost", "sum_totalCost"), ("traces", "uniq_traceId")],
)
async def test_list_sessions_is_a_top_n(mock_env, order_by, field):
    data = [
        {"sessionId": "s1", "count_count": 9, "sum_totalCost": 1.0, "uniq_traceId": 3},
        {"sessionId": None, "count_count": 4},
    ]
    with respx.mock(base_url=BASE_URL) as mock:
        m = mock.get(METRICS_PATH).mock(return_value=ok({"data": data}))
        out = await call("list_sessions", order_by=order_by, limit=5)
    mq = metrics_query(m.calls[0].request)
    assert mq["dimensions"] == [{"field": "sessionId"}]
    assert mq["config"] == {"row_limit": 5}  # high-cardinality: explicit row limit
    assert mq["orderBy"] == [{"field": field, "direction": "desc"}]
    assert out["sessions"] == [
        {"session_id": "s1", "traces": 3, "observations": 9, "total_cost": 1.0}
    ]
    assert out["order_by"] == order_by and out["window"]["defaulted"] is True


async def test_list_sessions_error_envelope(mock_env):
    out = await call("list_sessions", from_timestamp="x")
    assert "from_timestamp" in out["error"]


async def test_get_session_oldest_first_with_cut_io(mock_env, monkeypatch):
    monkeypatch.setenv("LANGFUSE_MCP_MAX_IO_CHARS", "3")
    rows = [
        obs("r2", "t2", startTime="2026-12-25T20:05:00Z", traceName="Turn 2", input="abcdef"),
        obs("r1", "t1", startTime="2026-12-25T20:00:00Z", traceName="Turn 1", metadata={"k": 1}),
    ]
    with respx.mock(base_url=BASE_URL) as mock:
        o = mock.get(OBS_PATH).mock(return_value=ok(page(rows)))
        out = await call("get_session", session_id="s-1", **WIN)
    q = query(o.calls[0].request)
    assert q["sessionId"] == "s-1" and q["isRootObservation"] == "true"
    assert [t["traceId"] for t in out["traces"]] == ["t1", "t2"]
    assert out["traces"][1]["input"] == "abc" and out["traces"][1]["input_truncated_chars"] == 3
    assert "metadata" not in out["traces"][0]
    assert out["session_id"] == "s-1" and out["count"] == 2


async def test_get_session_bad_id_and_error(mock_env):
    assert "Invalid session_id" in (await call("get_session", session_id=""))["error"]
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(OBS_PATH).mock(return_value=httpx.Response(503, text="down"))
        assert "503" in (await call("get_session", session_id="s1"))["error"]


# ── scores ────────────────────────────────────────────────────────────────────


async def test_list_scores_v3(mock_env):
    score = {"id": "sc1", "name": "acc", "value": True, "dataType": "BOOLEAN"}
    with respx.mock(base_url=BASE_URL) as mock:
        s = mock.get(SCORES_PATH).mock(
            side_effect=[ok(page([score], cursor="c1")), ok({"data": [], "meta": {"limit": 1}})]
        )
        out = await call("list_scores", name="acc,tox", trace_id="t1", limit=1, **WIN)
    q = query(s.calls[0].request)
    assert q["fields"] == "details,subject" and q["name"] == "acc,tox" and q["traceId"] == "t1"
    assert q["fromTimestamp"] == "2026-12-25T00:00:00.000Z"
    assert out["data"] == [score] and out["truncated"] is True and out["cursor"] == "c1"


async def test_list_scores_empty_has_no_cursor_key(mock_env):
    """Scores v3 omits meta.cursor entirely on an empty result (measured on Langfuse 4.82.0)."""
    with respx.mock(base_url=BASE_URL) as mock:
        s = mock.get(SCORES_PATH).mock(return_value=ok({"data": [], "meta": {"limit": 20}}))
        out = await call("list_scores")
    q = query(s.calls[0].request)
    assert "name" not in q and "traceId" not in q
    assert out["data"] == [] and out["count"] == 0 and out["truncated"] is False
    assert "cursor" not in out


async def test_list_scores_bad_trace_and_error(mock_env):
    assert "Invalid trace_id" in (await call("list_scores", trace_id="a\nb"))["error"]
    with respx.mock(base_url=BASE_URL) as mock:
        mock.get(SCORES_PATH).mock(return_value=httpx.Response(400, json={"error": "bad"}))
        assert "400" in (await call("list_scores"))["error"]


# ── config error inside a tool ────────────────────────────────────────────────


async def test_missing_keys_is_an_envelope(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("LOG_FILE", "")
    out = await call("list_traces")
    assert "LANGFUSE_PUBLIC_KEY" in out["error"]


# ── helpers ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (True, None), (2, 2.0), ("0.5", 0.5), ("x", None), ([], None)],
)
def test_number(value, expected):
    assert _common.number(value) == expected


def test_possibly_cut_metadata_ignores_non_dicts():
    assert _common.possibly_cut_metadata({"metadata": "x" * 200}) == []
    assert _common.possibly_cut_metadata({}) == []
