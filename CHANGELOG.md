# Changelog

## [Unreleased]

### Added
- **Evidence**: `POST /v1/evidence` searches, reads the best pages, and returns only the passages that fit a question, each with its address. `urls` reads up to 20 given pages instead. It uses no model. When the web search fails or does not fit, it searches Wikipedia, PubMed and Stack Exchange, and `searched` says so.
- **PDFs**: `/v1/scrape` reads a PDF as text, with a heading for each page.
- **Long pages in parts**: `max_chars` and `start_char` on `/v1/scrape` return one part, with an outline and the start of the next part. `page_version` makes a changed page the error `page_changed`. `query` returns only the passages that fit a question. `link_text_only` leaves the addresses of links and images out.
- **Official sources**: when Stack Exchange, PubMed or PMC refuses the browser, the Markdown comes from the site's own free API, and `metadata.official_source` names it. This is not done for a request with a proxy, cookies, headers, actions, element selectors or change tracking.
- **Search filters**: `country`, `language` and `tbs` (a time range) now have an effect. `metadata.applied_filters` and `metadata.ignored_filters` say which ones the results keep to, and why not.
- **Files from a browser session**: open one with `allow_downloads: true`, then use `GET /v1/browser/sessions/{id}/downloads` and `/downloads/file?download_id=`. This needs an API key and a StarSearch that has the download commands.
- New error codes: `file_download`, `page_changed`, `downloads_disabled`, `download_incomplete`, `ambiguous_download`, `no_fitting_results`, `no_evidence`.

### Changed
- **Passages for a question** (`/v1/evidence`, and `query` of `/v1/scrape`):
  - The introduction of a page goes in first, up to 40% of the size. The best passages and the rows of the info table that hold a word of the question get the rest. A page where no word of the question is found still gives no text.
  - The other rows of the info table get up to 20% of the size, after the passages that hold a word of the question that is not in the page title. What is still free goes to them too. A row without a value is never handed over.
  - Lists of sources, "see also" lists and menus are left out, unless the question asks for sources or nothing else on the page fits. They are found by their shape, so this works in other languages too.
  - Link addresses and link titles no longer count when passages are compared.
  - Passages are at most 350 characters, down from 900, and room that is left gets a piece of the next one.
  - Text before the first section has the page title as its heading, where it was empty.
  - Rows of the info table are never cut.
- `/v1/evidence` hands over the text of a link without its address and title, and an image as its alt text or not at all. `chars_per_source`, the ranges in `passages` and `page_version` count that text. To read on from a passage, send its `start_char` and the `page_version` to `/v1/scrape` with `link_text_only: true`. Code and addresses written as `<https://...>` stay. `/v1/scrape` with a `query` keeps its links.
- Search results have to share words with the question. An engine whose results do not is marked down and the next one is asked. When none fit, the best ones come back with `low_relevance: true`.
- A bot check is the error `captcha_detected`, whatever its HTTP status, and the message names the service. Huginn does not try to pass it.
- A page with no text is the error `empty_content`. It was a success with nothing in it.
- An address that gives a file and no page is the error `file_download`, at once. It was a slow `internal_error` or `navigation_failed`.
- Errors carry only text that Huginn wrote, and an HTTP status or a known browser code. Text from a library or a page is no longer repeated, so do not match on old messages. Use `error_code`.
- An address with a user name or password in it is refused.
- `/v1/circuit-breakers/reset` refuses an unknown or empty field. It used to reset every host.
- More than 3 extraction examples are refused. The rest used to be ignored.
- `huginn scrape` exits 1 when the page gave nothing of what was asked for, also for an HTTP error such as 404. `huginn screenshot` exits 1 when it fails. Notes such as "Wrote ..." go to standard error, so standard output is JSON alone.
- `requirements.txt` installs the `dev` extra too. `mcp` stays below version 2, which renamed a class the MCP server uses.
- `uv.lock` covers Python 3.11.5 and newer. The package still installs on Python 3.10.
- The Compose file looks for the key files below `$HOME`.
- README, quick start, contributing guide and MCP guide describe Huginn as it is now, and what works without StarSearch.

### Fixed
- The status of a page is the one the site sent. A missing page or a bot check no longer counts as a success.
- Links and images in the Markdown have full addresses. Tables used only for layout become text.
- Two pages whose addresses differ only in upper and lower case no longer share a cache entry.
- A page that moves on while it is read is read where it ends, and the picture is of the same page as the text.
- After a 429 no new session asks the same host again.
- A circuit breaker counts a late or cancelled result only when it still says something about the host.
- `huginn scrape` and `huginn screenshot` replace an old picture only with a whole new one.
- A cancelled request no longer leaves a new browser session open.
- `huginn batch` reports a failure that came back as a result.

### Security
- Raised the locked packages with known vulnerabilities: aiohttp, black, certifi, filelock, mcp, multidict, oauthlib, opentelemetry-api, pyasn1, PyJWT, soupsieve and urllib3.
- `orjson` has three open advisories and no fixed version. It comes with ChromaDB, and the way Huginn uses ChromaDB does not call it.
- Queries, fragments, user names and passwords in addresses are kept out of logs and errors. Failed jobs no longer repeat a library's error text.
- A PDF is fetched only from public addresses, checked again at each redirect, and read in a separate process with a time limit.
- On Python older than 3.11.5, pip installs a `soupsieve` with known faults, because no fixed version runs there.

## [1.2.0] - 2026-05-06

