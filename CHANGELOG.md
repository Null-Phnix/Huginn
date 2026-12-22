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
- **One queue for all searches.** An engine gets one search at a time, in the order the callers came, and rests at least 6 seconds after each. The same search within 5 minutes is answered from memory and marked `cached`. Callers that ask the same at the same time share one search.
- A caller that has no turn within 30 seconds gets `search_busy` with `retry_after_seconds`. `circuit_open` names a time too.
- Settings: `HUGINN_SEARCH_GAP_SECONDS`, `HUGINN_SEARCH_WAIT_SECONDS`, `HUGINN_SEARCH_CACHE_SECONDS`, `HUGINN_SEARCH_BLOCK_PAUSE_SECONDS`.
- The official APIs are told the exact version of Huginn in the `User-Agent` header. `HUGINN_API_CONTACT` adds a contact, and is empty unless you set it.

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
- Search results have to share words with the question. When the results of an engine do not, the next one is asked. When none fit, the best ones come back with `low_relevance: true`.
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
- An engine that answers with a bot check or HTTP 429 is left alone for 5 minutes at once, and twice as long each time it happens again, up to one hour. It was 30 seconds, after two failures.
- An engine is asked once in each turn. A failed page was asked for three times within two seconds before.
- `/v1/research` waits for the same queue before it reads Bing.
- **Brave is asked only by name.** It hides the addresses of its results on purpose, so it never gave one. The answer is now `links_hidden` in place of "no web results", and it does not count against the engine. Huginn does not follow the hidden links.
- **Bing gets the words that carry the question.** It could answer a whole question with pages about one word of it: "How many bones does an adult human have?" gave dictionary pages for "many". Names, numbers, quoted words and operators stay as they are. A short query, and one that is not clearly English, goes unchanged.

