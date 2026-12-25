// PM2 example: langfuse-mcp as a long-running HTTP server on the host.
//
// An example. For a container deployment see deploy/docker-compose.langfuse-mcp.yml.
// Adjust the paths. Install from the lock first, so the venv holds the versions CI audits:
//   uv sync --frozen --no-dev --extra otel
//
// No credential belongs in this file. pm2 start captures LANGFUSE_PUBLIC_KEY,
// LANGFUSE_SECRET_KEY and LANGFUSE_MCP_API_TOKEN from the environment it runs in: source a
// mode-600 env file in a subshell for that one command (README, PM2). If the same command
// starts the PM2 daemon, the daemon keeps them and every app it starts later inherits
// them, so start the daemon first from a shell without them. The process refuses to start
// without the keys, and in HTTP mode without a token of at least 16 characters.
module.exports = {
  apps: [
    {
      name: "langfuse-mcp",
      script: ".venv/bin/python",
      args: "-m langfuse_mcp.server",
      cwd: __dirname,
      interpreter: "none",

      restart_delay: 5000,
      max_restarts: 10,
      min_uptime: "10s",

      env: {
        LANGFUSE_BASE_URL: "http://localhost:3000",
        LANGFUSE_MCP_PORT: "8512",
        LANGFUSE_MCP_HOST: "127.0.0.1",
        LANGFUSE_MCP_ALLOWED_HOSTS: "localhost:8512,127.0.0.1:8512,[::1]:8512",
        LOG_LEVEL: "INFO",
        // Empty: stderr only, and PM2 keeps the log. Unset, langfuse-mcp writes to
        // /opt/appdata/langfuse-mcp/logs/langfuse-mcp.log.
        LOG_FILE: "",
      },
    },
  ],
};
