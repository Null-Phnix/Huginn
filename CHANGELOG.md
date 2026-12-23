# Changelog

## [1.4.1] - 2026-12-22

This version closes ways in which a secret could be stored or shown, and limits the memory of a PDF. Version 1.4.0 can still open the database afterwards.

**What an old job can lose at the update.** The first start of `huginn serve` drops the result and the error of every job that an older version stored. That version took passwords and headers out of the request and left them in the rest, so nobody can say which words there are secret. The job stays, with its type, its dates and its request without secrets. A completed one counts as `failed`, and its `error` says that you have to start it again. So fetch a result that you still need before the update. Without the update a job is deleted one hour after its end too (`server.job_ttl`). A job that was not over ends as interrupted, as at every start, and its webhook is told. In the replay log, the summary of each old entry goes, and a short text stands in place of its error. Its address, status, dates and masked request stay. One rest is possible in the masked request and the address of an old job or entry: when a password or the value of a header also stood in a path, a selector or a prompt, it is still there. Old jobs go an hour after their end and old entries after 7 days. The first start then writes the database file anew, which needs free room of the size of the file. Reports of research that an older version keeps in memory are not changed. If you gave addresses with a secret in `urls`, delete those reports with `DELETE /v1/memory/reports/{id}`.

### Changed
- **What Huginn stores and gives back holds no secret of an address.** An address that you send keeps the names of its query and shows `***` for the values, without a user name or password. This holds for the stored request and result of a crawl, a batch and an extraction, for `/v1/jobs`, `/v1/schedule`, `/v1/watch`, the replay log and the memory of research. In the pages that were read, a value of 8 or more characters whose name says that it is a secret (such as `token`, `api_key`, `sig`, `authorization`, `password` or `session`) is `***` wherever it stands, and so are such a user name and password. A search for words, such as `?q=lamp`, stays in the text.
- **An answer shows only the site of a webhook**, as `https://host/***`. In errors, in logs and in the pages that were read, all that stands behind the site of a webhook is `***` when it has 8 characters or more with its first slash, and so is each part of it with 8 characters or more. In the text of a page a part that looks like a word goes only where it touches a mark of an address, such as `/`, `=` or `&`. It looks like one with fewer than 16 characters, no digit, no `+` or mark of an address, and no capital letter after the first. So a key such as `abcdefgh` can stay in a page as a word of a sentence, but it goes from `/abcdefgh` and `k=abcdefgh`. Names in the path that many webhooks share, such as `/services` and `/webhooks`, stay in a page, unless one is the whole path. The errors in the stream of a crawl or an extraction are masked in the same way. The database keeps the whole address of a webhook until its job is over. A schedule stays whole in the database, because each run needs it. What the webhook of a schedule or a watch hears holds no secret either: values of headers and cookies are `***` there too.
- `request_json` of a schedule names its fields in one way, such as `scrape_options`, also when you sent `scrapeOptions`.
- The routes of a watch take the address that `/v1/watches` shows, and the whole one. When the shown one stands for two watches, the answer is a 409. With `?exact=true` they take only the whole one.
- **A folder that Huginn makes can be opened by its owner only** (`0700`). A data folder that exists is not changed, because it can hold more. When other users can open it, the log says so and gives the command that closes it. The database is closed to other users (`0600`), also when it exists.
- **The database has to be a file of the user that runs Huginn.** When it belongs to another user, is a link or has a second name (a hard link), Huginn does not start, and the error says what to do. On Windows only the links are looked at. Check this before the update when `HUGINN_DB_PATH` is a link, or when you changed the user of the container.
- **A PDF may take 768 MB of memory.** One that needs more is an error that says so. A file of 3 MB could take 6 GB. On macOS and Windows there is only the time limit.
- `url` of `/v1/replay` finds an entry by the whole address and by the one that the log shows. Each `***` in a stored address stands for any text, so entries that differ only there are found together.
- Entries of the replay log are deleted after 7 days. They stayed until someone called `/v1/replay/cleanup`.

### Fixed
- A page that moves to a private address while it is read, and away again, gives no text.
- The job store and the replay log could each wait for the other until both failed with a locked database.

## [1.4.0] - 2026-12-22

