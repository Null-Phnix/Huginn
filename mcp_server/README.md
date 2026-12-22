# Python MCP server

A small stdio MCP server for Huginn with seven tools: `probe`, `sweep`, `chart`,
`seek`, `distill`, `flock` and `jobs`.

The full suite uses another adapter, `blackreach-mcp`. **It is not public yet.**
Until it is, this server is the way to connect an agent.

## Use it

Install Huginn first ([quick start](../docs/QUICKSTART.md)), with the `dev`
extra, which brings the `mcp` package:

```bash
uv sync --locked --extra dev
uv run huginn serve
```

Then register the server in your MCP host:

```json
{
  "mcpServers": {
    "huginn": {
      "command": "/path/to/Huginn/.venv/bin/python",
      "args": ["/path/to/Huginn/mcp_server/server.py"]
    }
  }
}
```

`pip install ./mcp_server` installs the same server as the command `huginn-mcp`.

To read one job, `jobs` takes its id and its type (`sweep`, `extract` or `flock`),
as the job list gives them.

| Setting | Default |
|---|---|
| `HUGINN_BASE_URL` | `http://localhost:7432` |
| `HUGINN_API_KEY` | Empty. Then the key file is read |
| `HUGINN_API_KEY_FILE` | `~/.config/huginn/api-key` |
| `HUGINN_POLL_INTERVAL` | `2` seconds between two looks at a job |
| `HUGINN_POLL_TIMEOUT` | `300` seconds to wait for a job |

`seek` needs StarSearch, which is not public yet either. `distill` needs a model
key on the Huginn server. There is no tool for `/v1/evidence`; call it over HTTP.

## With `blackreach-mcp`

When you have `blackreach-mcp`, register only that one. It exposes the
stable suite schemas, durable job IDs, screenshots, authenticated browser
sessions, and goal-driven Blackreach jobs while keeping Huginn as the single
deterministic data plane.

Do not register this server beside `blackreach-mcp`: two sets of tools for one
service have different timeouts and errors. `blackreach_http_server.py` is an old
entry point that only prints what to start instead.

The suite is described in
[`Blackreach/docs/WEB_TOOL_SUITE.md`](https://github.com/Null-Phnix/Blackreach/blob/main/docs/WEB_TOOL_SUITE.md).

## Test it

```bash
uv run pytest tests/test_mcp_server.py
```
