# Settings

Huginn reads these from the environment. `huginn serve` also reads a `.env` file.
[`.env.example`](../.env.example) lists more of them.

| Variable | Purpose |
|---|---|
| `HUGINN_HOST` | `127.0.0.1`. Another address needs a key |
| `HUGINN_PORT` | `7432` |
| `HUGINN_API_KEY` | Bearer key callers have to send. Without one Huginn serves only this machine, and no pages of other sites |
| `HUGINN_API_KEY_FILE` | The same key from a file, and it wins over `HUGINN_API_KEY`. The file must be a regular file and not a link, and only its owner may read it (`0600`) |
| `HUGINN_SECRET_OWNER_UID` | The user id that owns the key files, for the container. Leave it out for a direct install |
| `HUGINN_CONTAINER_USER` | `0:0`, which is root. The user and group the container runs as, see [DOCKER.md](DOCKER.md) |
| `HUGINN_DATA_DIR` | Where the data is kept. `~/.huginn` by default, `/data` in the container. Each server needs its own: a second one on the same database does not start. A folder that Huginn makes is closed to other users (`0700`). One that exists stays as it is: when others can open it, the log says so and names the command that closes it. For a folder of the system, of another user or for all users, such as `/tmp`, it names no command: give Huginn a folder of its own. The database is closed to others (`0600`), also when it exists. It has to be a regular file of the user that runs Huginn, with one name: with a link, a second hard link or a file of another user the server does not start, and the error says why. On Windows, Huginn checks no owner and no permissions of the folder and the file, and the log says nothing about it |
| `HUGINN_BROWSER_BACKEND` | `playwright` by default, `starsearch` in the container |
| `HUGINN_STARSEARCH_TCP` | The address of StarSearch, normally `127.0.0.1:7676` |
| `HUGINN_STARSEARCH_TOKEN_FILE` | The file with the token of StarSearch. The rules for the key file apply |
| `HUGINN_ALLOW_PLAYWRIGHT_FALLBACK` | `false` by default. With the StarSearch backend, `true` lets Playwright step in |
| `HUGINN_LLM_PROVIDER`, `HUGINN_LLM_MODEL` | `openai` (default), `anthropic`, `google`, `xai` or `ollama`, and the model. Used by extraction, research and summaries |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `XAI_API_KEY`, `OLLAMA_API_KEY` | The key of that provider |
| `OLLAMA_BASE_URL` | `https://ollama.com/v1` by default. Set it to `http://127.0.0.1:11434` for a local Ollama, which needs no key |
| `HUGINN_RATE_LIMIT`, `HUGINN_LOG_LEVEL` | `100/minute` and `INFO` |
| `HUGINN_CORS_ORIGINS` | Empty. The web pages that may call the API, as origins with commas between them |
| `HUGINN_PROXY_PROVIDER` | `direct` or `static`. `static` uses the proxies of the file below |
| `HUGINN_PROXY_URLS_FILE` | The file with the proxies. The rules for the key file apply |
| `HUGINN_PROXY_ROTATION` | `round_robin` or `sticky` |
| `HUGINN_SEARCH_GAP_SECONDS` | `6`. How long a search engine rests after each search. Up to half longer by chance |
| `HUGINN_SEARCH_WAIT_SECONDS` | `30`. How long a caller waits for a turn before it gets `search_busy` |
| `HUGINN_SEARCH_CACHE_SECONDS` | `300`. How long the same search is answered from memory. `0` turns that off |
| `HUGINN_SEARCH_BLOCK_PAUSE_SECONDS` | `300`. How long an engine is left alone after a bot check or HTTP 429. Doubles each time until a search works, up to one hour |
| `HUGINN_CONTACT` | Empty. A page or a mail address that says who runs this Huginn. When set, it stands in the `User-Agent` header, so every site that Huginn asks under its own name gets to see it |
| `HUGINN_API_CONTACT` | The same for Wikipedia, PubMed, PMC and Stack Exchange only. Without it they get `HUGINN_CONTACT` |
| `HUGINN_DB_PATH` | The path of the SQLite file. In `HUGINN_DATA_DIR` by default |