### Added
- **REST API endpoints for templates**: `GET /v1/templates` lists all 10 extraction templates with schemas, `GET /v1/templates/{name}` gets a single template's full details.
- **REST API endpoints for research memory**: `GET /v1/memory/query` (semantic search), `GET /v1/memory/reports` (list all reports), `DELETE /v1/memory/reports/{id}` (delete report), `GET /v1/memory/related` (find related topics).
- **Full interactive CLI rebuilt with Click**:
  - `huginn` (no args) → interactive REPL menu with ASCII banner
  - Commands: `scrape`, `extract`, `crawl`, `search`, `map`, `research`, `serve`, `templates`, `config`, `doctor`
  - `doctor` now launches Chromium to verify Playwright is truly working, not just importable.
  - `--version` flag works.
- **Click-based subcommands** with full `--help` for every command and consistent option style (`--port`, `--depth`, `--limit`, etc.).
- **New CLI tests** (`tests/test_cli.py`) using `click.testing.CliRunner` — 4 tests covering help, templates, doctor, config.

### Fixed
- `_config.server.data_dir` typo in `/v1/research` and memory APIs → now uses correct path.
- Template/memory API endpoints were accidentally defined at module level (outside `create_app`); they now live inside the factory function and register correctly.
- Duplicate `get_template_api` definition removed, bad indentation on dict lines fixed.
- `huginn/cli.py` fully rewritten (640 lines) replacing the old basic argparse script.

### Changed
- `pyproject.toml` now formally requires `click` (already present via transitive deps, now explicit).
- `prompt-toolkit` added for future interactive enhancements.

## [1.1.0] - Unreleased

### Added
- **Extractor Templates** (`huginn/templates.py`) — 10 battle-tested extraction schemas:
  `product`, `article`, `job_posting`, `real_estate`, `person`, `event`, `review`, `faq`, `recipe`, `research_paper`
  Each template includes a JSON schema, field guides (hints for the LLM on where to find data), system prompt, and merge strategy.
- **Template API integration** — `POST /v1/distill` now accepts a `template` field (e.g. `"template": "product"`) that auto-populates schema, system prompt, and field guides.
- **JSON repair pipeline** (`extractor.py`) — 6-step progressive fallback for when LLMs return malformed JSON:
  1. Direct parse after stripping markdown wrappers
  2. Outermost object via bracket matching
  3. Regex object extraction
  4. Array extraction and wrapping
  5. Automatic repair (trailing commas, unescaped newlines, comments)
  6. Graceful degradation to `{"raw_response": ...}` with parse flag
- **Schema-guided retry** (`extractor.py`) — each failed attempt gets context about what fields failed validation, improving extraction success rate.
- **Field-level validation reporting** — `_validate_schema` now reports per-field type errors and nested required-field violations, not just top-level.
- **Research Memory** (`huginn/memory.py`) — persistent ChromaDB vector store for accumulated research knowledge:
  - Semantic search over findings, citations, and page snippets
  - Chunking with overlap for long pages
  - Filter by type (`finding`, `citation`, `snippet`, `report_summary`) and report ID
  - `ResearchMemory.query()`, `get_related_topics()`, `get_all_reports()`, `delete_report()`
- **DeepResearcher persistence** — Research reports are automatically persisted to vector memory after synthesis.
- **ResearchMemory integration in API** — `/v1/research` endpoint auto-initializes `ResearchMemory` if `HUGINN_DATA_DIR` is configured.
- **defusedxml** added to dependencies for XML bomb protection.
- **chromadb** added to dependencies for vector storage.

### Changed
- **Stealth claims corrected** — README and `__init__.py` docstrings no longer claim StarSearch Rust daemon with "15 JS modules, 80+ fingerprints." Stealth is now accurately described as Playwright + patches (webdriver removal, plugin spoofing, viewport normalization).
- **`_build_prompt`** signature updated to include `output_format` parameter; `text` format prompt now correctly asks for plain text instead of JSON.
- **`_update_beliefs`** now takes an `errors` parameter to track validation failures.
- **`pyproject.toml`** dependencies updated to include `chromadb` and `defusedxml`.

### Fixed
- **Syntax error** in `extractor.py` Google call (unterminated f-string literal on Gemini API URL).
- **Missing dependency** `cryptography` was discovered manually installed but not in pyproject.toml (already present in Blackreach, added here for shared code path).
- **Extractor test updates** — `test_extractor.py` updated to pass `output_format` and `errors` params matching new signatures. All 35 extractor tests pass.
- **Template tests** (`tests/test_templates.py`) — 7 tests covering all 10 built-in templates.
- **Memory tests** (`tests/test_memory.py`) — 6 tests covering initialization and chunking (with a bugfix for edge-case chunking loop on short text).

## [1.0.0] — Initial Release

- Firecrawl-compatible API: `/v1/scrape`, `/v1/crawl`, `/v1/map`, `/v1/extract`, `/v1/search`, `/v1/research`, `/v1/watch`, `/v1/flock`
- Playwright-based browser with stealth patches
- DOM walker with semantic role extraction
- Autonomous Deep Researcher with multi-hop investigation
- Page change detection monitoring
- Async job queue with SQLite backend
- LLM extraction via OpenAI, Anthropic, Google, Ollama
- Rate limiting, circuit breakers, robots.txt support
- Docker one-liner deployment

## [1.2.1] - 2026-05-08

### Fixed
- **Interactive REPL command dispatch**: full command names (`scrape`, `config`, etc.) are now recognised, not only single-letter keys (`s`, `o`)
- **Case-sensitive dispatch bug**: capital `M` (`memory`) and `W` (`watch`) collided with `.lower()` converting to `m`/`w`, causing those commands to silently fail; now checks uppercase identity for `M`/`W`
- Unknown commands print an error instead of silently ignoring input

### Added
- Regression tests for interactive-mode dispatch (`map`, `memory`)
