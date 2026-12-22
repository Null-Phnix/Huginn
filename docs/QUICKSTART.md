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

Without a key every caller on this machine is let in, and downloads from browser
sessions stay off.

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
| `huginn doctor` says Chromium FAIL | Run `uv run playwright install chromium` |
| `captcha_detected` | The site showed a bot check. Huginn does not try to pass it |
