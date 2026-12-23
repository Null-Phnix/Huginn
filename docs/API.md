# The HTTP API

The full schema with every field is in [openapi.yaml](openapi.yaml), and at
`/docs` on a running server. Send the key as `Authorization: Bearer <key>` when
the server has one. The settings are in [SETTINGS.md](SETTINGS.md).

Fields are written in snake_case. A field Huginn does not know is refused with
HTTP 422, and the error names it. `/v1/scrape`, `/v1/crawl`, `/v1/map`,
`/v1/extract`, `/v1/search`, `/v1/batch/scrape` and their native routes also take
camelCase names, as clients made for Firecrawl write them, and the `origin` field
those clients add. A Firecrawl option that Huginn does not have is refused too.

## Main endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health`, `/health/ready`, `/health/live` | GET | Health, readiness (503 when not ready) and liveness. They need no key. On a server without one, only `/health/live` answers to a name other than `localhost` |
| `/health/detailed`, `/v1/metrics` | GET | Authenticated egress, pool, and operation detail |
| `/v1/search` | POST | Browser-rendered keyless search. `search_options` takes `country`, `language` and `tbs` (a time range). An engine that can keep to them goes first, and `metadata.ignored_filters` names each one the results do not keep to. When an automatic search finds nothing, look in `metadata.attempts` instead. All callers share one queue: an engine gets one search at a time, with a pause after each. The same search within some minutes is answered from memory (`metadata.cached`). When no engine has a turn in time the answer is `search_busy` with `retry_after_seconds`, never an empty list. `metadata.fit` of a result says whether it fits the question (`full`, `partial` or `none`), and the page of a result with `none` is not read. `browser_busy` means that every session of the local browser stayed taken |
| `/v1/search/engines` | GET | Live health scores and circuit state of each search engine |
| `/v1/scrape` | POST | Scrape one URL with formats/actions/screenshot. A click, typing, a key press or a choice in a list is done at most once: when the request fails after it, nothing is tried again, the error says so and `retryable` is false. `max_chars` and `start_char` read a long page in parts, and `page_version` from the last part makes sure the page is still the same. `query` returns the introduction, the info table and the passages that fit a question, and leaves lists of sources and menus out unless the question asks for sources or nothing else fits. `link_text_only` leaves the addresses and titles of links and images out. PDFs are read as text. When Stack Exchange, PubMed or PMC refuses the browser, markdown comes from the site's own free API and `metadata.official_source` names it. A request with a proxy, cookies, headers, actions, element selectors or change tracking gets the refusal |
| `/v1/crawl` | POST | Start a crawl job. It returns at most `limit` pages of the site the start page led to. A host with and without a leading `www.` counts as one site, and each has its own `robots.txt`. A linked page that redirects out of the site, or to a path that `robots.txt` or the request does not allow, is left out, and `warnings` names it. `webhook_url` gets a POST when the job ends, also when a stop of the service cut it off. Webhooks go only to public addresses |
| `/v1/crawl/{id}` | GET | Poll a crawl job. A crawl that read no page is `failed` with `error`. When some pages failed it is `completed` with `partial: true`, and `warnings` names each page that was not read |
| `/v1/crawl/{id}`, `/v1/crawl/{id}/cancel` | DELETE, POST | Cancel a crawl job. One that is over keeps its result, and `status` says how it ended |
| `/v1/map` | POST | List the pages of a site. `warnings` names sitemaps that could not be read. A site that cannot be read at all is an error |
| `/v1/extract` | POST | Start structured extraction |
| `/v1/extract/{id}` | GET | Poll an extraction job |
| `/v1/evidence` | POST | Search, read the best pages, and return from each its introduction, its info table and the passages that fit a question, with its address. `chars_per_source` (500 to 20,000, default 5,000) is the size for one page. The introduction gets at most 40% of it. Links are given as their text, without addresses. To read on from a passage, send its `start_char` and the `page_version` to `/v1/scrape` with `link_text_only: true`. `urls` reads given pages instead of searching. A page that a search found and that just timed out is left out for three minutes, unless a request gives it more time. `skipped` names every page that was left out, with the reason. When the engines fail or their results do not fit, Wikipedia, PubMed and Stack Exchange are searched instead. `searched` says so, `warnings` names them, and `retry_after_seconds` says when web search is back if that is known. Wikipedia is asked in the language of the question for German, French, Spanish, Italian, Portuguese and Dutch, and in English for all others. A question about several names gets a page for each. No model |
| `/v1/batch/scrape` | POST | Start a durable batch scrape |
| `/v1/batch/scrape/{id}` | GET/DELETE | Poll or cancel a batch job. One that is over keeps its result |
| `/v1/browser/sessions` | POST/GET | Create or list authenticated browser sessions |
| `/v1/browser/sessions/{id}` | GET/DELETE | Read or close one browser session |
| `/v1/browser/sessions/{id}/commands` | POST | Execute a typed StarSearch command. `press` presses a real key, so Enter sends a form (see below). A `navigate` that turns into a file download returns `result.download.began`: the downloads that began in the tab right after the visit, each with `id` and `suggested_filename`. It shows what began, not which download the visit started: a script on the page can add to it. `suggested_filename` is text from a page. In a session with downloads off it is a 403 `downloads_disabled`. When StarSearch could not read what began it is a 409 `ambiguous_download` |
| `/v1/browser/sessions/{id}/downloads` | GET | The session's downloads: `id`, `size` and `complete`. No file names: a name comes only with `began`. Needs a session opened with `allow_downloads: true` |
| `/v1/browser/sessions/{id}/downloads/file?download_id=` | GET | One complete download as `application/octet-stream`, streamed from StarSearch in checked 8 MB pieces. The header names the file by its id. A download that is not complete yet is a 409 `download_incomplete` |
| `/v1/browser/contexts` | GET | List authenticated host-local persistent contexts |
| `/v1/browser/contexts/prune` | POST | Preview or explicitly apply inactive retention/quota pruning |
| `/v1/browser/contexts/{context_id}/recover` | POST | Confirmed fail-closed quarantine recovery |
| `/v1/browser/contexts/{context_id}` | DELETE | Delete an inactive persistent context and profile |

