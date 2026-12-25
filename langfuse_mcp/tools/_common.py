"""Helpers shared by the tool modules."""

from __future__ import annotations

import re
from typing import Annotated, Any

import structlog
from mcp.types import ToolAnnotations
from pydantic import Field

log = structlog.get_logger(__name__)

READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)

# Langfuse ids are hex or uuid-like; session ids are caller-chosen strings. They travel in
# query parameters and JSON filters, never in a path, but a narrow alphabet still keeps
# control characters and filter syntax out of upstream requests. fullmatch: `$` would also
# match before a trailing newline.
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-.:]{0,255}")

# events_core keeps leftUTF8(value, 200) of every metadata value; a value of exactly this
# length may have been cut (Phase 0 of the v0.2.0 build, Langfuse 4.82.0).
METADATA_CUT_CHARS = 200

FromTimestamp = Annotated[
    str | None,
    Field(description="Start of the window, ISO 8601 (e.g. '2026-12-01T00:00:00Z')."),
]
ToTimestamp = Annotated[
    str | None, Field(description="End of the window, ISO 8601. Defaults to now.")
]
Cursor = Annotated[
    str | None,
    Field(description="meta.cursor from a previous call's response, to read the next page."),
]


def tool_error(tool: str, err: Exception) -> dict:
    log.error("tool_error", tool=tool, error=str(err))
    return {"error": str(err)}


def check_id(kind: str, value: str) -> str | None:
    """None if `value` is a usable id, else the error message."""
    if not _SAFE_ID.fullmatch(value):
        return f"Invalid {kind}: {value!r}"
    return None


def cut(value: Any, limit: int) -> tuple[Any, int]:
    """`value` cut to `limit` characters, and how many were dropped (0 if none)."""
    if isinstance(value, str) and len(value) > limit:
        return value[:limit], len(value) - limit
    return value, 0


def cut_io(row: dict, limit: int) -> dict:
    """Cut a row's input/output strings in place, recording what was dropped."""
    for key in ("input", "output"):
        if key in row:
            row[key], dropped = cut(row[key], limit)
            if dropped:
                row[f"{key}_truncated_chars"] = dropped
    return row


def number(value: Any) -> float | None:
    """v2 returns prices as strings to keep decimal precision; cast for callers."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def cast_prices(row: dict) -> dict:
    for key in ("inputPrice", "outputPrice", "totalPrice"):
        if key in row:
            row[key] = number(row[key])
    return row


def possibly_cut_metadata(row: dict) -> list[str]:
    """Metadata keys whose value is exactly METADATA_CUT_CHARS long: possibly truncated."""
    md = row.get("metadata")
    if not isinstance(md, dict):
        return []
    return sorted(k for k, v in md.items() if isinstance(v, str) and len(v) == METADATA_CUT_CHARS)


def page_meta(page: Any, window: Any) -> dict:
    """The envelope fields every list tool returns."""
    out: dict[str, Any] = {"window": window.as_dict(), "truncated": page.truncated}
    if page.cursor:
        out["cursor"] = page.cursor
    return out
