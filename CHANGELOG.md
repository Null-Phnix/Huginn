# Changelog

## [Unreleased]

### Added
- **One queue for all searches.** An engine gets one search at a time, in the order the callers came, and rests at least 6 seconds after each. The same search within 5 minutes is answered from memory and marked `cached`. Callers that ask the same at the same time share one search.
- A caller that has no turn within 30 seconds gets `search_busy` with `retry_after_seconds`. `circuit_open` names a time too.
- Settings: `HUGINN_SEARCH_GAP_SECONDS`, `HUGINN_SEARCH_WAIT_SECONDS`, `HUGINN_SEARCH_CACHE_SECONDS`, `HUGINN_SEARCH_BLOCK_PAUSE_SECONDS`.
- The official APIs are told the exact version of Huginn in the `User-Agent` header. `HUGINN_API_CONTACT` adds a contact, and is empty unless you set it.

### Changed
- An engine that answers with a bot check or HTTP 429 is left alone for 5 minutes at once, and twice as long each time it happens again, up to one hour. It was 30 seconds, after two failures.
- An engine is asked once in each turn. A failed page was asked for three times within two seconds before.
- `/v1/research` waits for the same queue before it reads Bing.
- **Brave is asked only by name.** It hides the addresses of its results on purpose, so it never gave one. The answer is now `links_hidden` in place of "no web results", and it does not count against the engine. Huginn does not follow the hidden links.

### Fixed
- **A full browser is no fault of a site or an engine.** When every StarSearch session is taken, a page read or a search waits and tries again within its own time, also with `max_retries: 0`. It pauses no engine, opens no circuit and slows down no site. If the browser stays full the answer is `browser_busy` with `retry_after_seconds`.
- Evidence requests together open no more pages at once than StarSearch has free sessions for. The limit was 4 for each request. When a page got no session in time and none gave evidence, the answer is `browser_busy` and not `no_evidence`.
- **The official sources give pages that fit the question.** "How tall is Mount Everest?" gave Stack Overflow posts before the Wikipedia page. Now the kind of question decides who is asked: Wikipedia for all, Stack Exchange only for programming, PubMed only for medicine and life science. Each source keeps its own order and they take turns. Words that only ask ("on what date did") are not sent, and "sank" and "sinking" count as one word.
- **An official source that fails is named.** Wikipedia answered HTTP 500 and the caller read that the official sources have nothing. Now the error names each failed source with its reason, `warnings` names it when other sources helped, and "have none" is said only when every source answered. A 5xx or 429 is tried once more after the time in `Retry-After`. A host that wants more than 5 seconds is left alone for that long.
- **Search results that fit the question go first.** A page of results passes when 3 in 10 fit, and the other 7 were read as well. Each result now says how it fits in `metadata.fit` (`full`, `partial` or `none`). One that shares no word with the question is listed, and its page is not read. `/v1/evidence` names it in `skipped`.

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
