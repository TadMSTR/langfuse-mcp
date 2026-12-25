"""Tools: list_generations, get_cost_summary."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Annotated

import structlog
from pydantic import Field

from ..client import LangfuseConfigError, LangfuseError, get_client, resolve_window
from ..observability import emit_metric
from ._common import (
    READ_ONLY,
    Cursor,
    FromTimestamp,
    ToTimestamp,
    cast_prices,
    check_filters,
    check_resume,
    page_meta,
    tool_error,
)

log = structlog.get_logger(__name__)

LIST_WINDOW = timedelta(hours=24)
COST_WINDOW = timedelta(days=7)
# Model groups per get_cost_summary query, and the key for generations with no model name.
COST_MODEL_ROWS = 1000
NO_MODEL = "(no model)"

_GENERATION = {"type": "string", "column": "type", "operator": "=", "value": "GENERATION"}


def register(mcp) -> None:
    @mcp.tool(annotations=READ_ONLY)
    async def list_generations(
        from_timestamp: FromTimestamp = None,
        to_timestamp: ToTimestamp = None,
        model: Annotated[
            str | None, Field(description="Exact model name, e.g. 'claude-opus-5-5'.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=1000)] = 20,
        cursor: Cursor = None,
    ) -> dict:
        """List LLM generation observations, newest first.

        Window: the defaults are the last 24 hours, and the window used is in the
        response.

        Each row has id, traceId, name, startTime, model, usageDetails (including cache
        tokens), inputUsage/outputUsage/totalUsage, costDetails, inputCost/outputCost/
        totalCost, prices (numbers, or null when the model has no price), latency and
        timeToFirstToken. No input/output: use get_observation for that.

        Returns ``{"data", "count", "window", "truncated", "cursor"?}``. When truncated,
        pass cursor back with window.from and window.to as from_timestamp and
        to_timestamp to read the next page: a cursor is only valid for its window.
        """
        if err := check_filters((("model", model),), cursor):
            return {"error": err}
        if err := check_resume(cursor, from_timestamp, to_timestamp):
            return {"error": err}
        try:
            client = get_client()
            window = resolve_window(from_timestamp, to_timestamp, LIST_WINDOW)
            filters = (
                [{"type": "string", "column": "model", "operator": "=", "value": model}]
                if model
                else None
            )
            t0 = time.perf_counter()
            page = await client.observations(
                window,
                fields="core,basic,model,usage,metrics",
                limit=limit,
                cursor=cursor,
                filters=filters,
                type="GENERATION",
            )
            rows = [cast_prices(dict(r)) for r in page.rows]
            duration = time.perf_counter() - t0
            log.info("list_generations", count=len(rows), duration_s=round(duration, 3))
            await emit_metric(
                "langfuse_tool",
                {"tool": "list_generations"},
                {"duration_s": duration, "count": len(rows)},
            )
            return {"data": rows, "count": len(rows), **page_meta(page, window)}
        except (LangfuseError, LangfuseConfigError) as e:
            return tool_error("list_generations", e)

    @mcp.tool(annotations=READ_ONLY)
    async def get_cost_summary(
        from_timestamp: FromTimestamp = None,
        to_timestamp: ToTimestamp = None,
        model: Annotated[str | None, Field(description="Limit to one model name.")] = None,
    ) -> dict:
        """Total LLM cost and tokens for a window, and the same per model.

        One Langfuse Metrics API query over every generation in the window, grouped by
        model and capped at 1000 model groups, most expensive first; truncated: true
        means the cap was reached and the cheapest groups (and their share of the
        totals) may be missing. Generations with no model name are grouped as
        "(no model)". Window: the defaults are the last 7 days.

        input_tokens counts every input token, cache reads and cache writes included
        (Langfuse's inputTokens measure). Metrics has no separate cache measure; for a
        breakdown, sum usageDetails from list_generations over a small window.

        Returns ``{"by_model": {<model>: {"call_count", "input_tokens", "output_tokens",
        "total_tokens", "total_cost"}}, "totals": {...}, "window", "truncated"}``.
        """
        if err := check_filters((("model", model),)):
            return {"error": err}
        try:
            client = get_client()
            window = resolve_window(from_timestamp, to_timestamp, COST_WINDOW)
            filters = [_GENERATION]
            if model:
                filters.append(
                    {
                        "type": "string",
                        "column": "providedModelName",
                        "operator": "=",
                        "value": model,
                    }
                )
            t0 = time.perf_counter()
            rows = await client.metrics(
                {
                    "view": "observations",
                    "metrics": [
                        {"measure": "count", "aggregation": "count"},
                        {"measure": "inputTokens", "aggregation": "sum"},
                        {"measure": "outputTokens", "aggregation": "sum"},
                        {"measure": "totalTokens", "aggregation": "sum"},
                        {"measure": "totalCost", "aggregation": "sum"},
                    ],
                    "dimensions": [{"field": "providedModelName"}],
                    "filters": filters,
                    "fromTimestamp": window.as_dict()["from"],
                    "toTimestamp": window.as_dict()["to"],
                    "orderBy": [{"field": "sum_totalCost", "direction": "desc"}],
                    "config": {"row_limit": COST_MODEL_ROWS},
                }
            )
            by_model: dict[str, dict] = {}
            for r in rows:
                # An unset and an empty model name are one group. Groups that land on the
                # same key are summed, never overwritten, so the totals stay whole.
                key = str(r.get("providedModelName") or NO_MODEL)
                m = by_model.setdefault(
                    key,
                    {
                        "call_count": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "total_cost": 0.0,
                    },
                )
                m["call_count"] += int(r.get("count_count") or 0)
                m["input_tokens"] += int(r.get("sum_inputTokens") or 0)
                m["output_tokens"] += int(r.get("sum_outputTokens") or 0)
                m["total_tokens"] += int(r.get("sum_totalTokens") or 0)
                m["total_cost"] = round(m["total_cost"] + float(r.get("sum_totalCost") or 0), 6)
            totals = {
                key: sum(m[key] for m in by_model.values())
                for key in ("call_count", "input_tokens", "output_tokens", "total_tokens")
            }
            totals["total_cost"] = round(sum(m["total_cost"] for m in by_model.values()), 6)
            duration = time.perf_counter() - t0
            log.info(
                "get_cost_summary",
                models=len(by_model),
                total_calls=totals["call_count"],
                grand_cost=totals["total_cost"],
                duration_s=round(duration, 3),
            )
            await emit_metric(
                "langfuse_tool",
                {"tool": "get_cost_summary"},
                {
                    "duration_s": duration,
                    "total_calls": totals["call_count"],
                    "grand_cost": totals["total_cost"],
                },
            )
            # The Metrics query returns at most COST_MODEL_ROWS model groups, cheapest
            # last: a full reply may have dropped some, and the totals with them.
            return {
                "by_model": by_model,
                "totals": totals,
                "window": window.as_dict(),
                "truncated": len(rows) >= COST_MODEL_ROWS,
            }
        except (LangfuseError, LangfuseConfigError) as e:
            return tool_error("get_cost_summary", e)