### Added
- Browser sessions have the command `press`, with `key` and an optional `selector`. It presses a real key, so Enter sends a form. The keys are `Enter`, `Tab`, `Escape`, `Backspace` and the four arrows such as `ArrowDown`. Any other is a 422. An older StarSearch cannot, and the error `starsearch_press_unsupported` says so.
- **Evidence**: `POST /v1/evidence` searches, reads the best pages, and returns only the passages that fit a question, each with its address. `urls` reads up to 20 given pages instead. It uses no model. When the web search fails or does not fit, it searches Wikipedia, PubMed and Stack Exchange. `searched` says so, and `warnings` says which sources were searched and when web search can be tried again.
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
- A page that timed out is left out of the next answers of `/v1/evidence` for three minutes, so not every caller waits for it. `skipped` says so. A page named in `urls` is always read, and so is one that now gets more time. A page that only waited in Huginn's own line for its site does not count as slow.
- `HUGINN_CONTACT` adds a contact of your own to the `User-Agent` header of direct requests. It is empty unless you set it.
- `DELETE /v1/memory/reports/{id}`, which the README named and which did not exist.
- `GET /v1/schedule` says in `last_error` why the last run of a schedule failed, and in `last_job_id` which job it was. That failed job is kept until the next run.
- `/v1/map` has `warnings`: the sitemaps that could not be read.
- `huginn doctor` also checks the key of the configured model, change tracking, webhook signatures and the server.

