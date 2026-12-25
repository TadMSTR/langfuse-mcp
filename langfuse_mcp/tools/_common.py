"""Helpers shared by the tool modules."""

from __future__ import annotations

import re
import unicodedata
from typing import Annotated, Any

import structlog
from mcp.types import ToolAnnotations
from pydantic import Field

log = structlog.get_logger(__name__)

READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)

# Free-text filter values (trace name, model, score name, metadata key) are names other
# programs chose, so no narrow alphabet fits them. They still go upstream: bound the length
# and refuse control and invisible format characters (Unicode Cc, Cf), and lone surrogates
# (Cs), which JSON can carry and which no query parameter can encode.
MAX_TEXT_CHARS = 256
# meta.cursor is opaque (base64 on Langfuse 4.82.0). Pass back only printable ASCII.
_CURSOR = re.compile(r"[\x21-\x7e]{1,4096}")
MAX_EXPAND_KEYS = 50
# How much of a refused value an error message quotes.
_ECHO_CHARS = 64
# events_core keeps leftUTF8(value, 200) of every metadata value; a value of exactly this
# length may have been cut (measured on Langfuse 4.82.0).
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


def echo(value: str) -> str:
    """A refused caller value, quoted and cut, for an error message."""
    if len(value) > _ECHO_CHARS:
        return f"{value[:_ECHO_CHARS]!r}... ({len(value)} characters)"
    return repr(value)


def check_id(kind: str, value: str) -> str | None:
    """None if `value` is a usable trace, observation, session or user id, else the error.

    Every one of these is a string the trace's producer chose (an email-shaped user id, a
    session id with `/` or a space), and all of them travel only as query parameters or
    JSON filter values, never in a path. So they take the free-text rule, not a narrow
    alphabet: 1-256 characters, no control, format or surrogate characters.
    """
    return check_text(kind, value)


def check_text(kind: str, value: str) -> str | None:
    """None if `value` is a usable free-text filter value, else the error message."""
    if not value or len(value) > MAX_TEXT_CHARS:
        return f"Invalid {kind}: must be 1-{MAX_TEXT_CHARS} characters, got {len(value)}."
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in value):
        return f"Invalid {kind}: contains a control, format or surrogate character: {echo(value)}"
    return None


def check_cursor(value: str) -> str | None:
    """None if `value` can be a meta.cursor from an earlier response, else the error."""
    if not _CURSOR.fullmatch(value):
        return f"Invalid cursor: {echo(value)}"
    return None


def check_resume(
    cursor: str | None, from_timestamp: str | None, to_timestamp: str | None
) -> str | None:
    """A cursor belongs to the window it was issued for. With a defaulted window, a later
    call would recompute "now" and read the next page against a different window, skipping
    or repeating rows with no signal. So resuming needs the window passed explicitly."""
    if cursor and not (from_timestamp and to_timestamp):
        return (
            "cursor: pass the response's window.from and window.to as from_timestamp and "
            "to_timestamp with it; a cursor is only valid for the window it came from."
        )
    return None


def check_filters(
    texts: tuple[tuple[str, str | None], ...] = (), cursor: str | None = None
) -> str | None:
    """The first error among optional free-text values and an optional cursor, or None.
    An empty value is no filter, as the tools treat it."""
    for kind, value in texts:
        if value and (err := check_text(kind, value)):
            return err
    if cursor:
        return check_cursor(cursor)
    return None


def cut(value: Any, limit: int) -> tuple[Any, int]:
    """`value` cut to `limit` characters, and how many were dropped (0 if none)."""
    if isinstance(value, str) and len(value) > limit:
        return value[:limit], len(value) - limit
    return value, 0


def cut_metadata(row: dict, limit: int) -> dict:
    """Cut a row's string metadata values in place, listing the keys that were cut."""
    md = row.get("metadata")
    if isinstance(md, dict):
        cut_keys = []
        for key, value in md.items():
            md[key], dropped = cut(value, limit)
            if dropped:
                cut_keys.append(key)
        if cut_keys:
            row["metadata_truncated_keys"] = sorted(cut_keys)
    return row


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
