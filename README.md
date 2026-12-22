# Huginn — Odin's Raven 🜏

> *Huginn (Old Norse: "thought") is one of Odin's ravens — he flies across the world and brings back information.*

[![Version](https://img.shields.io/badge/version-1.3.0-7c3aed?style=flat-square&labelColor=07061a)](https://github.com/Null-Phnix/Huginn)
[![Python](https://img.shields.io/badge/python-3.10%2B-4ade80?style=flat-square&labelColor=07061a)](https://www.python.org/)
[![Tests](https://github.com/Null-Phnix/Huginn/actions/workflows/tests.yml/badge.svg)](https://github.com/Null-Phnix/Huginn/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/license-MIT-facc15?style=flat-square&labelColor=07061a)](LICENSE)

**Local-first search, scraping, crawling, extraction, browser-session, and job API.**

> Huginn is the data plane in the Blackreach/StarSearch suite. See the
> [suite architecture and honest replacement boundary](https://github.com/Null-Phnix/Blackreach/blob/main/docs/WEB_TOOL_SUITE.md).
>
> **StarSearch and `blackreach-mcp` are not public yet.** Huginn runs without
> them, on Playwright. See [what works without StarSearch](#without-starsearch).

---

## Table of Contents

- [Why I Built This](#why-i-built-this)
- [What It Does](#what-it-does)
- [Honest Boundaries](#honest-boundaries)
- [Near-Term Direction](#near-term-direction)
- [Quick Start](#quick-start)
- [Without StarSearch](#without-starsearch)
- [With StarSearch](#with-starsearch)
- [Replacement Boundary](#replacement-boundary)
- [Architecture](#architecture)
- [Benchmarks](#benchmarks)
- [CLI](#cli)
- [API Endpoints](#api-endpoints)
- [Templates](#templates)
- [Installation](#installation)
- [Environment](#environment)
- [License](#license)

---

## Why I Built This

Huginn started as **BlackCrawl** — a stripped-down Blackreach focused on structured data extraction. I needed to scrape mythology texts for Bifrost (my knowledge base project) and Firecrawl wanted $0.005 per page. For a 10,000-page crawl that's $50. Per crawl. I do this weekly.

The rebrand to Huginn wasn't just a name change — it established a clean product boundary. Blackreach owns goal-driven browsing; Huginn owns deterministic web operations, durable jobs, caching, and policy. StarSearch owns browser execution. `blackreach-mcp` is the one adapter agents should register in the full suite.

Blackreach handles "go find me state space model papers from 2024." Huginn handles "scrape this product page and give me structured JSON with price, availability, and specs." The Docker Compose service selects StarSearch and fails closed if it is unavailable. A direct install uses Playwright unless you set `HUGINN_BROWSER_BACKEND=starsearch`.

---

## What It Does

| Feature | What It Does |
|---------|-------------|
| **Search** | Keyless browser-rendered search. Needs StarSearch |
| **Evidence** | A question → quoted passages from several pages, each with its address. No model |
| **Scrape** | URL or PDF → Markdown, HTML, links, screenshot, actions, and metadata |
| **Crawl** | Entire sites recursively with depth limits, dedup, robots.txt respect |
| **Map** | The pages of a site, from its sitemaps and its links, as a list or as a graph (nodes + edges) |
| **Extract** | Structured data via LLM-guided templates (10 built-in schemas) |
| **Research** | Searches, reads and reports on a question in several rounds. Each quote is checked on its page, and the result is kept in a local ChromaDB memory. Needs a model |
| **Watch** | Page change detection with webhook notifications. A bot check or an error page is no change. Watches end with the server |
| **Batch/jobs** | Durable IDs, polling, cancellation, replay, and persisted state |
| **Browser sessions** | Authenticated StarSearch lifecycle, named persistent profiles, typed commands, and file downloads. Needs StarSearch |
| **Stream/cache** | SSE/NDJSON progress, success-only caching (in memory, at most 100 MB), and request tracing |

---

## Honest Boundaries

- StarSearch changes browser identity signals; it does not create a new IP, residential egress, or geographic location.
- `direct` egress is the default. Real rotation requires explicitly configured proxy endpoints; unhealthy endpoints cool down and no proxy policy silently falls back to direct.
- Browser sessions are local, authenticated, capacity-limited StarSearch sessions. Named contexts preserve Chromium profile state on this host, but runtime session IDs do not survive restart. This is not managed multi-host Browserbase, public live view, or durable remote CDP.
- Downloads stay in StarSearch, in a folder of the session's own, and are removed when the session closes. A download is named by the id Chromium gave it, in StarSearch and in Huginn. Huginn streams a file in 8 MB pieces and checks the id, offset and size of each, so it never holds a whole file. A download that is not complete is a 409 `download_incomplete`. The file name a page suggested comes only with the visit's answer (`result.download.began`): Huginn passes it on as JSON and never uses it as a path or in a header. Downloads need a StarSearch that has the download commands. With an older one, a session that asks for downloads is closed at once with `starsearch_downloads_unsupported`.
- Browser-origin access is disabled by default. Set `HUGINN_CORS_ORIGINS` to a comma-separated allowlist only for a trusted UI; wildcard CORS requires API authentication.
- The Docker image does not install Playwright Chromium; StarSearch is its only browser. A compatibility image must be built explicitly with `HUGINN_INSTALL_PLAYWRIGHT_BROWSER=1` and still requires `HUGINN_ALLOW_PLAYWRIGHT_FALLBACK=true` at runtime. The Compose file sets that to `false`, so the change needs a Compose override.
- Structured LLM extraction needs a configured model and its key. Search, scrape, crawl, screenshots, and browser commands do not need an LLM key.
- Every StarSearch browser session is forced through a private loopback gateway that resolves, validates, and connects to the exact destination address. Redirects and subresources remain revalidated. This is application/process-level enforcement, not a kernel namespace or cgroup policy against arbitrary future raw-socket browser features. The Playwright browser goes through a small gateway of the same kind inside Huginn. With a proxy of your own, Huginn checks the address, but the proxy looks the name up again by itself.
- Keyless search renders Bing and DuckDuckGo through StarSearch. Brave is asked only by name (`engine: "brave"`): it hides the addresses of its results on purpose, Huginn does not follow the hidden links, and the answer is `links_hidden`. Health scoring and a bounded circuit breaker choose between them; this improves engine resilience but does not create independent network egress because both use one configured provider lease across SERP fallback and optional result scraping. Exhausted configured inventory fails closed before search.

## Near-Term Direction

1. An explicitly scoped remote debugging boundary for local operators.
2. Provider plugins for managed proxy inventory, health checks, and geographic/session policy.
3. Optional kernel-enforced browser network isolation for deployments needing a boundary stronger than the current per-process gateway.
4. Multi-host recovery and durable live-session orchestration.

---

## Quick Start

This needs no StarSearch, no Docker and no model key. It needs Python 3.11.5 or
newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Null-Phnix/Huginn.git
cd Huginn
uv sync --locked
uv run playwright install chromium
uv run huginn serve
```

In a second terminal:

```bash
curl http://127.0.0.1:7432/health/ready
curl -X POST http://127.0.0.1:7432/v1/scrape \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'
```

Without an API key every caller on this machine is let in. Set `HUGINN_API_KEY`,
or `HUGINN_API_KEY_FILE`, before you listen on anything but `127.0.0.1`.
[docs/QUICKSTART.md](docs/QUICKSTART.md) has the longer version.

## Without StarSearch

StarSearch is the browser daemon Huginn was built around. It is not public yet.

| Works without it | Needs it |
|---|---|
| `/v1/scrape`, `/v1/crawl`, `/v1/map`, `/v1/graph`, `/v1/batch/scrape`, with Playwright | `/v1/search`, `/v1/seek` and the search engine scores |
| PDFs, reading in parts, passages for a question | `/v1/browser/*`: sessions, persistent contexts, downloads |
| `/v1/evidence` with `urls`. Without `urls` it searches only Wikipedia, PubMed and Stack Exchange | `/v1/evidence` with results from a web search engine |
| `/v1/extract`, with a model key | `render_mode: "starsearch"` |
| Watch, schedule, jobs, templates, replay | The Docker Compose service |

A search without StarSearch answers `search_engines_unavailable`. A browser
session answers 503. `/v1/research` needs a model key. It does not use
`/v1/search`: it opens Google and Bing result pages in the browser, and either
can answer Playwright with a bot check. Give it `urls` when you know them.

## With StarSearch

Make these three files before the first start. Without `llm.env` Compose stops.
When one of the others is missing, Docker makes a folder of that name and Huginn
does not start:

| File | Holds | Other place |
|---|---|---|
| `$HOME/.config/huginn/api-key` | The key callers have to send | `HUGINN_API_KEY_FILE` |
| `$HOME/.config/starsearch/tcp-token` | The token of the StarSearch daemon | `STARSEARCH_TCP_TOKEN_FILE` |
| `$HOME/.config/huginn/llm.env` | The model key, such as `XAI_API_KEY=...`. May be empty | `HUGINN_LLM_ENV_FILE` |

The first two must be regular files with mode `0600`, owned by the user in
`HUGINN_SECRET_OWNER_UID` (1000 when unset). Run Compose as the user who owns
them: with `sudo`, `$HOME` is another folder.

```bash
docker compose up -d --build
curl --fail http://127.0.0.1:7432/health/ready
```

```bash
# Scrape a URL
curl -X POST http://127.0.0.1:7432/v1/scrape \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "formats": ["markdown"], "render_mode": "starsearch"}'

# Start a durable crawl job
curl -X POST http://127.0.0.1:7432/v1/crawl \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://docs.python.org/3", "max_depth": 1, "limit": 10}'

# Search through StarSearch
curl -X POST http://127.0.0.1:7432/v1/search \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"query": "Prometheus monitoring", "limit": 5}'

# Inspect the scores and circuit state used by automatic engine selection
curl http://127.0.0.1:7432/v1/search/engines \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)"

# Open or create a host-local persistent browser context. The API key must be
# configured; named contexts never accept raw per-request proxy credentials.
curl -X POST http://127.0.0.1:7432/v1/browser/sessions \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"context_id":"my-research","context_mode":"open_or_create","allowed_domains":["example.com"],"allow_evaluate":false,"allow_cookie_access":false}'

# Keep the files a page downloads. Downloads are off unless a session asks, and
# need the API key: a session's files go back only to the key that opened it.
curl -X POST http://127.0.0.1:7432/v1/browser/sessions \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"allow_downloads":true}'
# A navigate to a file answers with result.download.began: the downloads that
# began in the tab right after the visit, each with "id" and "suggested_filename".
# The list shows what began, not which one the visit started: a script on the
# page can add to it. Fetch a file by its id once the list shows it complete.
curl "http://127.0.0.1:7432/v1/browser/sessions/$SID/downloads" \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)"
curl -o report.pdf "http://127.0.0.1:7432/v1/browser/sessions/$SID/downloads/file?download_id=$DOWNLOAD_ID" \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)"

# Preview retention/quota cleanup. Applying requires an explicit dry_run=false.
curl -X POST http://127.0.0.1:7432/v1/browser/contexts/prune \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"dry_run":true}'

# Recover a quarantined profile only after StarSearch proves no process owns it.
curl -X POST http://127.0.0.1:7432/v1/browser/contexts/my-research/recover \
  -H "Authorization: Bearer $(<~/.config/huginn/api-key)" \
  -H "Content-Type: application/json" \
  -d '{"confirm":true}'
```

The context's locale, egress identity, domain/internal-network policy, and
evaluate/cookie permissions are fixed on first creation. Reopening with weaker
or different policy fails with `context_config_mismatch`. A StarSearch restart
marks Huginn runtime handles `interrupted`; a Huginn crash can be recovered by
listing contexts and closing the daemon-authoritative `active_session_id`.
Context responses use `context_id`; deprecated `id` (session create) and `name`
(list/delete) aliases are temporarily returned so existing clients can migrate.
Session and scrape responses expose StarSearch's authoritative `egress`
descriptor. Huginn rejects browser runtimes that do not attest
`gateway_enforced=true` and `resolution=local_frozen`; provider-selection data
is nested separately and never presented as proof of network enforcement.

`render_mode` accepts `auto`, `full`, `starsearch`, and `light`. Use
`starsearch` when the request must use the shared daemon and fail closed; use
`light` for a plain HTTP request with no browser. It goes through a proxy that
is set, and refuses what needs a browser: actions, cookies, `wait_for`,
`scroll`, `mobile`, `block_ads` and screenshots.

---

## Replacement Boundary

| Capability | Local suite path | Boundary |
|---|---|---|
| **Deterministic web work** | Huginn REST/jobs/cache/streaming | Useful Firecrawl-style operations, not full wire compatibility |
| **Browser execution** | StarSearch local pool | No managed multi-host fleet or public live-view/CDP service |
| **Proxying** | Direct or configured static endpoints | No bundled residential/mobile proxy network |
| **Agent access** | One `blackreach-mcp` stdio adapter | Not public yet. Until then, use the [bundled MCP server](mcp_server/README.md) |
| **Operations** | Loopback services, bearer auth, metrics, persisted SQLite | Operator owns capacity, egress, upgrades, and recovery |

---

## Architecture

```
Agents ──▶ blackreach-mcp ──┬──▶ Huginn ──▶ StarSearch browser pool
                            │      │
                            │      ├──▶ SQLite jobs/replay, cache in memory
                            │      ├──▶ proxy provider/leases
                            │      └──▶ optional extraction LLM
                            └──▶ Blackreach goal orchestrator
```

---

## Benchmarks

Deterministic crawl throughput (fake scraper, no network):

| Graph | Workers | Pages | Time | Pages/sec |
|-------|---------|-------|------|-----------|
| Chain (depth 50) | 3 | 50 | 0.06s | **899** |
| Tree (branching 3, depth 3) | 5 | 40 | 0.05s | **737** |
| Star (hub + 100 leaves) | 5 | 101 | 0.06s | **1,671** |

Peak memory: **< 0.1 MB** for 100-page crawls.

Run your own: `python benchmarks/bench.py`

---

## CLI

```bash
huginn                          # Interactive mode with ASCII banner
huginn scrape <url> --format markdown
huginn crawl <url> --depth 3 --limit 50
huginn map <url> --limit 5000
huginn extract <url> --template product
huginn graph <url> --max-depth 2
huginn batch urls.txt --operation scrape --concurrency 3
huginn memory reports           # What past research found
huginn watch add <url> --webhook https://myapp.com/hook   # Needs a running server
huginn watch check <url>
huginn search <query>
huginn research "your research question"
huginn templates                # List all 10 extraction schemas
huginn serve --port 7432
huginn doctor                   # Check configured runtime and system health
huginn config                   # Show current config
eval "$(huginn completion --shell bash)"   # Or zsh, fish
```

The result goes to standard output and notes go to standard error. A command that fails ends with 1.
`huginn watch` talks to the server at `HUGINN_HOST` and `HUGINN_PORT`, with `HUGINN_API_KEY` when that is set. The other commands need no server.

---

## API Endpoints

Fields are written in snake_case. A field Huginn does not know is refused with
HTTP 422, and the error names it. `/v1/scrape`, `/v1/crawl`, `/v1/map`,
`/v1/extract`, `/v1/search`, `/v1/batch/scrape` and their native routes also take
camelCase names, as clients made for Firecrawl write them, and the `origin` field
those clients add. A Firecrawl option that Huginn does not have is refused too.

### Canonical Suite Surface

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health`, `/health/ready`, `/health/live` | GET | Health, readiness (503 when not ready) and liveness |
| `/health/detailed`, `/v1/metrics` | GET | Authenticated egress, pool, and operation detail |
| `/v1/search` | POST | Browser-rendered keyless search. `search_options` takes `country`, `language` and `tbs` (a time range). An engine that can keep to them goes first, and `metadata.ignored_filters` names each one the results do not keep to. When an automatic search finds nothing, look in `metadata.attempts` instead. All callers share one queue: an engine gets one search at a time, with a pause after each. The same search within some minutes is answered from memory (`metadata.cached`). When no engine has a turn in time the answer is `search_busy` with `retry_after_seconds`, never an empty list. `metadata.fit` of a result says whether it fits the question (`full`, `partial` or `none`), and the page of a result with `none` is not read. `browser_busy` means that every session of the local browser stayed taken |
| `/v1/search/engines` | GET | Live health scores and circuit state of each search engine |
| `/v1/scrape` | POST | Scrape one URL with formats/actions/screenshot. A click, typing, a key press or a choice in a list is done at most once: when the request fails after it, nothing is tried again, the error says so and `retryable` is false. `max_chars` and `start_char` read a long page in parts, and `page_version` from the last part makes sure the page is still the same; `query` returns the introduction, the info table and the passages that fit a question, and leaves lists of sources and menus out unless the question asks for sources or nothing else fits. `link_text_only` leaves the addresses and titles of links and images out. PDFs are read as text. When Stack Exchange, PubMed or PMC refuses the browser, markdown comes from the site's own free API and `metadata.official_source` names it. A request with a proxy, cookies, headers, actions, element selectors or change tracking gets the refusal |
| `/v1/crawl` | POST | Start a crawl job. It returns at most `limit` pages of the site the start page led to. A host with and without a leading `www.` counts as one site, and each has its own `robots.txt`. A linked page that redirects out of the site, or to a path that `robots.txt` or the request does not allow, is left out, and `warnings` names it. `webhook_url` gets a POST when the job ends, also when a stop of the service cut it off. The stop waits up to 5 seconds for it. Webhooks go only to public addresses |
| `/v1/crawl/{id}` | GET | Poll a crawl job. A crawl that read no page is `failed` with `error`. When some pages failed it is `completed` with `partial: true`, and `warnings` names each page that was not read |
| `/v1/crawl/{id}`, `/v1/crawl/{id}/cancel` | DELETE, POST | Cancel a crawl job. One that is over keeps its result, and `status` says how it ended |
| `/v1/map` | POST | List the pages of a site. `warnings` names sitemaps that could not be read. A site that cannot be read at all is an error |
| `/v1/extract` | POST | Start structured extraction |
| `/v1/extract/{id}` | GET | Poll an extraction job |
| `/v1/evidence` | POST | Search, read the best pages, and return from each its introduction, its info table and the passages that fit a question, with its address. `chars_per_source` (500 to 20,000, default 5,000) is the size for one page. The introduction gets at most 40% of it. Links are given as their text, without addresses. To read on from a passage, send its `start_char` and the `page_version` to `/v1/scrape` with `link_text_only: true`. `urls` reads given pages instead of searching. When the engines fail or their results do not fit, Wikipedia, PubMed and Stack Exchange are searched instead. `searched` says so, `warnings` names them, and `retry_after_seconds` says when web search is back if that is known. Wikipedia is asked in the language of the question for German, French, Spanish, Italian, Portuguese and Dutch, and in English for all others. A question about several names gets a page for each. No model |
| `/v1/batch/scrape` | POST | Start a durable batch scrape |
| `/v1/batch/scrape/{id}` | GET/DELETE | Poll or cancel a batch job. One that is over keeps its result |
| `/v1/browser/sessions` | POST/GET | Create or list authenticated browser sessions |
| `/v1/browser/sessions/{id}` | GET/DELETE | Read or close one browser session |
| `/v1/browser/sessions/{id}/commands` | POST | Execute a typed StarSearch command. A `navigate` that turns into a file download returns `result.download.began`: the downloads that began in the tab right after the visit, each with `id` and `suggested_filename`. It shows what began, not which download the visit started: a script on the page can add to it. `suggested_filename` is text from a page. In a session with downloads off it is a 403 `downloads_disabled`. When StarSearch could not read what began it is a 409 `ambiguous_download` |
| `/v1/browser/sessions/{id}/downloads` | GET | The session's downloads: `id`, `size` and `complete`. No file names: a name comes only with `began`. Needs a session opened with `allow_downloads: true` |
| `/v1/browser/sessions/{id}/downloads/file?download_id=` | GET | One complete download as `application/octet-stream`, streamed from StarSearch in checked 8 MB pieces. The header names the file by its id. A download that is not complete yet is a 409 `download_incomplete` |
| `/v1/browser/contexts` | GET | List authenticated host-local persistent contexts |
| `/v1/browser/contexts/prune` | POST | Preview or explicitly apply inactive retention/quota pruning |
| `/v1/browser/contexts/{context_id}/recover` | POST | Confirmed fail-closed quarantine recovery |
| `/v1/browser/contexts/{context_id}` | DELETE | Delete an inactive persistent context and profile |

### Native Huginn Surface

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/probe` | POST | Native scrape route behind `/v1/scrape` |
| `/v1/sweep` | POST | Native crawl route with SSE/NDJSON support |
| `/v1/flock` | POST | Native batch operation |
| `/v1/distill` | POST | Structured LLM extraction with a `schema`, a `template` or a `prompt`. An answer of the model that cannot be used is a failed job |
| `/v1/seek` | POST | Health-selected Bing or DuckDuckGo search through StarSearch |
| `/v1/chart`, `/v1/graph` | POST | Site map and BFS graph |
| `/v1/research` | POST | Research in several rounds, kept in memory. With `urls` it reads those pages and searches nothing. Without a key for the model it refuses at once. `verified` says whether a quote stands on its page |

### Templates & Memory

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/templates` | GET | List all extraction templates |
| `/v1/templates/{name}` | GET | Single template schema + field guides |
| `/v1/memory/query` | GET | Search the research memory by meaning. `type` is `finding`, `citation` or `report_summary` |
| `/v1/memory/reports` | GET | List all research reports |
| `/v1/memory/reports/{id}` | DELETE | Delete a report and its findings. 404 for an unknown one |
| `/v1/memory/related` | GET | Find related topics |

### Watch & Schedule

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/watch` | POST | Start page change detection. `selectors` limits it to parts of the page |
| `/v1/watch/{url}` | GET | Watch status |
| `/v1/watch/{url}/check` | POST | Manual check |
| `/v1/watch/{url}` | DELETE | Stop watching |
| `/v1/watches` | GET | List all watches |
| `/v1/schedule` | POST/GET | Create or list cron and interval schedules. `job_type` is `sweep`, `distill` or `flock`, and `request` is the body of that job. Times are UTC. A schedule skips a turn while its last job still runs. After the last turn of a cron with a year, `next_run` is empty. `webhook_url` hears of each start, with the `job_id` |
| `/v1/schedule/{id}` | GET/DELETE | Read or delete a schedule |
| `/v1/schedule/{id}/pause`, `/v1/schedule/{id}/resume` | POST | Pause or resume a schedule. Resume answers 400 when it can never run again |

### Jobs, Replay & Circuit Breakers

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/jobs` | GET | List jobs |
| `/v1/jobs/{id}` | DELETE | Delete a job and its result, and stop it when it still runs. Without this, a job is deleted one hour after it ended |
| `/v1/replay`, `/v1/replay/{id}`, `/v1/replay/stats` | GET | The log of past scrapes |
| `/v1/replay/cleanup` | DELETE | Delete old entries of that log |
| `/v1/circuit-breakers` | GET | Hosts Huginn has stopped asking for a while, and when it tries again |
| `/v1/circuit-breakers/reset` | POST | Reset one host with `{"domain": "..."}`, or all with `{}` |

The full schema is in [docs/openapi.yaml](docs/openapi.yaml), and at `/docs` on a running server.

---

## Templates

10 built-in extraction schemas, each with field guides that tell the model where to look:

| Template | Use case |
|----------|----------|
| `product` | E-commerce listings — price, availability, specs |
| `article` | News/blog posts — title, author, publish date, summary |
| `job_posting` | Careers pages — role, company, salary, requirements |
| `real_estate` | Property listings — price, beds, baths, location |
| `person` | Profiles — name, title, company, links |
| `event` | Event pages — date, venue, tickets, lineup |
| `review` | Review aggregators — rating, text, reviewer, date |
| `faq` | FAQ pages — question, answer, category |
| `recipe` | Food sites — ingredients, steps, time, nutrition |
| `research_paper` | Academic PDFs — title, authors, abstract, citations |

---

## Installation

Huginn is not on PyPI. The package named `huginn` there is another project.

```bash
git clone https://github.com/Null-Phnix/Huginn.git
cd Huginn
uv sync --locked --extra dev
uv run playwright install chromium
```

`uv.lock` covers Python 3.11.5 and newer. Python 3.10 works with
`pip install -e .`, but gets a `soupsieve` with known faults, because no fixed
version runs there.

The Docker image is built from the same lock file with `--locked`, so a build
fails when `pyproject.toml` and the lock differ.

## Environment

[`.env.example`](.env.example) lists the settings. `huginn serve` also reads a
`.env` file. The most used ones are:

| Variable | Purpose |
|---|---|
| `HUGINN_HOST` | `127.0.0.1`; opt into wider exposure deliberately |
| `HUGINN_PORT` | `7432` |
| `HUGINN_API_KEY` | Bearer key callers have to send. Empty means no check |
| `HUGINN_API_KEY_FILE` | The same key from a file, and it wins over `HUGINN_API_KEY`. Bearer key file; must be regular, non-symlinked, owner-only (`0600` or stricter) |
| `HUGINN_SECRET_OWNER_UID` | Explicit owner UID for a host secret bind-mounted into the root-run Compose container; omit for direct installs |
| `HUGINN_DATA_DIR` | Persistent state root. `~/.huginn` by default; Compose uses `/data` |
| `HUGINN_BROWSER_BACKEND` | `playwright` by default; Compose sets `starsearch` |
| `HUGINN_STARSEARCH_TCP` | Authenticated daemon address, normally `127.0.0.1:7676` |
| `HUGINN_STARSEARCH_TOKEN_FILE` | StarSearch TCP bearer-token file; same regular-file, owner, and mode checks apply |
| `HUGINN_ALLOW_PLAYWRIGHT_FALLBACK` | `false` by default. With the StarSearch backend, `true` lets Playwright step in |
| `HUGINN_LLM_PROVIDER`, `HUGINN_LLM_MODEL` | `openai` (default), `anthropic`, `google`, `xai` or `ollama`, and the model. Used by extraction, research and summaries |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `XAI_API_KEY`, `OLLAMA_API_KEY` | The key of that provider |
| `OLLAMA_BASE_URL` | `https://ollama.com/v1` by default. Set it to `http://127.0.0.1:11434` for a local Ollama, which needs no key |
| `HUGINN_RATE_LIMIT`, `HUGINN_LOG_LEVEL` | `100/minute` and `INFO` |
| `HUGINN_CORS_ORIGINS` | Empty by default; comma-separated trusted browser origins |
| `HUGINN_PROXY_PROVIDER` | `direct` or `static`; direct means host egress |
| `HUGINN_PROXY_URLS_FILE` | Secret proxy-endpoint file; same regular-file, owner, and mode checks apply |
| `HUGINN_PROXY_ROTATION` | `round_robin` or `sticky` |
| `HUGINN_SEARCH_GAP_SECONDS` | `6`; how long a search engine rests after each search. Up to half longer by chance |
| `HUGINN_SEARCH_WAIT_SECONDS` | `30`; how long a caller waits for a turn before it gets `search_busy` |
| `HUGINN_SEARCH_CACHE_SECONDS` | `300`; how long the same search is answered from memory. `0` turns that off |
| `HUGINN_SEARCH_BLOCK_PAUSE_SECONDS` | `300`; how long an engine is left alone after a bot check or HTTP 429. Doubles each time until a search works, up to one hour |
| `HUGINN_API_CONTACT` | Empty. A page or address that says who runs this Huginn. When set, it is sent to Wikipedia, PubMed, PMC and Stack Exchange in the `User-Agent` header |
| `HUGINN_DB_PATH` | Explicit SQLite path, otherwise derived from `HUGINN_DATA_DIR` |

---

## License

MIT — see [LICENSE](LICENSE)

---

Built with ❤️ by [Phnix](https://github.com/Null-Phnix)
