"""Tool: list_scores (Scores API v3)."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Annotated

import structlog
from pydantic import Field

from ..client import (
    SCORES_MAX_LIMIT,
    SCORES_PATH,
    LangfuseConfigError,
    LangfuseError,
    get_client,
    iso,
    resolve_window,
)
from ..observability import emit_metric
from ._common import (
    READ_ONLY,
    Cursor,
    FromTimestamp,
    ToTimestamp,
    check_filters,
    check_id,
    check_resume,
    page_meta,
    tool_error,
)

log = structlog.get_logger(__name__)

LIST_WINDOW = timedelta(days=30)


def register(mcp) -> None:
    @mcp.tool(annotations=READ_ONLY)
    async def list_scores(
        from_timestamp: FromTimestamp = None,
        to_timestamp: ToTimestamp = None,
        name: Annotated[
            str | None, Field(description="Score name, or several comma-separated.")
        ] = None,
        trace_id: Annotated[str | None, Field(description="Scores of one trace.")] = None,
        limit: Annotated[int, Field(ge=1, le=SCORES_MAX_LIMIT)] = 20,
        cursor: Cursor = None,
    ) -> dict:
        """List quality scores (evaluations, annotations, API scores), newest first.

        Window: score timestamp from_timestamp (inclusive) to to_timestamp (exclusive);
        the defaults are the last 30 days.

        Each score has one typed ``value`` (number, boolean or string, by ``dataType``),
        ``comment``/``metadata`` and ``subject``: what the score is attached to
        (``kind`` trace, observation, session or experiment, and its id).

        Returns ``{"data", "count", "window", "truncated", "cursor"?}``. When truncated,
        pass cursor back with window.from and window.to as from_timestamp and
        to_timestamp to read the next page: a cursor is only valid for its window.
        """
        if trace_id is not None and (err := check_id("trace_id", trace_id)):
            return {"error": err}
        if err := check_filters((("name", name),), cursor):
            return {"error": err}
        if err := check_resume(cursor, from_timestamp, to_timestamp):
            return {"error": err}
        try:
            client = get_client()
            window = resolve_window(from_timestamp, to_timestamp, LIST_WINDOW)
            params = {
                "fromTimestamp": iso(window.start),
                "toTimestamp": iso(window.end),
                "fields": "details,subject",
                "limit": limit,
            }
            if name:
                params["name"] = name
            if trace_id:
                params["traceId"] = trace_id
            t0 = time.perf_counter()
            page = await client.paged(SCORES_PATH, params, limit=limit, cursor=cursor)
            duration = time.perf_counter() - t0
            log.info("list_scores", count=len(page.rows), duration_s=round(duration, 3))
            await emit_metric(
                "langfuse_tool",
                {"tool": "list_scores"},
                {"duration_s": duration, "count": len(page.rows)},
            )
            return {"data": page.rows, "count": len(page.rows), **page_meta(page, window)}
        except (LangfuseError, LangfuseConfigError) as e:
            return tool_error("list_scores", e)
