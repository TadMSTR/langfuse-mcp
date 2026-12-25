# Security Policy

## Reporting a Vulnerability

**Please do not open a public GitHub issue for security vulnerabilities.**

To report a vulnerability, use one of these channels:

- **GitHub private disclosure:** Use the [Security tab](https://github.com/TadMSTR/langfuse-mcp/security/advisories/new) to submit a private advisory.
- **Email:** Send a description to `security.i9v75@8alias.com` with the subject line `[langfuse-mcp] Security Report`.

Include as much detail as possible: the affected component, steps to reproduce, and potential impact.

## Scope

**In scope:**

- SSRF via the `LANGFUSE_BASE_URL` configuration
- Injection in trace, observation, session, or score query parameters and filters passed to
  the Langfuse API
- Information disclosure through trace or session data beyond what the documented tools
  return (see `get_observation` below)
- Bypass of the HTTP mode's bearer token, bind check or Host/Origin guard
- Dependency vulnerabilities with a plausible exploitation path in langfuse-mcp's usage

**Out of scope:**

- Vulnerabilities in the host system, underlying services, or MCP transport layer
- Issues that require attacker control of configuration environment variables
  (operator-controlled trust boundaries, not input attack surfaces)
- Theoretical weaknesses without a realistic attack path against the MCP tool surface

## get_observation returns content in full (v0.2.0)

`get_observation` returns one observation's input, output and metadata in full, cut only at
`LANGFUSE_MCP_MAX_OBSERVATION_CHARS` (default 100,000 characters). That is its purpose: it
resolves an observation id a secret scan reported without a person opening the Langfuse UI.
If a credential was written into a trace, the response contains it. This is documented
behaviour, not a vulnerability. Access to it is controlled by the MCP client's tool
allowlist: grant it only to callers that may read trace content.

`get_trace` and `get_session` return input/output too, cut at `LANGFUSE_MCP_MAX_IO_CHARS`
(default 2,000) per observation, so a secret near the start of a payload appears there as
well. `list_traces`, `list_generations`, `get_cost_summary`, `list_sessions` and
`list_scores` return no input or output.

## HTTP mode (v0.2.0)

`LANGFUSE_MCP_PORT` adds a network surface that stdio never had. What protects it:

- **Bearer token, mandatory.** `LANGFUSE_MCP_API_TOKEN`, at least 16 characters, compared
  with `hmac.compare_digest`; the `Bearer` scheme is matched case-insensitively. Without a
  conforming token the process exits 2 at startup: there is no unauthenticated HTTP mode.
- **Fail-closed bind.** The default is `127.0.0.1`. A non-loopback address needs
  `LANGFUSE_MCP_ALLOW_NONLOOPBACK=1`. The container image sets both `0.0.0.0` and the
  opt-in, because inside a network namespace the published port is the exposure control.
- **One unauthenticated path.** `/health`, matched exactly (`/healthz` and `/health/` need
  the token). It returns `{"status":"ok"}` and never calls Langfuse.
- **Host/Origin guard.** FastMCP's `host_origin_protection=True`. A `Host` outside
  `LANGFUSE_MCP_ALLOWED_HOSTS` gets 421 and a foreign `Origin` 403, before the token is
  checked. Two limits: it compares the **hostname only** (the port is dropped, so
  `localhost:8512` allows `localhost` on any port), and it **always allows** `127.0.0.1`,
  `localhost` and `::1` in addition to the list, plus the host of the address the server is
  bound to. It is a DNS-rebinding defence, not an access control; the token is the access
  control.
- **One shared token.** Every client presents the same token; one compromised client
  exposes it for all, and rotation means updating every client.
- **No credential in the image or the health check.** The keys and token come from the
  environment; the HEALTHCHECK calls `/health` without one.
- **Loopback publish window.** While the container is stopped, another local user can bind
  the published loopback port and receive the token from the next client call. Accept that
  window explicitly at deploy, or have clients reach a path a host process can't bind.

## Response Expectations

| Stage | Timeline |
|-------|----------|
| Acknowledgement | Within 3 business days |
| Initial assessment | Within 7 business days |
| Fix or remediation plan | Within 30 days for critical/high; 60 days for medium/low |

This is a personal project maintained by one developer. Response times are best-effort.
If you haven't heard back within 3 business days, a follow-up email is welcome.

## Disclosure

Coordinated disclosure is preferred. Please allow time for a fix to be released before
public disclosure. The CHANGELOG documents remediated findings at an appropriate level
of detail after each release.