## Native routes

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/probe` | POST | Native scrape route behind `/v1/scrape` |
| `/v1/sweep` | POST | Native crawl route with SSE/NDJSON support |
| `/v1/flock` | POST | Native batch operation |
| `/v1/distill` | POST | Structured LLM extraction with a `schema`, a `template` or a `prompt`. An answer of the model that cannot be used is a failed job |
| `/v1/seek` | POST | Health-selected Bing or DuckDuckGo search through StarSearch |
| `/v1/chart`, `/v1/graph` | POST | Site map and BFS graph |
| `/v1/research` | POST | Research in several rounds, kept in memory. With `urls` it reads those pages and searches nothing. Without a key for the model it refuses at once. `verified` says whether a quote stands on its page |

## Templates and memory

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/templates` | GET | List all extraction templates |
| `/v1/templates/{name}` | GET | Single template schema + field guides |
| `/v1/memory/query` | GET | Search the research memory by meaning. `type` is `finding`, `citation` or `report_summary` |
| `/v1/memory/reports` | GET | List all research reports |
| `/v1/memory/reports/{id}` | DELETE | Delete a report and its findings. 404 for an unknown one |
| `/v1/memory/related` | GET | Find related topics |

## Watch and schedule

Schedules are stored with the whole request, because each run needs it: the
values in its addresses, its cookies, its headers and its webhook. The database
is the only place that keeps them, and only its owner can read it. On a drive
without permissions the log says `Other users of this machine may read <path>`.
On Windows, Huginn checks no owner and no permissions, and the log says nothing
about it: there you have to close the data folder yourself.
An answer shows `***` for the secrets.

