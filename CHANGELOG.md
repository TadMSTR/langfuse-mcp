# Changelog

## [Unreleased]

### Security

- **`.gitleaks.toml` loaded zero rules.** It held a global `[allowlist]` and no `[extend]`,
  which gitleaks reads as a complete config with no rules: every scan reported "no leaks
  found", and a planted GitHub token scanned clean under it. It now loads the default rules
  and exempts one exact test fixture under `tests/`, the only value a full-history scan
  reports.
- **Secret scanning in CI** (`.github/workflows/secret-scan.yml`, repo standard B14;
  gh-repo-security-baseline-2026-12 part 5). gitleaks 8.30.1, pinned by version and
  SHA-256, scans every branch, tag and `refs/pull/*/head` with `--log-opts="--all
  --full-history -m --text"` on push to `main`, on PRs and weekly.
  `tests/check_gitleaks_gate.py` runs first and requires the scan to go red on planted
  values before it believes a clean result; it fails on the old config.

- The gate probe's self-test runs its bad-config rows with no listed fixture, so each row is
  refused by the check it names, and gains bad-workflow rows outside the scan step (`if:`,
  `continue-on-error:`, job-level `env:` and `defaults:`) and one that fetches PR heads
  after the scan, so each workflow-wide check has a row that only it refuses (audit F-02, F-03).

- **CodeQL** (`codeql.yml`, `python` and `actions`) and **OSSF Scorecard** (`scorecard.yml`)
  (F3, F4), `.github/CODEOWNERS` (F2), and **Dependabot** for `uv`, `docker` and
  `github-actions` (F10, F11, F14).
- `.gitignore` covers `*.key` and `*.pem` (B6).

### Changed

- The coverage floor `ci.yml` already pointed to now exists: `fail_under = 94` in
  `[tool.coverage.report]` (measured 94.00%, 2026-12-31; B9, F8), enforced by the test
  step's `--cov`.

## [0.2.0] — 2026-12-25

Langfuse v4. Every tool now reads through the v4 APIs (Observations API v2, Metrics API v2,
Scores API v3). The v1 reads 0.1.x used return 404 once a v4 server is cut over to
`events_only`. **Requires Langfuse v4** (in `dual` mode with
`LANGFUSE_MIGRATION_V4_ALLOW_PREVIEW_OPT_IN=true`, or after the cutover); Langfuse v3 needs
0.1.x.

### Breaking

- **Tool arguments.** The tool names are unchanged; their arguments are not:
  - `project_id` is gone from every tool. A Langfuse key pair is scoped to one project, and the
    v1 `projectId` parameter was ignored. `LANGFUSE_DEFAULT_PROJECT_ID` is no longer read.
  - `page` is replaced by `cursor` (`list_traces`, `list_generations`, `list_scores`). Pass
    back the `cursor` a response returned.
  - `list_sessions` takes `order_by` (`count`, `cost`, `traces`) and no `page`: it is a top-N.
  - `get_trace` and `get_session` take an optional `from_timestamp` / `to_timestamp` window
    (default: the last 30 days). A trace older than the window is not found.
  - `limit` is capped at 1,000 (100 for `list_scores`), and validated.
- **Response shapes.** The v1 objects are gone, because Langfuse v4 has none:
  - `list_traces` returns `{"traces": [...]}`, one row per trace built from its root
    observation: `traceId`, `traceName`, `startTime`, `endTime`, `latency`, `tags`,
    `sessionId`, `userId`, `environment`, `totalCost`, `observationCount`. No input/output.
  - `get_trace` returns the observation tree (`tree`, each node with `children`), plus
    `trace_name`, `tags`, `observation_count`, `total_cost`.
  - `list_sessions` returns `{"sessions": [{"session_id", "traces", "observations",
    "total_cost"}]}`; `get_session` returns the session's traces (root observations).
  - `list_generations` returns v2 rows: `usageDetails`, `inputUsage`/`outputUsage`/
    `totalUsage`, `costDetails`, `inputCost`/`outputCost`/`totalCost`, prices as numbers.
  - `get_cost_summary` per-model keys are `call_count`, `input_tokens`, `output_tokens`,
    `total_tokens`, `total_cost` (were `prompt_tokens`, `completion_tokens`); the totals have
    the same keys and no `pages_fetched`/`total_items`.
  - `list_scores` returns Scores v3 rows: one typed `value`, and `subject` in place of the
    flat `traceId`/`observationId`/`sessionId`.
  - Every list response carries `window`, `truncated` and, when more rows exist, `cursor`.
- **v4 metadata keys.** Langfuse v4 returns OpenTelemetry resource and scope attributes as
  flat dotted keys (`resourceAttributes.service.name`), where v1 nested them.