### Fixed
- A very long introduction without a full stop no longer runs into the info table below it, and Chinese and Japanese sentences count as sentences when a text is cut.
- **One slow page held up an answer**: `/v1/evidence` read its pages in groups, so a page that failed was replaced only when the whole group was done. It is now replaced at once. When a page has not loaded after 8 seconds, one more is opened beside it, and the first to give evidence are taken. A page that was left is named in `skipped`, and loads on into the cache.
- The status of a page is the one the site sent. A missing page or a bot check no longer counts as a success.
- Links and images in the Markdown have full addresses. Tables used only for layout become text.
- Two pages whose addresses differ only in upper and lower case no longer share a cache entry.
- A page that moves on while it is read is read where it ends, and the picture is of the same page as the text.
- After a 429 no new session asks the same host again.
- A circuit breaker counts a late or cancelled result only when it still says something about the host.
- `huginn scrape` and `huginn screenshot` replace an old picture only with a whole new one.
- A cancelled request no longer leaves a new browser session open.
- `huginn batch` reports a failure that came back as a result.
- **A full browser is no fault of a site or an engine.** When every StarSearch session is taken, a page read or a search waits and tries again within its own time, also with `max_retries: 0`. It pauses no engine, opens no circuit and slows down no site. If the browser stays full the answer is `browser_busy` with `retry_after_seconds`.
- Evidence requests together open no more pages at once than StarSearch has free sessions for. The limit was 4 for each request. When a page got no session in time and none gave evidence, the answer is `browser_busy` and not `no_evidence`.
- **The official sources give pages that fit the question.** "How tall is Mount Everest?" gave Stack Overflow posts before the Wikipedia page. Now the kind of question decides who is asked: Wikipedia for all, Stack Exchange only for programming, PubMed only for medicine and life science. Each source keeps its own order and they take turns. Words that only ask ("on what date did") are not sent, and "sank" and "sinking" count as one word.
- **An official source that fails is named.** Wikipedia answered HTTP 500 and the caller read that the official sources have nothing. Now the error names each failed source with its reason, `warnings` names it when other sources helped, and "have none" is said only when every source answered. A 5xx or 429 is tried once more after the time in `Retry-After`. A host that wants more than 5 seconds is left alone for that long.
- **Search results that fit the question go first.** A page of results passes when 3 in 10 fit, and the other 7 were read as well. Each result now says how it fits in `metadata.fit` (`full`, `partial` or `none`). One that shares no word with the question is listed, and its page is not read. `/v1/evidence` names it in `skipped`.
- **Questions in Chinese, Japanese and Thai find their passages.** A sentence without spaces counted as one word, so `/v1/evidence` and `query` found nothing on such pages.
- **Warnings, titles and author lines inside the text stay.** Every `<aside>` and `<header>` was removed. In the main part of a page only menus go now, and with `only_main_content: false` or `include_tags` none is removed.
- **`render_mode: light` does what it is asked.** It goes through the proxy that is set, keeps to `include_tags` and `exclude_tags`, gives full addresses, and reads short pages. It never opens a browser: a page with no text is `empty_content`, an HTTP error keeps its status, and actions, cookies, `wait_for`, `scroll`, `mobile`, `block_ads` and screenshots are refused with `unsupported_option`.
- **A search without results pauses no engine.** Two such searches by anyone paused both engines for 30 seconds. Now only an engine that refuses, fails or shows a page that cannot be read is paused. When Bing says it has nothing and DuckDuckGo then finds results that fit, that still counts against Bing, because it can answer a visitor it distrusts that way.
- **A search result says why its page is missing.** The item of a page that was blocked or could not be read looked like one that nobody had tried. Its `metadata` now has `error` and `error_code`, and `status_code` and `blocked_by` when they are known.
- **The row with the year of your question comes back whole.** With `query` and in `/v1/evidence`, a table row or list item that begins with a number of the question, such as `2026` in a list of winners, was often pushed out by text that repeats the other words. "Score" now finds "scored" too.
- **The `press` action sends a form with Enter.** It reported success and nothing happened. Enter in a field now sends its form as a browser does, and the answer holds the page that follows. A key that did nothing, and a form that could not be sent, is named in `warnings`.
- **A CSS selector that is not valid is refused as `bad_request`.** It visited the site three times and could make Huginn leave the whole host alone. Now `include_tags` and `exclude_tags` are checked before the visit, and `wait_for` and actions cost one visit. An element that does not appear no longer counts against the host either.
- **A timeout of the browser is a `timeout`.** It was reported as `navigation_failed`.
- **`wait_for: "load"` works.** It waited for an element with the name `load` and failed.
- **A command comes with the text that introduces it.** With `query` and in `/v1/evidence`, a code block right after a chosen passage was often left out, because it holds hardly a word of the question.
- `timeout` is for the whole scrape: every try, the waits between them and the wait for a free browser. It counted for each try, so 4 seconds could become 13. `/v1/scrape` and `/v1/evidence` also count the polite wait for the site, and stop when the caller hangs up.
- A Huginn that stops in the middle of a page no longer holds a browser session for an hour. While every session is taken, a scrape or a search now waits in StarSearch's own line.

### Removed
- **`failure_rate_5m` in the circuit breaker's numbers.** It was always 0, because nothing was ever counted for it.

### Security
- Raised the locked packages with known vulnerabilities: aiohttp, black, certifi, filelock, mcp, multidict, oauthlib, opentelemetry-api, pyasn1, PyJWT, soupsieve and urllib3.
- `orjson` has three open advisories and no fixed version. It comes with ChromaDB, and the way Huginn uses ChromaDB does not call it.
- Queries, fragments, user names and passwords in addresses are kept out of logs and errors. Failed jobs no longer repeat a library's error text.
- A PDF is fetched only from public addresses, checked again at each redirect, and read in a separate process with a time limit.
- On Python older than 3.11.5, pip installs a `soupsieve` with known faults, because no fixed version runs there.
- A public page can no longer lead Huginn to a private address. Each redirect is checked in light mode and for a PDF. Without StarSearch, every connection of the browser is checked too: redirects, frames, scripts, workers, WebSockets and WebRTC. `browser.allow_private_network` still turns this off.
- In light mode, the headers of a request go only to the site it names. A redirect to another site no longer gets them, whatever they are called.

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
