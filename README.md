# Huginn

[![Version](https://img.shields.io/badge/version-1.4.0-7c3aed?style=flat-square&labelColor=07061a)](https://github.com/Null-Phnix/Huginn)
[![Python](https://img.shields.io/badge/python-3.10%2B-4ade80?style=flat-square&labelColor=07061a)](https://www.python.org/)
[![Tests](https://github.com/Null-Phnix/Huginn/actions/workflows/tests.yml/badge.svg)](https://github.com/Null-Phnix/Huginn/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/license-MIT-facc15?style=flat-square&labelColor=07061a)](LICENSE)

Huginn reads web pages for programs and agents. It runs on your own machine and
has an HTTP API, a command line and an MCP server.

Ask a question about a page:

```bash
curl -X POST http://127.0.0.1:7432/v1/evidence \
  -H "Content-Type: application/json" \
  -d '{"query": "What is the maximum line length?",
       "urls": ["https://peps.python.org/pep-0008/"],
       "chars_per_source": 1200}'
```

You get the passages that fit, word for word, and where each one stands on the
page. No model is involved:

```json
{
  "success": true,
  "query": "What is the maximum line length?",
  "sources": [
    {
      "url": "https://peps.python.org/pep-0008/",
      "title": "PEP 8 – Style Guide for Python Code | peps.python.org",
      "text": "... ### Maximum Line Length\n\nLimit all lines to a maximum of 79 characters.\n\nFor flowing long blocks of text with fewer structural restrictions\n(docstrings or comments), the line length should be limited to 72\ncharacters. ...",
      "passages": [
        {"start_char": 7328, "end_char": 7744, "heading": "Maximum Line Length"}
      ],
      "page_version": "eb834d519b2f0bfb",
      "cached": false
    }
  ],
  "skipped": [],
  "warnings": []
}
```

This is a real answer from 22 December 2026, shortened. The whole one has about 1,200
characters of text from five passages, and some fields that are empty here.

## Quick start

You need Python 3.11.5 or newer and [uv](https://docs.astral.sh/uv/). You do not
need Docker or a model key.

```bash
git clone https://github.com/Null-Phnix/Huginn.git
cd Huginn
uv sync --locked
uv run playwright install chromium
uv run huginn serve
```

Then send the request above from a second terminal. The command line reads a page
without a server:

```bash
uv run huginn scrape https://example.com
```

Without an API key every program on this machine is let in, and nobody else.
Huginn does not start on another address than this machine's own until you set
`HUGINN_API_KEY` or `HUGINN_API_KEY_FILE`. [docs/QUICKSTART.md](docs/QUICKSTART.md)
shows how to make a key, and what the common errors mean.

## What it does

| | |
|---|---|
| Evidence | Finds and quotes the passages of several pages that fit a question. No model |
| Scrape | Turns a page or a PDF into Markdown, HTML, links or a screenshot. It can click and type first |
| Crawl | Reads a site page by page, with limits, and keeps to `robots.txt` |
| Map | Lists the pages of a site from its sitemaps and links |
| Search | Asks Bing or DuckDuckGo through a real browser, without a search key. Needs StarSearch |
| Extract | Fills a schema of yours, or one of ten templates, from a page. Needs a model |
| Research | Searches, reads and reports in several rounds, and checks each quote on its page. Needs a model |
| Watch | Tells a webhook when a page changes. Watches end with the server |
| Batch, schedule and jobs | Many pages at once, or at set times. Jobs can be read and cancelled by their id |
| Browser sessions | An open browser that you control command by command, with downloads and lasting profiles. Needs StarSearch |

## Without StarSearch

StarSearch is the browser daemon that Huginn was built around. **It is not public
yet, and neither is `blackreach-mcp`, the adapter for agents.** Huginn runs without
them, with Playwright:

| Works without it | Needs it |
|---|---|
| `/v1/scrape`, `/v1/crawl`, `/v1/map`, `/v1/graph`, `/v1/batch/scrape` | `/v1/search`, `/v1/seek` and the scores of the search engines |
| PDFs, reading in parts, passages for a question | `/v1/browser/*`: sessions, lasting profiles, downloads |
| `/v1/evidence` with `urls`. Without `urls` it searches only Wikipedia, PubMed and Stack Exchange | `/v1/evidence` with results from a web search engine |
| `/v1/extract`, with a model key | `render_mode: "starsearch"` |
| Watch, schedule, jobs, templates, replay | The Docker Compose service |

A search without StarSearch answers `search_engines_unavailable`. A browser
session answers 503. `/v1/research` needs a model key. It does not use
`/v1/search`. It opens Google and Bing result pages in the browser, and either
can answer Playwright with a bot check. Give it `urls` when you know them.

For agents there is a [bundled MCP server](mcp_server/README.md).

## With StarSearch

This is the container. It needs Docker Compose v2, which is the command
`docker compose` and not the older `docker-compose`.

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

The image has no browser of its own. [docs/DOCKER.md](docs/DOCKER.md) says which
rights the container has, and how to run it as a normal user.

## Command line

```bash
huginn                          # A menu
huginn scrape <url> --format markdown
huginn crawl <url> --depth 3 --limit 50
huginn map <url> --limit 5000
huginn graph <url> --max-depth 2
huginn extract <url> --template product
huginn batch urls.txt --operation scrape --concurrency 3
huginn search <query>
huginn research "your research question"
huginn memory reports           # What past research found
huginn watch add <url> --webhook https://myapp.example/hook   # Needs a running server
huginn watch check <url>
huginn templates                # The ten extraction templates
huginn serve --port 7432
huginn doctor                   # Checks the setup
huginn config                   # Shows the settings
eval "$(huginn completion --shell bash)"   # Or zsh, fish
```

The result goes to standard output and notes go to standard error. A command that
fails ends with 1. `huginn watch` talks to the server at `HUGINN_HOST` and
`HUGINN_PORT`, with `HUGINN_API_KEY` when that is set. The other commands need no
server.

## Limits

- Huginn does not solve bot checks. A page that shows one is an error that says so.
- StarSearch changes how the browser looks to a site. It gives you no other
  address, and no proxies come with Huginn.
- Many requests are named like those of Firecrawl and take its field names. It is
  not a full replacement. A Firecrawl option that Huginn does not have is refused.
- It runs on one machine. Jobs are kept in SQLite, which has to be 3.35 or newer.
- Huginn is not on PyPI. The package named `huginn` there is another project.
- `uv.lock` covers Python 3.11.5 and newer. Python 3.10 works with
  `pip install -e .`, but gets a `soupsieve` with known faults, because no fixed
  version runs there.

The crawler itself takes little time next to loading pages. On 22 December 2026 it
went through 101 made-up pages, with no browser and no network, in 0.05 seconds and
at most 0.29 MB of Python memory. That was on Linux x86_64 with Python 3.13, held to
4 of 16 CPU threads. The time varied by about a factor of two between runs.
It was measured shortly before the version was raised, so the saved result says 1.3.0.
`python benchmarks/bench.py` measures it on your machine.

## More to read

| You want to | Read |
|---|---|
| See every endpoint, with examples | [docs/API.md](docs/API.md) |
| Change a setting | [docs/SETTINGS.md](docs/SETTINGS.md) |
| Call it from Python | [sdk/python/README.md](sdk/python/README.md) |
| Connect an agent | [mcp_server/README.md](mcp_server/README.md) |
| Change the code | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Find any other page | [docs/START_HERE.md](docs/START_HERE.md) |
| Understand the suite of Blackreach, Huginn and StarSearch | [WEB_TOOL_SUITE.md](https://github.com/Null-Phnix/Blackreach/blob/main/docs/WEB_TOOL_SUITE.md) |

## Why I built this

I needed to read mythology texts for a knowledge base of mine. Firecrawl wanted
$0.005 a page, so a crawl of 10,000 pages was $50, and I do one every week. Huginn
started as BlackCrawl, a part of Blackreach that only fetched structured data.
Blackreach is for goals, such as "find me papers on state space models from 2024".
Huginn is for one known task, such as "read this product page and give me the price
as JSON".

In the Norse stories Huginn is one of Odin's two ravens. He flies over the world and
brings back news.

## License

MIT, see [LICENSE](LICENSE). Built by [Phnix](https://github.com/Null-Phnix).