### Changed
- The README starts with a request and its real answer. The API is now in `docs/API.md` and the settings are in `docs/SETTINGS.md`.
- The extras `openai`, `anthropic`, `google` and `all` are gone. Nothing used them: extraction calls the model over HTTP. `click` and `rich`, which the command line needs, are named as dependencies.
- The log has one line for each request, such as `POST /v1/scrape 200 in 812 ms`. It names the route and never the query, so the access log of `uvicorn` is off in `huginn serve`. `/v1/metrics` counts by the same route, such as `GET /health`. It said `GET GET /health`.
- `skip_tls_verification` is now `false` unless you ask for it. It was `true`, so a site with a self-signed or expired certificate was read without a word. It now answers `ssl_error`. Send `true` for a site you trust. Playwright and `render_mode: light` can skip the check. StarSearch always checks, also with `true`, and the error says so.
- Huginn calls itself `Huginn/<version>` everywhere. The `User-Agent` named an address that is not a page of this project.
- `/v1/evidence` returns up to 5,000 characters for each page by default, up from 2,500. More answers are in the text, and the whole reply is about twice as long. Send `chars_per_source: 2500` for the old size.
- Without web search, `/v1/evidence` asks the Wikipedia in the language of the question (German, French, Spanish, Italian, Portuguese, Dutch, or else English).
- Without web search, a question about several names, such as "Marie Curie or Albert Einstein", gets a page about each. It could get only one of them.
- Without web search, a Wikipedia page that holds none of the names in the question is refused and stands in `skipped`.
- `skipped` of `/v1/evidence` also lists a page that was read after enough others, and leaves the password out of the address of a repeated page.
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
- **A field Huginn does not know is refused** with HTTP 422, and the error names it. It was ignored without a word, also inside `scrape_options`, `search_options`, `actions` and `location`. That includes fields of a Firecrawl action that Huginn does not have: `milliseconds` of a wait, `fullPage` of a screenshot and `all` of a click.
- The routes that Firecrawl has too, and their native names, take every field in camelCase as well, such as `maxDepth` and `scrapeOptions`. Most of those were ignored. `schema` works beside `schema_`.
- The `jobs` tool of the bundled MCP server needs `job_type` beside `job_id`.
- Huginn needs pydantic 2.7 or newer, and a Python with SQLite 3.35 or newer. `python -c "import sqlite3; print(sqlite3.sqlite_version)"` says which one you have.
- More than 3 extraction examples are refused. The rest used to be ignored.
- `huginn scrape` exits 1 when the page gave nothing of what was asked for, also for an HTTP error such as 404. `huginn screenshot` exits 1 when it fails. Notes such as "Wrote ..." go to standard error, so standard output is JSON alone.
- `requirements.txt` installs the `dev` extra too. `mcp` stays below version 2, which renamed a class the MCP server uses.
- `uv.lock` covers Python 3.11.5 and newer. The package still installs on Python 3.10.
- The Compose file looks for the key files below `$HOME`.
- README, quick start, contributing guide and MCP guide describe Huginn as it is now, and what works without StarSearch.
- **A crawl that read no page is `failed`**, with `success: false` and the reason in `error`. It was `completed` with nothing in it. When only some pages failed it is `completed` with `partial: true`, and `warnings` names each page that was not read. The end of a stream says the same.
- `/v1/flock` refuses `webhook_url`. It never called one, because it answers with the pages. `/v1/batch/scrape` does.
- Cancelling an unknown job is a 404. The answer to a cancel has `id` and `status`.
- A schedule that could never run is refused when it is made: a bad cron expression, an interval of 0, an unknown `job_type`, or a wrong or unknown field in `request`, which is named. Resume refuses such a schedule of an older version with 400 and the reason.
- A crawl with a `limit` below 1 or a `max_depth` below 0 is refused. A `limit` of 0 used to mean 100.
- An engine that answers with a bot check or HTTP 429 is left alone for 5 minutes at once, and twice as long each time it happens again, up to one hour. It was 30 seconds, after two failures.
- When a search, a map or a page fails through a mistake in Huginn's own code, the log holds the traceback. The caller still gets only the kind of error.
- An engine is asked once in each turn. A failed page was asked for three times within two seconds before.
- `/v1/research` waits for the same queue before it reads Bing.
- **Brave is asked only by name.** It hides the addresses of its results on purpose, so it never gave one. The answer is now `links_hidden` in place of "no web results", and it does not count against the engine. Huginn does not follow the hidden links.
- **Extraction fails when it found nothing.** An answer of the model that is no usable JSON, has another shape than the schema, or fills no field of it, is a failed job. It was a success with raw text or empty fields in it. An answer that was cut off fails too. Of several values in one answer, the last one that fits the schema counts, so an example or a citation such as `[1]` is not taken for the data.
- An unknown template, and a `target_length` other than `brief`, `standard` or `comprehensive`, are refused with 422. So is an unknown `type` in a memory search, and `snippet`, because no snippets are kept.
- `merge_strategy` is gone from the templates. It never had an effect.
- Default models: `gpt-6-luna`, `claude-haiku-5-5`, `gemini-3.6-flash`, `grok-4.20-0309-non-reasoning` and `gpt-oss:20b`. Some of the old ones have ended or will soon. `HUGINN_LLM_MODEL` names another.
- Summaries use the configured provider and model too.
- **The commands of `huginn` end with 1 when they fail**, and write only the result to standard output.
- `huginn watch` talks to the running server, where the watches live. `--selector` can be given more than once.
- `huginn screenshot` has no `--full-page` and `--viewport` any more. They never had an effect.
- `huginn_cli.py` prints JSON only, ends with 1 on a failure, and sends only what the API takes. `schedule create` needs a name.
- Removed, because it did nothing or nothing used it: OCR for scanned PDFs read with Playwright (its packages were never installed, and a scan without text is an error that says so), `ResearchAgent` and `ResearchSource` (use `DeepResearcher`), `store_finding`, `store_citation` and `store_snippet` of `ResearchMemory` (use `store_research`), and in `huginn_cli.py` `--start-urls`, the `pdf` format, and `--wait` and `--timeout` of `chart` and `flock`.
- `/v1/research` with `urls` reads those pages and searches nothing. `warnings` says how many were not read because of `max_sources`.
- Ollama's cloud is not asked for JSON mode, which it does not support. A local Ollama is.
- The cache holds at most 100 MB and 10,000 pages. The oldest leave first, and an expired page leaves without anybody asking for it.
- **Bing gets the words that carry the question.** It could answer a whole question with pages about one word of it: "How many bones does an adult human have?" gave dictionary pages for "many". Names, numbers, quoted words and operators stay as they are. A short query, one that would lose most of its words ("What is it like to be a bat?"), and one that is not clearly English, goes unchanged.
- **One rule for the forms of a word.** Passages now know "depth", "deepest" and "sank" as search already did. The answer is found on more of the saved pages, and on a few short answers (2,500 characters) it is not found any more.