Watches are not stored: after a restart of the server they are gone,
and you have to start them again.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/watch` | POST | Start page change detection. `selectors` limits it to parts of the page |
| `/v1/watch/{url}` | GET | Watch status. Each route of a watch takes its whole address, or the one that `/v1/watches` shows, with `***` for the values. 409 when that one stands for more than one watch: give the whole address of one, with `?exact=true` |
| `/v1/watch/{url}/check` | POST | Manual check |
| `/v1/watch/{url}` | DELETE | Stop watching |
| `/v1/watches` | GET | List all watches. The values in an address are `***`, and a webhook is shown as `https://host/***` |
| `/v1/schedule` | POST/GET | Create or list cron and interval schedules. `job_type` is `sweep`, `distill` or `flock`, and `request` is the body of that job. Times are UTC. A schedule skips a turn while its last job still runs. After the last turn of a cron with a year, `next_run` is empty. `webhook_url` hears of each start, with the `job_id`. `last_job_id` is the job of the last run, and `last_error` says why that run failed |
| `/v1/schedule/{id}` | GET/DELETE | Read or delete a schedule. An answer shows the secrets of a schedule as `***`, as `/v1/jobs` does, and so does what its webhook hears. Each run still uses them |
| `/v1/schedule/{id}/pause`, `/v1/schedule/{id}/resume` | POST | Pause or resume a schedule. Resume answers 400 with the reason when it can never run again |

## Jobs, replay and circuit breakers

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/jobs` | GET | List jobs. `request_json` shows the query of an address as names with `***` for the values, no user name or password, and of a webhook only its site, as `https://host/***`. In a result, a secret of the addresses that were sent is `***` wherever a page has it: a value of 8 or more characters whose name says that it is a secret, such as `token`, `key`, `sig`, `authorization` or `session`. Other values, such as the words of a search, stay in the text. What stands behind the site of a webhook is `***` too when it has 8 characters or more with its first slash, and so is each part of its path with 8 characters or more. In the text of a page a part that looks like a word, such as `completed`, goes only where it touches a mark of an address, such as `/`, `=` or `&`. It looks like one with fewer than 16 characters, no digit, no `+` or mark of an address, and no capital letter after the first. `/services`, `/webhooks` and a few more such names in the path stay in a page too, unless one is the whole path |
| `/v1/jobs/{id}` | DELETE | Delete a job and its result, and stop it when it still runs. Without this, a job is deleted one hour after it ended |
| `/v1/replay`, `/v1/replay/{id}`, `/v1/replay/stats` | GET | The log of past scrapes. The values of headers, cookies and the query of an address, and typed text, are stored as `***`. `url` takes the whole address or the one that the log shows. Each `***` in a stored address stands for any text, so entries that differ only there are found together. Entries are deleted after 7 days |
| `/v1/replay/cleanup` | DELETE | Delete old entries of that log |
| `/v1/circuit-breakers` | GET | Hosts Huginn has stopped asking for a while, and when it tries again |
| `/v1/circuit-breakers/reset` | POST | Reset one host with `{"domain": "..."}`, or all with `{}` |

## Render modes

`render_mode` of a scrape is one of these:

| Mode | What reads the page |
|---|---|
| `auto` (default), `full` | StarSearch when it is set up, otherwise Playwright |
| `starsearch` | StarSearch only. The page fails when it cannot |
| `light` | One plain HTTP request and no browser. It goes through a proxy that is set. Actions, cookies, `wait_for`, `scroll`, `mobile`, `block_ads` and screenshots are refused, because they need a browser |

A site whose certificate is not valid answers `ssl_error`. With
`skip_tls_verification: true` Playwright and `light` read it all the same.
StarSearch always checks, so on a server with StarSearch only `light` can skip it.

With `HUGINN_BROWSER_BACKEND=starsearch` Playwright does not step in, unless
`HUGINN_ALLOW_PLAYWRIGHT_FALLBACK=true`.

## Extraction templates

There are ten extraction schemas. Each has notes for the model on where to look.

| Template | Use case |
|----------|----------|
| `product` | E-commerce listings: price, availability, specs |
| `article` | News/blog posts: title, author, publish date, summary |
| `job_posting` | Careers pages: role, company, salary, requirements |
| `real_estate` | Property listings: price, beds, baths, location |
| `person` | Profiles: name, title, company, links |
| `event` | Event pages: date, venue, tickets, lineup |
| `review` | Review aggregators: rating, text, reviewer, date |
| `faq` | FAQ pages: question, answer, category |
| `recipe` | Food sites: ingredients, steps, time, nutrition |
| `research_paper` | Academic PDFs: title, authors, abstract, citations |

## Browser sessions

These routes need StarSearch, and the examples need a key.