- `LangfuseClient.get()` returns the decoded JSON, not the `httpx.Response`, and refuses any
  path but the three v4 read paths. A missing key raises `LangfuseConfigError` (was
  `RuntimeError`), and a tool returns it as an `{"error": ...}` envelope.

### Added

- **`get_observation`**: one observation by id, with input, output and metadata in full.
  It returns secret-bearing content when a secret was written into the trace; see
  SECURITY.md.
- **HTTP transport.** `LANGFUSE_MCP_PORT` serves streamable HTTP on `/mcp` with a mandatory
  bearer token (`LANGFUSE_MCP_API_TOKEN`, at least 16 characters), a loopback bind unless
  `LANGFUSE_MCP_ALLOW_NONLOOPBACK=1`, an unauthenticated `/health` (exact path, never calls
  Langfuse) and FastMCP's Host/Origin guard (`LANGFUSE_MCP_ALLOWED_HOSTS`). stdio stays the
  default. The default port is **8512**.
- **Container image** `ghcr.io/tadmstr/langfuse-mcp`, published by `release.yml` on a tag:
  two-stage Dockerfile on a digest-pinned `python:3.13-slim`, installed from `uv.lock`
  (`uv sync --frozen`), uid 65534, read-only-root ready (`LOG_FILE` empty), HEALTHCHECK on
  `/health`. The release notes carry `ghcr.io/tadmstr/langfuse-mcp:<tag>@sha256:<digest>`.
- `deploy/docker-compose.langfuse-mcp.yml`, a commented compose service (`read_only`,
  `cap_drop: ALL`, `no-new-privileges`, `mem_limit`, loopback publish).
- `uv.lock`; CI installs from it, checks it against `pyproject.toml` and audits it with
  `pip-audit`. Dependencies are now bounded ranges (`fastmcp>=4.0.11,<5`).
- Response limits: `LANGFUSE_MCP_MAX_PAGES`, `LANGFUSE_MCP_MAX_IO_CHARS`,
  `LANGFUSE_MCP_MAX_OBSERVATION_CHARS`. A cut field carries `input_truncated_chars` /
  `output_truncated_chars`.
- Every tool is annotated `readOnlyHint` and `idempotentHint`.
- Free-text arguments (`name`, `model`, `expand_metadata` keys, at most 50) are refused over
  256 characters or with a control or invisible format character or a lone surrogate, and a
  `cursor` that is not
  printable ASCII, before any request. Error messages quote a refused value cut to 64
  characters.
- `list_traces` looks up trace costs 100 traces per Metrics query, so a large `limit` stays
  under the server's request-line limit.
- `langfuse_mcp.__version__`.
- CI: lint (ruff, pinned 0.17.3, explicit ruleset), tests, lock audit, build, and an
  image build and smoke test; Python 3.11-3.14; top-level `contents: read`; hash-pinned
  build tools. A test fails on any Langfuse v1 read path in the package. (This replaces the
  unreleased CI and source-only release workflow added after 0.1.2.)

### Fixed

- **`get_cost_summary` stopped at 5,000 generations** (50 pages of 100) and left cache tokens
  out of its input count, so its totals were wrong on any busy window. It is now one Metrics
  v2 query over the whole window, and `input_tokens` includes cache reads and writes.
- A configuration error (a missing key) escaped the tools as an exception; it is now an
  error envelope like any upstream error.
- `list_generations` / `get_cost_summary` 0.1.2 described their path as "v2 Observations API"
  while calling the v1 `/api/public/observations`.
- **Paging with a cursor against a defaulted window** read the next page against a window
  recomputed from "now", so rows near the old start could be skipped or repeated. A call
  with a `cursor` now needs the previous response's `window.from` / `window.to` as
  `from_timestamp` / `to_timestamp`, and is refused without them.
- `list_traces` discarded the rows it had read when the cost lookup failed; it now returns
  them with `costs_error` set and null costs.
- `get_trace` held every page uncut before cutting input/output. It now reads pages of 100
  and cuts each one as it arrives, and a single Langfuse reply larger than
  `LANGFUSE_MCP_MAX_REPLY_BYTES` (default 32 MiB) fails the call instead of filling memory.
- Trace, observation, session and user ids are strings the trace's producer chose; ids with
  `@`, `/`, `+` or a space are accepted again (1-256 characters, no control or invisible
  characters), as 0.1.x accepted them.
- `get_cost_summary` overwrote one model group with another when both had no model name, so
  totals were understated; groups are now summed under `(no model)`. Its 1,000-model cap is
  reported as `truncated`.
