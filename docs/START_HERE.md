# Start here

Huginn is a self-hosted web service: search, scrape, crawl, extraction, batch
work, caching, durable jobs and browser sessions, over HTTP.

It is one part of a suite. StarSearch runs the browsers, Blackreach does
goal-driven browsing, and `blackreach-mcp` is the adapter for agents.
**StarSearch and `blackreach-mcp` are not public yet.** Huginn runs without
them. The README lists
[what works without StarSearch](../README.md#without-starsearch).

## Which page to read

| You want to | Read |
|---|---|
| Run it in a few minutes, without StarSearch | [QUICKSTART.md](QUICKSTART.md) |
| Run the Compose service with StarSearch | [README, "With StarSearch"](../README.md#with-starsearch) |
| See which rights the container has, or run it as a normal user | [DOCKER.md](DOCKER.md) |
| See every endpoint, with examples | [API.md](API.md). Every field is in [openapi.yaml](openapi.yaml) |
| Change a setting | [SETTINGS.md](SETTINGS.md) |
| Connect an agent over MCP | [mcp_server/README.md](../mcp_server/README.md) |
| Call it from Python | [sdk/python/README.md](../sdk/python/README.md) |
| Change the code | [CONTRIBUTING.md](../CONTRIBUTING.md) |
| Understand the whole suite | [WEB_TOOL_SUITE.md](https://github.com/Null-Phnix/Blackreach/blob/main/docs/WEB_TOOL_SUITE.md) in Blackreach |

## Older pages

Huginn started from the Blackreach code, and some pages still describe that
program: `ARCHITECTURE.md`, `ROADMAP.md`, `ROADMAP_TO_V4.md`,
`AUTONOMOUS_TASKS.md`, `beta-0.0.4-plan.md`, the session summary and
`development-notes/` here, and `examples/` in the root. `plans/`,
`UPGRADE_PLAN.md` and `v1.1-alpha-implementation.md` are finished plans for
Huginn 1.1. None of them is needed to run Huginn.