```bash
KEY="$(cat ~/.config/huginn/api-key)"

# Open or create a host-local persistent browser context. The API key must be
# configured. Named contexts never accept raw per-request proxy credentials.
curl -X POST http://127.0.0.1:7432/v1/browser/sessions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"context_id":"my-research","context_mode":"open_or_create","allowed_domains":["example.com"],"allow_evaluate":false,"allow_cookie_access":false}'

# Keep the files a page downloads. Downloads are off unless a session asks, and
# need the API key: a session's files go back only to the key that opened it.
curl -X POST http://127.0.0.1:7432/v1/browser/sessions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"allow_downloads":true}'
# A navigate to a file answers with result.download.began: the downloads that
# began in the tab right after the visit, each with "id" and "suggested_filename".
# The list shows what began, not which one the visit started: a script on the
# page can add to it. Fetch a file by its id once the list shows it complete.
curl "http://127.0.0.1:7432/v1/browser/sessions/$SID/downloads" \
  -H "Authorization: Bearer $KEY"
curl -o report.pdf "http://127.0.0.1:7432/v1/browser/sessions/$SID/downloads/file?download_id=$DOWNLOAD_ID" \
  -H "Authorization: Bearer $KEY"

# Press a key in a field. "key" is Enter, Tab, Escape, Backspace, ArrowUp,
# ArrowDown, ArrowLeft or ArrowRight. Without "selector" the key goes to the
# element that has the focus. The answer does not wait for a page that follows.
# An older StarSearch gives a 502 with the code starsearch_press_unsupported.
curl -X POST "http://127.0.0.1:7432/v1/browser/sessions/$SID/commands" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"command":"press","key":"Enter","selector":"#q"}'

# Preview retention/quota cleanup. Applying requires an explicit dry_run=false.
curl -X POST http://127.0.0.1:7432/v1/browser/contexts/prune \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"dry_run":true}'

# Recover a quarantined profile only after StarSearch proves no process owns it.
curl -X POST http://127.0.0.1:7432/v1/browser/contexts/my-research/recover \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"confirm":true}'
```

The language, the proxy, the rules for domains and the internal network, and the
rights to run scripts and read cookies are fixed when a context is first made.
Opening it again with other rules fails with `context_config_mismatch`. After a
restart of StarSearch the sessions are `interrupted`. After a crash of Huginn, list
the contexts and close the `active_session_id` that StarSearch still names. Answers
use `context_id`. The older names `id` and `name` are still in them for now.

Each session and each scrape says in `egress` how the browser reached the internet.
Huginn refuses a browser that does not say that its gateway checks every address
(`gateway_enforced: true` and `resolution: local_frozen`). What the proxy provider
chose stands apart from that, in `egress.provider`.

A session belongs to this machine and ends with a restart of StarSearch. A named
context keeps its Chromium profile. There is no public live view and no remote
debugging port.

StarSearch keeps downloads in a folder of the session and removes them when the
session closes. Huginn streams a file in pieces of 8 MB and checks the id, the
offset and the size of each, so it never holds a whole file. The file name that a
page suggested is text from a page. Huginn passes it on as JSON, and never uses it
as a path or in a header. An older StarSearch has no download commands. Then a
session that asks for downloads is closed at once with
`starsearch_downloads_unsupported`.

A failed command says in `retryable` whether you can send it again. A `click` or
another command that acts on the page is not retryable when it may have been done
all the same.

## Search

Search opens Bing and DuckDuckGo in StarSearch. Huginn picks the engine that has
worked best lately and leaves one alone for a while after a bot check. Both use
the same connection to the internet, so a block of your address hits both. Brave
is asked only by name (`engine: "brave"`). It hides the addresses of its results,
Huginn does not follow the hidden links, and the answer is `links_hidden`.

## Network

- StarSearch changes how the browser looks to a site. It does not give you another
  address or place.
- Huginn connects directly unless you configure proxies. A proxy that fails rests
  for a while. When none is left the request fails. It never goes out directly
  instead.
- StarSearch sends each session through a gateway of its own on this machine. The
  gateway checks every address before it connects, also after a redirect. This is a
  check in the program, not an isolation by the operating system. Playwright goes
  through a small gateway of the same kind inside Huginn. With a proxy of your own,
  Huginn checks the address, but the proxy looks the name up again by itself.
- Web pages cannot call the API unless you name their origin in
  `HUGINN_CORS_ORIGINS`. `*` needs a key.
