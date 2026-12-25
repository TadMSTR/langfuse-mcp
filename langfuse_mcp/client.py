"""
Langfuse HTTP client — Basic Auth (public key : secret key), Langfuse v4 read APIs only.

Every read goes through one of three endpoints:

  /api/public/v2/observations   observation rows, cursor-paged (Observations API v2)
  /api/public/v2/metrics        aggregates (Metrics API v2)
  /api/public/v3/scores         scores, cursor-paged (Scores API v3)

The v1 reads (/api/public/traces, /observations, /sessions, /scores, /metrics) return 404
once a Langfuse v4 server is cut over to `events_only`. Nothing here calls them: get()
refuses any path outside ALLOWED_PATHS, and tests/test_v1_paths.py fails if one appears
anywhere in the package.

4xx/5xx responses, and replies of the wrong shape, raise LangfuseError. Configuration and
argument errors raise LangfuseConfigError.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

log = structlog.get_logger(__name__)

OBSERVATIONS_PATH = "/api/public/v2/observations"
METRICS_PATH = "/api/public/v2/metrics"
SCORES_PATH = "/api/public/v3/scores"
ALLOWED_PATHS = frozenset({OBSERVATIONS_PATH, METRICS_PATH, SCORES_PATH})

OBSERVATIONS_MAX_LIMIT = 1000
SCORES_MAX_LIMIT = 100


class LangfuseError(Exception):
    """Raised when Langfuse returns an error response, or a reply of the wrong shape."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(f"Langfuse error {status_code}: {message}")


class LangfuseConfigError(Exception):
    """Raised for missing or invalid configuration or arguments (not an HTTP error)."""


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise LangfuseConfigError(f"{name}: {raw!r} is not an integer.") from None
    if value < minimum:
        raise LangfuseConfigError(f"{name}: {value} is below the minimum of {minimum}.")
    return value


def max_pages() -> int:
    """Pages one tool call may fetch before it stops and reports truncated: true."""
    return _env_int("LANGFUSE_MCP_MAX_PAGES", 20)


def max_io_chars() -> int:
    """Longest input/output returned per observation by the list and tree tools."""
    return _env_int("LANGFUSE_MCP_MAX_IO_CHARS", 2000, minimum=0)


def max_observation_chars() -> int:
    """Longest input/output returned by get_observation."""
    return _env_int("LANGFUSE_MCP_MAX_OBSERVATION_CHARS", 100_000, minimum=0)


def max_reply_bytes() -> int:
    """Largest single Langfuse reply read before the call fails (memory bound)."""
    return _env_int("LANGFUSE_MCP_MAX_REPLY_BYTES", 32 * 1024 * 1024, minimum=65_536)


# ── time windows ──────────────────────────────────────────────────────────────
#
# Every v2 read is bounded by a start-time window (upstream: "always include fromStartTime
# and toStartTime"). Each tool defaults one and states it in its response, so a caller
# can tell "nothing happened" from "nothing in the window it was given".


def _parse_iso(name: str, raw: str) -> datetime:
    try:
        t = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        # The caller's value goes into the error and the tool_error log line: quote 64
        # characters of it at most.
        shown = f"{raw[:64]!r}..." if len(raw) > 64 else repr(raw)
        raise LangfuseConfigError(
            f"{name}: {shown} is not an ISO 8601 timestamp (e.g. 2026-12-01T00:00:00Z)."
        ) from None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.astimezone(UTC)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    defaulted: bool

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"from": iso(self.start), "to": iso(self.end)}
        if self.defaulted:
            out["defaulted"] = True
        return out


def resolve_window(
    from_timestamp: str | None, to_timestamp: str | None, default: timedelta
) -> Window:
    """The window a tool reads. A missing end is now; a missing start is end - default."""
    end = _parse_iso("to_timestamp", to_timestamp) if to_timestamp else datetime.now(UTC)
    start = _parse_iso("from_timestamp", from_timestamp) if from_timestamp else end - default
    if start >= end:
        raise LangfuseConfigError(
            f"from_timestamp ({iso(start)}) must be before to_timestamp ({iso(end)})."
        )
    return Window(start, end, defaulted=not (from_timestamp and to_timestamp))


# ── pages ─────────────────────────────────────────────────────────────────────


@dataclass
class Page:
    """Rows from one or more cursor pages, and how the read ended."""

    rows: list[dict] = field(default_factory=list)
    cursor: str | None = None  # set when the read stopped with more rows upstream
    pages: int = 0

    @property
    def truncated(self) -> bool:
        return self.cursor is not None


def _rows_and_cursor(path: str, body: Any) -> tuple[list[dict], str | None]:
    """data and meta.cursor from a cursor-paged reply. Fail closed on any other shape.

    An empty page with a cursor is NOT the end (upstream: "Continue using the cursor even
    when data is empty"); only a missing or null cursor is. Scores v3 omits the key
    entirely on its last page, Observations v2 does too.
    """
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise LangfuseError(502, f"unexpected reply shape from {path}: no data list")
    meta = body.get("meta")
    if not isinstance(meta, dict):
        raise LangfuseError(502, f"unexpected reply shape from {path}: no meta object")
    cursor = meta.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise LangfuseError(502, f"unexpected meta.cursor from {path}")
    return [r for r in body["data"] if isinstance(r, dict)], cursor