### Fixed
- One failure costs less: a page of a batch that fails early, a page of a research that the model fails on, and a step of a stop that fails no longer take the rest with them. Schedules fire even when old jobs cannot be deleted.
- A crawl reads a page once when several links redirect to it.
- A PDF follows `skip_tls_verification` too, and one that Playwright opens is fetched with the cookies and headers of the request. Cookies and headers do not follow a redirect to another site.
- A proxy address without a scheme, such as `proxy.example:8080`, is an HTTP proxy, and one without a host is refused. Such a proxy could lead to the machine that Huginn runs on.
- A new installation gets a `tokenizers` below 1.0. The database behind the research memory does not work with 1.0, so nothing was kept.
- **A second server on the same data folder does not start.** It ended every running job of the first one, even when it could not start itself because the port was taken. It now ends with code 3 and says why. This also holds between a container and the host, and for `uvicorn --workers`, which never worked with Huginn. Commands such as `huginn jobs` still work beside a server.
- **A stop of `huginn serve` no longer waits for an open stream.** A crawl that streamed held it up until its last page, so Docker killed the server and the jobs were not told. Open requests now have 5 seconds, and a whole stop takes at most about 35. With `uvicorn huginn.api:app`, give `--timeout-graceful-shutdown 5`.
- When `huginn serve` cannot start it says why in one line and ends with code 3. It stayed up without answering, so Docker did not start it again.
- `benchmarks/bench.py` saves its result. It crashed just before that. The README has new measured numbers: the old ones said less memory than the program printed.
- Two requests at the same time could swap their `skip_tls_verification`, and one page could get the status of another. Each now keeps its own.
- A failed `click`, `type`, `scroll`, `evaluate`, `go_back` or `go_forward` in a browser session is no longer marked `retryable`, because it may have been done. A text that was typed only in part has the code `type_incomplete` and says how much was typed.
- **Schedules fire.** None ever did, and `GET /v1/schedule` failed as soon as one existed. A schedule made with `enabled: false` is stored, `sweep` works as a `job_type`, and a long job no longer holds up the other schedules. Pause and resume a schedule from an older version once, to give it a next run. Resume answers 400 when the schedule can never run.
- **Webhooks arrive** when a crawl, an extraction or a batch job ends. The first two never sent one, and a batch with one ended as `failed`. They also arrive for a job that did not end by itself. A stop of the service waits up to 5 seconds for them, and one that its receiver does not take in that time is not sent again. For a job that a crash cut off they are sent at the next start, when the job is less than 24 hours old.
- **A crawl keeps to its `limit`.** It could read twice as many pages. `max_depth: 0` reads only the start page.
- A cancelled crawl, and a stream whose client left, stop reading at once.
- `/v1/extract` and `/v1/distill` with `stream: true` read each page once. They read it twice. `urls_scraped` counts only pages that gave text.
- A crawl goes on when its start address redirects, for example to `www`. It stopped after one page.
- A linked page that redirects off the site or into an excluded path is left out of a crawl, and `warnings` names it with the address it led to. `robots.txt` counts for that address as well.
- A host with and without a leading `www.` is one site for a crawl. Each still has its own `robots.txt`.
- `robots.txt` rules count when several agents share them, and when they hold `*`, `$` or a comment.
- Cancelling a job that is over no longer hides its result. A job that a stop or a restart cut off is `failed`, and no longer runs for ever.
- Finished jobs are deleted one hour after they end, as was always meant. Older ones go at the first start of this version.
- Ctrl-C works again after crawls that overlapped.
- A bad address in `/v1/flock` is the error `invalid_url`.
- **Python SDK**: most options never reached the server, such as `max_depth`, `include_tags`, `scrape_options`, `search_options`, `render_mode` and the schema of `distill`. They do now. `search_options` and `scrape_options` can be a dict, as the guide shows.
- Python SDK: `HuginnSync.sweep_stream` works, and `HuginnSync.flock` no longer uses `ignore_invalid_urls` as `only_main_content`. `distill` with a Pydantic model gives that model back. A refused stream raises `HuginnError` with the reason.
- **Bundled MCP server**: `sweep` and `distill` failed as soon as they looked at their job. `jobs` can read one job. The installed `huginn-mcp` command starts.
- The OpenAPI files describe the answer of every route.
- A very long introduction without a full stop no longer runs into the info table below it, and Chinese and Japanese sentences count as sentences when a text is cut.
- **One slow page held up an answer**: `/v1/evidence` read its pages in groups, so a page that failed was replaced only when the whole group was done. It is now replaced at once. When a page has not loaded after 8 seconds, one more is opened beside it, and the first to give evidence are taken. A page that was left is named in `skipped`, and loads on into the cache until its own `timeout_per_page` is over.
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
- **A watch reported a bot check as a change of the page.** A page that cannot be read is now an error, and the last good version stays. `selectors` had no effect and now limit the watch. A second `POST /v1/watch` for a page that changed reports the change. No request waits for the webhook, and a webhook on its way still arrives when the page is watched again or the service stops.
- **Map gave sitemap files as pages.** It now follows sitemap indexes, keeps to the site by its host name, and gives an error when it could read nothing, also with `sitemap: "only"`. Only a site without a sitemap gives an empty list.
- **Research works.** It searches, reads the pages, checks each quote on its page, asks follow-up questions in each round, and says so when there was no page or no usable answer of the model. Without a key it stops before it reads anything. It was a success with an empty report, and a bot check could be one of its sources.
- **The research memory works.** Listing reports always failed, and two first uses at the same time broke it.
- `huginn extract`, `crawl`, `search`, `map`, `watch`, `memory` and `completion` failed whatever was asked. They work now, with the configured model and browser.
- `huginn batch --concurrency` reads that many URLs at the same time. It had no effect.
- `huginn jobs` gives an error and ends with 1 when it cannot read the jobs. The menu of `huginn` shows all its keys, reaches memory, watch and graph, and comes back after `templates` and `config`.
- The demo page sends what the API takes and reads its schedule list.
- A PDF that the browser was sent to is read like every other PDF. For a scan, the words "no extractable text" are no longer given as its text.
- **Questions in Chinese, Japanese and Thai find their passages.** A sentence without spaces counted as one word, so `/v1/evidence` and `query` found nothing on such pages.
- **Warnings, titles and author lines inside the text stay.** Every `<aside>` and `<header>` was removed. In the main part of a page only menus go now, and boxes with a form or a button and no paragraph, such as a cart. With `only_main_content: false` or `include_tags` none is removed.
- **`render_mode: light` does what it is asked.** It goes through the proxy that is set, keeps to `include_tags` and `exclude_tags`, gives full addresses, and reads short pages. It never opens a browser: a page with no text is `empty_content`, an HTTP error keeps its status, and actions, cookies, `wait_for`, `scroll`, `mobile`, `block_ads` and screenshots are refused with `unsupported_option`.
- **A search without results pauses no engine.** Two such searches by anyone paused both engines for 30 seconds. Now only an engine that refuses, fails or shows a page that cannot be read is paused. When one engine has nothing, or nothing that fits, and another then finds results that fit, that counts once against the first one, however many callers shared its answer.
- **A search result says why its page is missing.** The item of a page that was blocked or could not be read looked like one that nobody had tried. Its `metadata` now has `error` and `error_code`, and `status_code` and `blocked_by` when they are known.
- **The row with the year of your question comes back whole.** With `query` and in `/v1/evidence`, a table row or list item that begins with a number of the question, such as `2026` in a list of winners, was often pushed out by text that repeats the other words. "Score" now finds "scored" too.
- **The `press` action sends a form with Enter.** It reported success and nothing happened. Enter in a field now sends its form as a browser does, and the answer holds the page that follows, also when a script on the page sends the form or opens the next page. With a StarSearch that can press real keys, Tab, Escape, Backspace and the arrows work too. A key that did nothing, and a form that could not be sent, is named in `warnings`.
- **A CSS selector that is not valid is refused as `bad_request`.** It visited the site three times and could make Huginn leave the whole host alone. Now `include_tags` and `exclude_tags` are checked before the visit, and `wait_for` and actions cost one visit. An element that does not appear no longer counts against the host either.
- **A timeout of the browser is a `timeout`.** It was reported as `navigation_failed`.
- **`wait_for: "load"` works.** It waited for an element with the name `load` and failed.
- **A command comes with the text that introduces it.** With `query` and in `/v1/evidence`, a code block right after a chosen passage was often left out, because it holds hardly a word of the question.
- `timeout` is for the whole scrape: every try, the waits between them and the wait for a free browser. It counted for each try, so 4 seconds could become 13. `/v1/scrape` and `/v1/evidence` also count the polite wait for the site, and stop when the caller hangs up.
- A Huginn that stops in the middle of a page no longer holds a browser session for an hour. While every session is taken, a scrape or a search now waits in StarSearch's own line.
- `wait_for: "load"` waits for the page to load in the Playwright browser. It was taken for a CSS selector there.
- A search or a research run stops when its caller hangs up. It used to go on and visit pages for nobody. Callers that share the same search still get their answer.
- **A scrape clicks, types, presses and selects at most once.** When something failed after such an action, the page was opened again, or in a second browser, and the action was repeated. One request could order three times. Now there is no other try from then on. The error says that the actions may have been done, and `retryable` is `false`, in `/v1/scrape` and in the `metadata` of a search result. A failure before the first such action is tried again as before.
- A page that the Playwright browser lost while reading is an error. It was a success with no text when the site had answered 200.
- An address that cannot be read costs only itself. One broken link on a page (such as `http://[x`) ended a whole crawl, map or graph, one such `Sitemap:` line or sitemap entry ended a map, one such search result lost the others, and one old entry of the replay log or one stored job with a broken request kept the server from starting. A file that redirects to such an address now says so. A stored schedule whose request cannot be read no longer stops the list and the other schedules: it is left out, the log names it once, and it can be deleted.

