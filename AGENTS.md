# langfuse-mcp

FastMCP server over the Langfuse v4 read APIs (Observations API v2, Metrics API v2, Scores
API v3). Read-only: no write operations are exposed. Langfuse v3 needs 0.1.x.

## What it does

Provides 8 tools for querying traces, observations, generations, sessions and scores from a
Langfuse v4 instance, over stdio (default) or streamable HTTP with a mandatory bearer token.

## Tools

- `list_traces` — traces (root observations) in a window, with cost and observation count.
- `get_trace` — every observation of one trace, as a tree.
- `get_observation` — one observation by id, input/output/metadata in full. Returns
  secret-bearing content by design; see SECURITY.md.
- `list_generations` — generation observations with usage and cost.
- `get_cost_summary` — cost and tokens per model, one Metrics query.
- `list_sessions` — top sessions by count, cost or trace count (Metrics top-N).
- `get_session` — the traces of one session.
- `list_scores` — Scores API v3.

## Structure

```
langfuse_mcp/
  __init__.py       __version__
  __main__.py       python -m langfuse_mcp entry point
  server.py         FastMCP setup, tool registration, HTTP transport (bearer, bind, /health)
  client.py         LangfuseClient: Basic Auth, v4 path allowlist, cursor paging, windows,
                    env limits
  observability.py  configure_logging() (structlog JSON) and optional InfluxDB/OTEL/NATS
  tools/
    _common.py      read-only annotation, id check, IO cut, price cast, envelopes
    traces.py       list_traces, get_trace, get_observation
    generations.py  list_generations, get_cost_summary
    sessions.py     list_sessions, get_session
    scores.py       list_scores
tests/              pytest + respx; test_v1_paths.py fails on any v1 Langfuse path
deploy/             compose service example
Dockerfile          two stages, uv sync --frozen from uv.lock, uid 65534, HEALTHCHECK /health
```

## Dependencies

| Package   | Role                                   |
|-----------|----------------------------------------|
| fastmcp   | MCP server framework (4.x)             |
| httpx     | Async HTTP client                      |
| pydantic  | Tool argument constraints              |
| structlog | JSON structured logging                |

Locked in `uv.lock`; CI installs with `uv sync --frozen` and audits the lock.

## Configuration

See the README's environment table. The essentials: `LANGFUSE_BASE_URL`,
`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`; `LANGFUSE_MCP_PORT` plus
`LANGFUSE_MCP_API_TOKEN` for HTTP mode.

## Key architecture decisions

- **v4 read paths only.** `client.get()` refuses any path outside `ALLOWED_PATHS`. The v1
  reads return 404 after a v4 server's cutover; `tests/test_v1_paths.py` keeps them out.
- **Every read has a window.** v2 reads are bounded by start time; each tool defaults one
  and returns the window it used (`"defaulted": true` when it picked it).
- **Cursor paging fails closed.** An empty page with a cursor is not the end; a repeated
  cursor or a reply without `data`/`meta` raises; a page cap stops with `truncated: true`.
- **Metadata in full needs `io`.** Langfuse keeps a copy of every metadata value cut at 200
  characters; a request whose `fields` include `io` reads metadata from the full table.
  `get_observation` asks for `io`, and flags any value exactly 200 characters long.
- **Aggregates come from Metrics v2**, never from paging rows: `get_cost_summary` is one
  query; `list_sessions` is a top-N because `sessionId` is high-cardinality.
- **Module-per-resource pattern** — each `tools/*.py` module exports `register(mcp)`. To add
  a tool, add it in the right module's `register()` and a test in `tests/test_tools.py`.

## Testing

```bash
uv sync --frozen --extra dev --extra otel
uv run pytest --cov=langfuse_mcp
uv run ruff check . && uv run ruff format --check .
```

## Git workflow

Branch before editing — do not commit directly to `main`.