class LangfuseClient:
    """
    Async HTTP client for the Langfuse v4 read APIs.

    A single instance is reused for the lifetime of the MCP server
    so the httpx connection pool is shared across tool calls.
    """

    def __init__(self) -> None:
        base_url = os.environ.get("LANGFUSE_BASE_URL", "http://localhost:3000").rstrip("/")

        public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        if not public_key:
            raise LangfuseConfigError("LANGFUSE_PUBLIC_KEY is required")

        secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "")
        if not secret_key:
            raise LangfuseConfigError("LANGFUSE_SECRET_KEY is required")

        self._http = httpx.AsyncClient(
            base_url=base_url,
            auth=httpx.BasicAuth(public_key, secret_key),
            timeout=30.0,
            headers={"Accept": "application/json"},
            trust_env=False,
            follow_redirects=False,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET one of ALLOWED_PATHS and return the decoded JSON body.

        The body is read in chunks and refused past LANGFUSE_MCP_MAX_REPLY_BYTES, so one
        page of large inputs/outputs can't exhaust a memory-limited container.
        """
        if path not in ALLOWED_PATHS:
            raise LangfuseConfigError(f"refusing to call {path}: not a v4 read path")
        cap = max_reply_bytes()
        async with self._http.stream("GET", path, params=params) as resp:
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > cap:
                    raise LangfuseError(
                        502,
                        f"reply from {path} is larger than LANGFUSE_MCP_MAX_REPLY_BYTES ({cap}); "
                        "narrow the window or lower the page size",
                    )
        _raise_for_status(resp, bytes(body))
        try:
            return json.loads(body)
        except ValueError:
            raise LangfuseError(502, f"non-JSON reply from {path}") from None

    async def paged(
        self,
        path: str,
        params: dict[str, Any],
        *,
        limit: int,
        cursor: str | None = None,
        transform: Callable[[dict], dict] | None = None,
    ) -> Page:
        """Follow meta.cursor until `limit` rows are held, the cursor ends, or the page cap.

        A cursor that comes back a second time raises rather than looping forever. Stopping
        early leaves Page.cursor set, which the tools report as truncated: true plus the
        cursor to resume from. `transform` is applied to each row as its page arrives, so a
        tool that cuts input/output never holds more than one page uncut.
        """
        page = Page()
        seen: set[str] = set()
        cap = max_pages()
        page_limit = int(params.get("limit", limit))
        while True:
            q = dict(params)
            q["limit"] = max(1, min(limit - len(page.rows), page_limit))
            if cursor:
                q["cursor"] = cursor
            rows, cursor = _rows_and_cursor(path, await self.get(path, q))
            page.pages += 1
            page.rows.extend(map(transform, rows) if transform else rows)
            if cursor is None:
                return page
            if cursor in seen:
                raise LangfuseError(502, f"{path} returned the same cursor twice")
            seen.add(cursor)
            if len(page.rows) >= limit or page.pages >= cap:
                page.cursor = cursor
                return page

    async def observations(
        self,
        window: Window,
        *,
        fields: str,
        limit: int,
        cursor: str | None = None,
        filters: list[dict] | None = None,
        page_size: int = OBSERVATIONS_MAX_LIMIT,
        transform: Callable[[dict], dict] | None = None,
        **fixed: Any,
    ) -> Page:
        """Observations API v2 rows in `window`, newest first. `fixed` are its plain
        query parameters (traceId, sessionId, type, ...); `filters` its JSON filter."""
        params: dict[str, Any] = {
            "fromStartTime": iso(window.start),
            "toStartTime": iso(window.end),
            "fields": fields,
            "limit": min(limit, page_size, OBSERVATIONS_MAX_LIMIT),
        }
        params.update({k: v for k, v in fixed.items() if v is not None})
        if filters:
            params["filter"] = json.dumps(filters)
        return await self.paged(
            OBSERVATIONS_PATH, params, limit=limit, cursor=cursor, transform=transform
        )

    async def metrics(self, query: dict[str, Any]) -> list[dict]:
        """One Metrics API v2 query; returns its data rows."""
        body = await self.get(METRICS_PATH, {"query": json.dumps(query)})
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise LangfuseError(502, f"unexpected reply shape from {METRICS_PATH}")
        return [r for r in body["data"] if isinstance(r, dict)]


def _raise_for_status(resp: httpx.Response, body: bytes) -> None:
    """Raise LangfuseError for anything but 2xx.

    The caller gets the status and its reason phrase only. Langfuse's own error text (or a
    proxy page, or a database error) can carry internal detail, so up to 500 characters
    of it go to the log, not into the tool's reply.
    """
    if resp.is_success:
        return
    text = body.decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
        detail = parsed.get("error") or parsed.get("message") or text
    except Exception:
        detail = text
    log.warning(
        "langfuse_http_error",
        status=resp.status_code,
        path=resp.request.url.path,
        detail=str(detail)[:500],
    )
    raise LangfuseError(resp.status_code, resp.reason_phrase or "error")


# Module-level singleton
_client: LangfuseClient | None = None


def get_client() -> LangfuseClient:
    global _client
    if _client is None:
        _client = LangfuseClient()
    return _client