- `get_observation` reports `truncated` when more matches exist upstream, and says the page
  cap was reached rather than "not found" when it stopped before finding the id.
- An `expand_metadata` comma error quoted every offending key in full; it now quotes one,
  cut, and counts the rest.
- HTTP mode refuses a non-ASCII or unprintable `LANGFUSE_MCP_API_TOKEN` at launch: no
  request header could match it, so every call would get 401.
- `OTEL_EXPORTER_OTLP_ENDPOINT` set up a tracer nothing used; each tool call now records a
  span. The `observability` extra installed `influxdb-client` while the code imports
  `influxdb_client_3`; it now installs `influxdb3-python`. A configured sink that can't load
  is logged once instead of failing silently.

### Changed

- `release.yml` follows loki-mcp 0.3.0's: build job with a tag/version check, GitHub release,
  image publish with no Actions cache in the `packages: write` job, digest in the notes.
- `ecosystem.config.js` is now a generic PM2 example of HTTP mode, with no host paths.
- **Upstream error text is no longer relayed.** A Langfuse error reaches the caller as its
  status and reason phrase (`Langfuse error 404: Not Found`); Langfuse's own error text goes
  to the log, cut at 500 characters.
- `get_trace` cuts each metadata value at `LANGFUSE_MCP_MAX_IO_CHARS` (cut keys are listed in
  `metadata_truncated_keys`). SECURITY.md now treats `get_observation`, `get_trace` and
  `get_session` as one grant class, and says scan hits are resolved by a person in the
  Langfuse UI, not by an agent through these tools.
- CI installs `pip-audit` from a hash-locked file and audits the build tools as well;
  `pydantic` floor raised to 2.4 (CVE-2024-3772). The release workflow's fallback creates a
  draft, and its image smoke test fails on a non-2xx `/health`.

## [0.1.2] — 2026-06-06

### Fixed

- **list_generations / get_cost_summary: 405 error** — `/api/public/generations` was removed
  in Langfuse v3. Both tools now use `/api/public/observations?type=GENERATION`. Response
  structure is identical so no downstream changes are required. Fixes LFUSE-1.

## [0.1.1] — 2026-05-27

### Fixed

- **Observability: stderr routing** — `configure_logging()` was using
  `structlog.PrintLoggerFactory()` which routes to `sys.stdout`. Switched to
  `structlog.stdlib.LoggerFactory()` with an explicit `sys.stderr` stream handler.
- **Observability: default log path** — `LOG_FILE` was opt-in (defaulted to `""`).
  Now baked in: `/opt/appdata/langfuse-mcp/logs/langfuse-mcp.log`.
- **Observability: bare LOG_FILE guard** — added `if log_dir:` guard before
  `os.makedirs` to prevent `FileNotFoundError` on bare filenames.

### Added

- OTEL tracing support (opt-in via `OTEL_EXPORTER_OTLP_ENDPOINT`) with silent failure
  when `opentelemetry` packages are absent.
- `[otel]` optional dep group: `opentelemetry-sdk>=1.20`,
  `opentelemetry-exporter-otlp-proto-grpc>=1.20`.

## [0.1.0] — 2026-05-25

### Added

- Initial release of `langfuse-mcp` — read-only FastMCP Python MCP server wrapping the Langfuse v2 API
- 7 tools covering the full observability query surface:
  - `list_traces` — Recent traces with timestamp, latency, cost, and input/output preview
  - `get_trace` — Full trace by ID with all spans, observations, token counts, and model info
  - `list_generations` — LLM generation events with prompt/completion tokens and cost per call
  - `get_cost_summary` — Aggregate cost and token usage grouped by model for a time range (paginates all generations)
  - `list_sessions` — Sessions with trace count and aggregate cost
  - `get_session` — All traces in a session in chronological order
  - `list_scores` — Quality scores attached to traces (accuracy, helpfulness, etc.)
- HTTP Basic Auth via `LANGFUSE_PUBLIC_KEY:LANGFUSE_SECRET_KEY` (credentials stored in httpx.BasicAuth, never logged)
- `LangfuseError` (HTTP error) and `LangfuseConfigError` (missing env var) exception hierarchy
- `httpx.AsyncClient` with `trust_env=False` — prevents ALL_PROXY/SOCKS interference
- Structured JSON logging via structlog; optional InfluxDB and NATS telemetry
- All list endpoints support `project_id`, `from_timestamp`, `to_timestamp` filters
- ID validation before URL path construction (`trace_id`, `session_id`)
- Query parameters encoded via httpx `params=` dict throughout
- PM2 ecosystem config for forge deployment
- 10 unit tests covering auth, error handling, config validation, and query encoding
