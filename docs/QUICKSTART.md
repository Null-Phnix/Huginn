# Quick start

This runs Huginn on one machine with Playwright. It needs no StarSearch, no
Docker and no model key.

## 1. Install

You need Python 3.11.5 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Null-Phnix/Huginn.git
cd Huginn
uv sync --locked
uv run playwright install chromium
```

On a bare Linux machine Chromium can miss system libraries. Then run
`uv run playwright install --with-deps chromium`, which asks for root.

## 2. Make a key

Without a key every program on this machine is let in, and downloads from browser
sessions stay off. Such a server listens only on this machine. It refuses pages
of other sites, and requests that call it by any name but `localhost` or a
loopback address such as `127.0.0.1`.

```bash
mkdir -p ~/.config/huginn
(umask 077; openssl rand -hex 32 > ~/.config/huginn/api-key)
export HUGINN_API_KEY_FILE="$HOME/.config/huginn/api-key"
```

Huginn refuses a key file that is a link, belongs to someone else, or can be read
by others.

## 3. Start it

```bash
uv run huginn serve
```

It listens on `127.0.0.1:7432`. Use `--port` for another port. Data goes to
`~/.huginn`, or to `HUGINN_DATA_DIR`.

To reach it from other machines or through a reverse proxy, set a key and then
choose the address with `--host`. With a key any host name works. Without one,
`huginn serve` does not start on such an address. If you start the app with
`uvicorn huginn.api:app` instead, that check of the address does not run, so set
a key there too. Set one as well when a proxy on this machine changes the `Host`
header to `127.0.0.1`: Huginn then takes every visitor of the proxy for a local
program. Give `uvicorn` also `--timeout-graceful-shutdown 5`, or an open stream
holds up a stop.

## 4. Try it

```bash
KEY="$(cat ~/.config/huginn/api-key)"
curl http://127.0.0.1:7432/health/ready

# One page as Markdown
curl -X POST http://127.0.0.1:7432/v1/scrape \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'

# Only the passages of a page that fit a question
curl -X POST http://127.0.0.1:7432/v1/evidence \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"query": "What does asyncio.gather return?", "urls": ["https://docs.python.org/3/library/asyncio-task.html"]}'
```

The command line works without a server:

```bash
uv run huginn scrape https://example.com
uv run huginn doctor
```

## 5. Extraction needs a model

```bash
export HUGINN_LLM_PROVIDER=openai   # or anthropic, google, xai, ollama
export OPENAI_API_KEY=...
```

Set these before you start the server.

## When something fails

| You see | It means |
|---|---|
| `search_engines_unavailable` | Web search needs StarSearch, which is not public yet |
| 503 from `/v1/browser/sessions` | Browser sessions need StarSearch too |
| 401 | The `Authorization: Bearer` header is missing or wrong |
| 421 | The server has no key, and the request used another name than `localhost` or `127.0.0.1`. Set a key |
| 403 `refuses pages of other sites` | The server has no key, and a web page sent the request. Set a key, or name the page's origin in `HUGINN_CORS_ORIGINS` |
| `huginn doctor` says Chromium FAIL | Run `uv run playwright install chromium` |
| `captcha_detected` | The site showed a bot check. Huginn does not try to pass it |
| `ssl_error` | The site's certificate is not valid, so the page was not loaded. If you trust the site, such as one of your own, send `skip_tls_verification: true`. Only Playwright can skip the check, and the error says when it cannot |
| `type_incomplete` | A browser session typed only a part of a text. Read or clear the field before you type again |