### Removed
- **`failure_rate_5m` in the circuit breaker's numbers.** It was always 0, because nothing was ever counted for it.

### Security
- The container of `docker-compose.yml` has a read-only file system, no new privileges, and one capability in place of the default set. It can run as a normal user: set `HUGINN_CONTAINER_USER`. An existing volume needs one command first, see `docs/DOCKER.md`. Without the setting it runs as root, as before.
- A page that StarSearch refuses because the site's certificate is not valid is the error `ssl_error`. It is asked for once, and Playwright does not step in.
- **A server without a key serves only this machine.** It refuses requests that call it by any name but `localhost` or a loopback address (421), and pages of other sites (403). A web page could reach it through a name that points at 127.0.0.1. `huginn serve` no longer starts on another address without a key. This holds for `/health` and `/health/ready` too. Only `/health/live` and the API pages `/docs`, `/redoc` and `/openapi.json` answer to every name: they say nothing about what the server does. Nothing changes for a server with a key.
- **Secrets are no longer stored with the log of past scrapes and with the jobs.** `/v1/replay` and `/v1/jobs` gave back the values of `headers` and `cookies`, and text that an action typed, as they were sent. They now hold `***` in their place, and addresses have no user name and password. At its start Huginn does the same to the old entries of the log. A schedule still holds its whole request, because it needs it for each run. A query in an address is kept too, because it says which page it was.
- `robots.txt` is fetched only from public addresses, checked again at each redirect, like a page.
- Pages stand between markers with a random code in what a model is asked, so that a page cannot pass for the question or for another page.
- `/v1/map` checks each address on the way to a sitemap: `robots.txt`, the index, the sitemap and where they lead. A private one is refused. It asked them without a check.
- Raised the locked packages with known vulnerabilities: aiohttp, black, certifi, filelock, mcp, multidict, oauthlib, opentelemetry-api, pyasn1, PyJWT, soupsieve and urllib3.
- `orjson` has three open advisories and no fixed version. It comes with ChromaDB, and the way Huginn uses ChromaDB does not call it.
- Queries, fragments, user names and passwords in addresses are kept out of logs and errors. Failed jobs no longer repeat a library's error text.
  This now also holds for streams, schedules, Playwright and its actions. A failed job is logged with the lines of code it passed through, and without the text of the error.
- A PDF is fetched only from public addresses, checked again at each redirect, and read in a separate process with a time limit.
- On Python older than 3.11.5, pip installs a `soupsieve` with known faults, because no fixed version runs there.
- A public page can no longer lead Huginn to a private address. Each redirect is checked in light mode and for a PDF. Without StarSearch, every connection of the browser is checked too: redirects, frames, scripts, workers, WebSockets and WebRTC. A site with one dead address still opens at once through the next one. `browser.allow_private_network` still turns this off.
- In light mode, the headers of a request go only to the site it names. A redirect to another site no longer gets them, whatever they are called.
- In the Playwright browser too, the headers of a request go only to the site it names. Pictures, scripts and frames of other sites, and a redirect to one, used to get them.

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
