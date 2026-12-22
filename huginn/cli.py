"""
Huginn CLI — Rich interactive command-line interface.

Usage:
    huginn                          # Interactive mode (default)
    huginn scrape <url>             # Scrape a single URL
    huginn extract <urls>...        # Extract structured data
    huginn crawl <url>              # Crawl a site recursively
    huginn search "<query>"         # Search the web
    huginn map <url>                # Map site URLs
    huginn research "<query>"       # Deep research
    huginn serve                    # Start the API server
    huginn doctor                   # Check system health
    huginn templates                # List extraction templates
    huginn config                   # Show current config
"""

import asyncio
import csv
import json
import platform
import sys
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import click
import yaml
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Prompt
from rich.syntax import Syntax
from rich.table import Table

from huginn import __version__, _branding
from huginn.errors import HuginnRuntimeError

console = Console()
err_console = Console(stderr=True)


def _note(text, style: str = "red"):
    """A line on standard error, as it is: an address can hold square brackets."""
    err_console.print(str(text), style=style, markup=False, highlight=False, soft_wrap=True)


def _banner():
    v = __version__
    return f"""[bold bright_cyan]
╔══════════════════════════════════════════════════════════╗
║  {_branding.name}  —  Autonomous Web Scraping API           ║
║                                                          ║
║          v{v:<10}                     ║
╚══════════════════════════════════════════════════════════╝[/bold bright_cyan]"""


def _print_banner():
    console.print(_banner())


def _serialize(data, fmt: str) -> str:
    """The data as text in the requested format."""
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if fmt == "yaml":
        return yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    if fmt == "csv":
        rows = _rows(data)
        buf = StringIO()
        w = csv.DictWriter(buf, fieldnames=list(dict.fromkeys(name for row in rows for name in row)))
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()
    if fmt == "markdown":
        return _to_markdown(data)
    if fmt == "raw":
        return str(data)
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _rows(data) -> list:
    """What a table is made of: the records in the data, or else the data as one row."""
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)]
        data = lists[0] if lists else [data]
    return [row if isinstance(row, dict) else {"value": row} for row in data]


def _write_output(data, path: str, fmt: str):
    """Write data to file or stdout in requested format."""
    _write_text(_serialize(data, fmt), path, fmt)


def _write_text(text: str, path: str, fmt: str):
    if path and path != "-":
        Path(path).write_text(text, encoding="utf-8")
        err_console.print(f"[green]Wrote {Path(path).resolve()}[/green]")
    elif not sys.stdout.isatty():
        # Piped or captured: plain text, no Rich wrapping or markup.
        sys.stdout.write(text)
    else:
        if fmt in ("json", "yaml"):
            console.print(Syntax(text, fmt, theme="monokai"))
        else:
            console.print(text)


def _to_markdown(data):
    if isinstance(data, dict):
        lines = ["# Results", ""]
        for k, v in data.items():
            lines.append(f"## {k}")
            if isinstance(v, (list, dict)):
                lines.append("```json"); lines.append(json.dumps(v, indent=2, ensure_ascii=False)); lines.append("```")
            else:
                lines.append(str(v))
            lines.append("")
        return "\n".join(lines)
    elif isinstance(data, list):
        lines = ["# Results", ""]
        for i, item in enumerate(data, 1):
            lines.append(f"## Item {i}")
            if isinstance(item, dict):
                for k, v in item.items(): lines.append(f"- **{k}**: {v}")
            else:
                lines.append(str(item))
            lines.append("")
        return "\n".join(lines)
    return str(data)


def _load_urls(source: str) -> list:
    """Load URLs from file or stdin."""
    raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return [line.strip() for line in raw.strip().splitlines()
            if line.strip() and not line.strip().startswith("#")]


def _run_async(coro):
    try:
        return asyncio.run(coro)
    except KeyboardInterrupt:
        err_console.print("\n[bold yellow]Interrupted.[/bold yellow]")
        return 130


async def _get_browser():
    from .browser import BrowserManager
    from .config import load_config
    browser = BrowserManager(config=load_config().browser)
    await browser.start()
    return browser


async def _stop_browser(browser):
    try:
        await browser.stop()
    except Exception:
        pass


async def _run_and_write(label: str, work, out: str, outfmt: str) -> int:
    """Write what *work* returns and give the exit code. Notes go to standard error.

    *work* gets a started browser. A result that says it is no success is written too, and ends with 1.
    """
    from .web_address import own_words
    browser = None
    try:
        with Progress(SpinnerColumn(), TextColumn(f"[bold cyan]{label}..."), console=err_console, transient=True) as p:
            p.add_task(label)
            browser = await _get_browser()
            data = await work(browser)
        _write_output(data, out, outfmt)
        if isinstance(data, dict) and data.get("success") is False:
            reason = data.get("error") or "; ".join(data.get("validation_errors", [])) or "nothing was found"
            _note(f"Error: {reason}")
            return 1
        return 0
    except click.ClickException:
        raise
    except Exception as exc:
        _note(f"Error: {own_words(exc)}")
        return 1
    finally:
        if browser:
            await _stop_browser(browser)


def _template(name):
    """The template of that name, or None without a name. An unknown one is a usage error."""
    from .templates import get_template, list_templates
    if not name:
        return None
    if name not in list_templates():
        raise click.BadParameter(f"unknown template. Known are {', '.join(list_templates())}", param_hint="'-t'")
    return get_template(name)


def _extractor(browser):
    from .config import load_config
    from .extractor import Extractor
    chosen = load_config().extract
    return Extractor(browser, llm_provider=chosen.llm_provider, llm_model=chosen.llm_model)


# ─── Interactive Mode ────────────────────────────────────────────────────

def _menu():
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("Key", style="bold cyan", width=8)
    table.add_column("Command", style="bold white", width=20)
    table.add_column("Description", style="dim")
    items = [
        ("[s]", "scrape",     "Probe a single URL"),
        ("[p]", "screenshot", "Capture a screenshot"),
        ("[c]", "crawl",      "Sweep a site recursively"),
        ("[e]", "extract",    "Extract structured data"),
        ("[b]", "batch",      "Batch process URLs from file"),
        ("[r]", "search",     "Seek the web"),
        ("[m]", "map",        "Map site URLs"),
        ("[g]", "graph",      "Map a site as pages and links"),
        ("[d]", "research",   "Deep research"),
        ("[v]", "serve",      "Start API server"),
        ("[t]", "templates",  "List extract templates"),
        ("[M]", "memory",     "Query research memory"),
        ("[W]", "watch",      "Manage page watches"),
        ("[j]", "jobs",       "List running jobs"),
        ("[o]", "config",     "Show config"),
        ("[h]", "doctor",     "Health check"),
        ("[q]", "quit",       "Exit"),
    ]
    for key, cmd, desc in items:
        table.add_row(escape(key), cmd, desc)  # "[s]" alone is a style.
    console.print()
    console.print(Panel(table, title="[bold]Menu[/bold]", border_style="cyan"))
    console.print()


async def _i_scrape():
    url = Prompt.ask("[bold]URL to scrape[/bold]", console=console)
    if not url.strip():
        console.print("[red]URL required.[/red]"); return
    fmt = Prompt.ask(
        "Format(s)",
        choices=["markdown", "html", "links", "screenshot", "raw_html", "metadata", "all"],
        default="markdown", console=console)
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    # Screenshot convenience: default to .png when screenshot is selected and no output given
    if fmt in ("screenshot", "all") and not out.strip():
        from .scrape_files import picture_name
        out = picture_name(url)
    await _do_scrape(url, fmt, out)


async def _do_scrape(url: str, fmt: str, out: str, outfmt: str = "json"):
    from .models import OutputFormat, ScrapeData
    from .scrape_files import (
        choose_targets,
        picture_bytes,
        replace_picture,
        scrape_problem,
        write_text,
    )
    from .scraper import Scraper
    from .web_address import own_words, without_credentials
    fmt_map = {
        "markdown": OutputFormat.MARKDOWN,
        "html": OutputFormat.HTML,
        "links": OutputFormat.LINKS,
        "screenshot": OutputFormat.SCREENSHOT,
        "raw_html": OutputFormat.RAW_HTML,
        "metadata": OutputFormat.METADATA,
    }
    # Parse comma-separated or "all"
    if fmt.strip().lower() == "all":
        formats = list(fmt_map.values())
    else:
        parts = [p.strip().lower() for p in fmt.split(",")]
        unknown = [p for p in parts if p not in fmt_map]
        if unknown or not parts:
            raise click.BadParameter(f"unknown format(s): {', '.join(unknown) or fmt}", param_hint="'-f'")
        formats = [fmt_map[p] for p in parts]
    wants_picture = OutputFormat.SCREENSHOT in formats
    try:
        targets = choose_targets(out, url, wants_picture=wants_picture)
    except (ValueError, OSError, RuntimeError) as exc:  # TargetError, or a path that cannot be followed.
        err_console.print(f"[red]Error: {exc}.[/red]")
        return 1

    browser = None
    try:
        with Progress(SpinnerColumn(), TextColumn("[bold cyan]Scraping..."),
                      console=err_console, transient=True) as p:
            p.add_task("scrape")
            try:
                browser = await _get_browser()
                scraper = Scraper(browser)
                data = await scraper.scrape(url=url, formats=formats)
            except Exception as exc:
                error = own_words(exc, url)
                if not browser:
                    error = f"The browser did not start ({own_words(exc)}). huginn doctor says more"
                data = ScrapeData(metadata={"url": without_credentials(url), "error": error})

        # Everything is decided here, before anything is written.
        picture = picture_bytes(data.screenshot) if wants_picture else None
        # When -o names the picture, nothing else will do.
        named = targets.text is None and out not in ("", "-")
        problem = scrape_problem(data, formats, picture, needs_picture=named)
        # The picture gets a file of its own, and that file never gets text.
        data.screenshot = None
        if problem:
            data.metadata = {**(data.metadata or {}), "error": problem}
        text = _serialize(data.model_dump(exclude_none=True), outfmt)

        # Standard output belongs to the result, which a program may read. Notes go to standard error.
        # The text goes first, so the picture changes only when all the rest worked.
        if targets.text:
            write_text(targets.text, text)
            err_console.print(f"[green]Wrote {targets.text}[/green]")
        else:
            _write_text(text, "", outfmt)
        if picture and targets.picture and not problem:
            replace_picture(targets.picture, picture)
            err_console.print(f"[green]Wrote screenshot {targets.picture}[/green]")
        if problem:
            err_console.print(f"[red]Error: {problem}[/red]")
            return 1
        if wants_picture and not picture:
            err_console.print("[yellow]The page gave no picture.[/yellow]")
        return 0
    except Exception as e:
        err_console.print(f"[red]Error: {e}[/red]")
        return 1
    finally:
        if browser:
            await _stop_browser(browser)


async def _i_screenshot():
    url = Prompt.ask("[bold]URL to screenshot[/bold]", console=console)
    if not url.strip():
        console.print("[red]URL required.[/red]"); return
    out = Prompt.ask("Output file (empty for auto-named .png)", default="", console=console)
    await _do_screenshot(url, out)


async def _i_extract():
    url = Prompt.ask("[bold]URL to extract from[/bold]", console=console)
    if not url.strip():
        console.print("[red]URL required.[/red]"); return
    tpl_name = Prompt.ask("Template (empty for none)", default="", console=console)
    try:
        tpl = _template(tpl_name.strip())
    except click.BadParameter as e:
        console.print(f"[red]{e.message}[/red]"); return
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_extract([url], tpl, out)


async def _do_extract(urls, tpl, out: str, outfmt: str = "json"):
    async def extract(browser):
        return await _extractor(browser).extract(urls=urls, template=tpl)

    return await _run_and_write("Extracting", extract, out, outfmt)


async def _i_crawl():
    url = Prompt.ask("[bold]Starting URL[/bold]", console=console)
    if not url.strip():
        console.print("[red]URL required.[/red]"); return
    depth = int(Prompt.ask("Max depth", default="2", console=console))
    limit = int(Prompt.ask("Page limit", default="50", console=console))
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_crawl(url, depth, limit, out)


async def _do_crawl(url, depth, limit, out, outfmt: str = "json"):
    from .crawler import Crawler
    from .models import OutputFormat

    async def crawl(browser):
        found = await Crawler(browser=browser, max_depth=depth, max_pages=limit).crawl(
            start_url=url, scrape_formats=[OutputFormat.MARKDOWN]
        )
        return {
            "success": bool(found.pages),
            "pages": [{"url": (page.metadata or {}).get("url", ""),
                       "title": (page.metadata or {}).get("title", ""),
                       "markdown": page.markdown} for page in found.pages],
            "stats": {"crawled": found.completed, "discovered": found.total_discovered,
                      "elapsed": round(found.elapsed, 1)},
            "errors": found.errors,
            **({} if found.pages else {"error": "; ".join(found.errors[:3]) or "no page was read"}),
        }

    return await _run_and_write("Crawling", crawl, out, outfmt)


async def _i_search():
    q = Prompt.ask("[bold]Search query[/bold]", console=console)
    if not q.strip():
        console.print("[red]Query required.[/red]"); return
    limit = int(Prompt.ask("Max results", default="5", console=console))
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_search(q, limit, out)


async def _do_search(q, limit, out, outfmt: str = "json"):
    from .config import load_config
    from .searcher import Searcher, configure_search

    async def search(browser):
        configure_search(load_config().search)
        searcher = Searcher(browser)
        items = await searcher.search(query=q, limit=limit)
        if not items:
            tried = "; ".join(
                f"{attempt.engine}: {attempt.error.message if attempt.error else attempt.status}"
                for attempt in searcher.last_metadata.attempts
            )
            raise HuginnRuntimeError(f"No search engine gave a result. {tried}")
        return [{**{name: (item.metadata or {}).get(name, "") for name in ("title", "url", "snippet")},
                 "content": (item.markdown or "")[:5000]} for item in items]

    return await _run_and_write("Searching", search, out, outfmt)


async def _i_map():
    url = Prompt.ask("[bold]URL to map[/bold]", console=console)
    if not url.strip():
        console.print("[red]URL required.[/red]"); return
    search = Prompt.ask("Filter (empty for all)", default="", console=console)
    limit = int(Prompt.ask("Limit", default="5000", console=console))
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_map(url, search or None, limit, out)


async def _i_graph():
    url = Prompt.ask("[bold]URL to graph[/bold]", console=console)
    if not url.strip():
        console.print("[red]URL required.[/red]"); return
    limit = int(Prompt.ask("Page limit", default="500", console=console))
    depth = int(Prompt.ask("Max depth", default="3", console=console))
    include_subdomains = Prompt.ask("Include subdomains? y/n", default="n", console=console).lower() == "y"
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_graph(url, limit, depth, include_subdomains, out, "json")


async def _do_map(url, search, limit, out, outfmt: str = "json"):
    from .mapper import Mapper

    async def map_site(browser):
        mapper = Mapper(browser)
        links = await mapper.map_site(url=url, search=search, limit=limit)
        for warning in mapper.warnings:
            _note(warning, "yellow")
        return [{"url": link} for link in links] if outfmt == "csv" else {"links": links, "count": len(links)}

    return await _run_and_write("Mapping", map_site, out, outfmt)


async def _do_graph(url, limit, max_depth, include_subdomains, out, outfmt):
    from .mapper import Mapper

    async def graph(browser):
        found = await Mapper(browser).map_site_graph(
            start_url=url, include_subdomains=include_subdomains, limit=limit, max_depth=max_depth
        )
        return found.model_dump(mode="json")

    return await _run_and_write("Graph mapping", graph, out, outfmt)


async def _i_research():
    q = Prompt.ask("[bold]Research topic[/bold]", console=console)
    if not q.strip():
        console.print("[red]Query required.[/red]"); return
    depth = int(Prompt.ask("Research depth (1-5)", default="3", console=console))
    max_src = int(Prompt.ask("Max sources", default="10", console=console))
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_research(q, depth, max_src, out)


async def _do_research(q, depth, max_src, out: str, outfmt: str = "json"):
    from .config import load_config
    from .memory import ResearchMemory
    from .researcher import DeepResearcher
    from .searcher import configure_search

    async def research(browser):
        cfg = load_config()
        configure_search(cfg.search)
        researcher = DeepResearcher(browser, llm_provider=cfg.extract.llm_provider, llm_model=cfg.extract.llm_model,
                                    memory=ResearchMemory(cfg.data_dir))
        report = await researcher.research(query=q, depth=depth, max_sources=max_src)
        for warning in report.warnings:
            _note(warning, "yellow")
        return report.report if outfmt == "markdown" else report.to_dict()

    return await _run_and_write("Researching", research, out, outfmt)


async def _do_batch(source: str, operation: str, tpl_name, out: str, outfmt: str, concurrency: int):
    """Run one operation on each URL of a file or stdin. Ends with 1 when any of them failed."""
    from .mapper import Mapper
    from .models import OutputFormat
    from .scraper import Scraper
    from .utils import require_page
    from .web_address import own_words
    template = _template(tpl_name)
    urls = _load_urls(source)
    if not urls:
        _note("No URLs found.")
        return 1
    failed = []

    async def batch(browser):
        async def one(url: str) -> dict:
            if operation == "extract":
                data = await _extractor(browser).extract(urls=[url], template=template)
                if not data["success"]:
                    raise HuginnRuntimeError(data.get("error") or "; ".join(data.get("validation_errors", [])))
                return {"data": data}
            if operation == "map":
                return {"links": await Mapper(browser).map_site(url=url, limit=500)}
            page = await Scraper(browser).scrape(url=url, formats=[OutputFormat.MARKDOWN])
            require_page(page)  # Some failures come back as a result, not as an exception.
            return {"title": (page.metadata or {}).get("title", ""), "markdown": page.markdown or ""}

        async def entry(url: str) -> dict:
            async with places:
                try:
                    return {"url": url, "status": "ok", **await one(url)}
                except Exception as exc:
                    failed.append(url)
                    return {"url": url, "status": "error", "error": own_words(exc)}

        places = asyncio.Semaphore(concurrency)
        return list(await asyncio.gather(*map(entry, urls)))

    code = await _run_and_write(f"Batch {operation} of {len(urls)} URLs", batch, out, outfmt)
    if failed:
        _note(f"{len(failed)} of {len(urls)} URLs failed.")
    return 1 if failed else code


async def _write_answer(question, out="", outfmt="json") -> int:
    """Write what *question* returns and give the exit code."""
    from .web_address import own_words
    try:
        answer = await question()
    except Exception as exc:
        _note(f"Error: {own_words(exc)}")
        return 1
    _write_output(answer, out, outfmt)
    return 0


async def _ask_memory(question, out="", outfmt="json") -> int:
    """Write what *question* gets from the research memory that the server uses too."""
    from .config import load_config
    from .memory import ResearchMemory
    return await _write_answer(lambda: question(ResearchMemory(load_config().data_dir)), out, outfmt)


async def _memory_query(q, n, out, outfmt):
    return await _ask_memory(lambda memory: memory.query(q, n_results=n), out, outfmt)


async def _memory_reports(out, outfmt):
    async def reports(memory):
        found = await memory.get_all_reports()
        return {"reports": found, "count": len(found)}

    return await _ask_memory(reports, out, outfmt)


async def _memory_related(topic, n, out, outfmt):
    async def related(memory):
        topics = await memory.get_related_topics(topic, n_results=n)
        return {"topic": topic, "related": topics, "count": len(topics)}

    return await _ask_memory(related, out, outfmt)


async def _memory_delete(report_id):
    async def delete(memory):
        deleted = await memory.delete_report(report_id)
        if not deleted:
            raise HuginnRuntimeError("There is no report with this id")
        return {"id": report_id, "deleted": deleted}

    return await _ask_memory(delete)


def _ask_server(method: str, path: str, body=None, *, out="", outfmt="json") -> int:
    """Write the answer of the running server. The watches live there, not in this process."""
    import httpx

    from .config import load_config
    server = load_config().server
    host = "127.0.0.1" if server.host in ("0.0.0.0", "::") else server.host
    address = f"http://{f'[{host}]' if ':' in host else host}:{server.port}"
    headers = {"Authorization": f"Bearer {server.api_key}"} if server.api_key else {}
    try:
        response = httpx.request(method, address + path, json=body, headers=headers, timeout=server.request_timeout)
    except httpx.HTTPError as exc:
        _note(f"Error: no server answers at {address} ({type(exc).__name__}). Start it with huginn serve")
        return 1
    try:
        answer = response.json()
    except ValueError:
        answer = {}
    said = answer if isinstance(answer, dict) else {}
    if response.is_error or said.get("success") is False:
        reason = said.get("detail") or said.get("error") or said.get("message") or "refused"
        _note(f"Error: HTTP {response.status_code}: {reason}")
        return 1
    _write_output(answer, out, outfmt)
    return 0


def _watch_path(url: str) -> str:
    from urllib.parse import quote
    return f"/v1/watch/{quote(url, safe=':/')}"


def _watch_add(url, selectors, interval, webhook):
    body = {"url": url, "check_interval_seconds": interval}
    if selectors:
        body["selectors"] = list(selectors)
    if webhook:
        body["webhook_url"] = webhook
    return _ask_server("POST", "/v1/watch", body)


def _age(created_at, now) -> str:
    try:
        return str(now - datetime.fromisoformat(created_at)).split(".")[0]
    except (TypeError, ValueError):  # No time, or one without its zone.
        return "unknown"


async def _jobs_list(out, outfmt):
    from .config import load_config
    from .job_store import JobStore

    async def jobs():
        store = JobStore(load_config().db_path)
        try:
            await store.init()
            found = await store.list_jobs()
        finally:
            await store.close()
        now = datetime.now(timezone.utc)
        for job in found:
            job["age"] = _age(job["created_at"], now)
        return {"jobs": found, "count": len(found)}

    return await _write_answer(jobs, out, outfmt)


# ─── Click CLI ─────────────────────────────────────────────────────────────

@click.group(
    invoke_without_command=True,
    context_settings=dict(help_option_names=["-h", "--help"]),
    help=f"{_branding.name} — {_branding.description}. Run '{_branding.short_name} COMMAND --help' for details on any subcommand.",
)
@click.version_option(version=__version__, prog_name=_branding.name)
@click.pass_context
def cli(ctx):
    """{name} — Autonomous web scraping API.\n\n
    Run '{short_name} COMMAND --help' for details on any subcommand.
    """.format(name=_branding.name, short_name=_branding.short_name)
    if ctx.invoked_subcommand is None:
        # No command = interactive mode (but check if stdin is a tty)
        if sys.stdin.isatty():
            _interactive_mode()
        else:
            click.echo(ctx.get_help())
            ctx.exit()


# ─── scrape ────────────────────────────────────────────────────────────────

@cli.command(name="scrape")
@click.argument("url")
@click.option("-f", "--format", "fmt", default="markdown",
              help="Output format(s): markdown, html, links, screenshot, raw_html, metadata. "
                   "Comma-separated or 'all' for every format.")
@click.option("-o", "--output", default="-", help="Output file (default: stdout; auto-named .png for screenshots)")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def scrape_cmd(url, fmt, output, outfmt):
    """Scrape a single URL.

    \b
    Examples:
      huginn scrape https://example.com
      huginn scrape https://example.com -f html
      huginn scrape https://example.com -f screenshot -o shot.png
      huginn scrape https://example.com -f markdown,screenshot,links
      huginn scrape https://example.com -f all -o result.json

    Exits 1 if the scrape failed or gave nothing of what was asked for. The JSON
    with the error is still written. A picture file is only replaced by a new
    picture; with -o shot.png the JSON goes to standard output.
    """
    sys.exit(_run_async(_do_scrape(url, fmt, output, outfmt)) or 0)


# ─── screenshot (convenience) ────────────────────────────────────────────────

@cli.command(name="screenshot")
@click.argument("url")
@click.option("-o", "--output", default=None, help="Output PNG file (default: <host>.png)")
def screenshot_cmd(url, output):
    """Take a screenshot of a URL.

    \b
    Examples:
      huginn screenshot https://example.com
      huginn screenshot https://example.com -o homepage.png
    """
    sys.exit(_run_async(_do_screenshot(url, output)) or 0)


async def _do_screenshot(url: str, out: str):
    from .models import OutputFormat
    from .scrape_files import followed, picture_bytes, picture_name, replace_picture, scrape_problem
    browser = None
    try:
        target = followed(out or picture_name(url))
        with Progress(SpinnerColumn(), TextColumn("[bold cyan]Capturing..."),
                      console=console) as p:
            p.add_task("screenshot")
            browser = await _get_browser()
            from .scraper import Scraper
            scraper = Scraper(browser)
            data = await scraper.scrape(url=url, formats=[OutputFormat.SCREENSHOT])

        picture = picture_bytes(data.screenshot)
        problem = scrape_problem(data, [OutputFormat.SCREENSHOT], picture, needs_picture=True)
        if problem or not picture:
            console.print(f"[red]Screenshot failed: {problem}[/red]")
            return 1
        replace_picture(target, picture)
        console.print(f"[green]Wrote {target}[/green]")
        return 0
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        return 1
    finally:
        if browser:
            await _stop_browser(browser)


# ─── extract ───────────────────────────────────────────────────────────────

@cli.command(name="extract")
@click.argument("urls", nargs=-1, required=True)
@click.option("-t", "--template", default=None, help="Template name (product, article, ...)")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def extract_cmd(urls, template, output, outfmt):
    """Extract structured data from URLs.

    \b
    Examples:
      huginn extract https://example.com -t product
      huginn extract https://example.com -t article -o article.json
      huginn extract https://site.com/a https://site.com/b -t person
    """
    sys.exit(_run_async(_do_extract(list(urls), _template(template), output, outfmt)) or 0)


# ─── crawl ───────────────────────────────────────────────────────────────────

@cli.command(name="crawl")
@click.argument("url")
@click.option("-d", "--depth", default=2, show_default=True, help="Max crawl depth")
@click.option("-l", "--limit", default=50, show_default=True, help="Max pages")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def crawl_cmd(url, depth, limit, output, outfmt):
    """Crawl a site recursively.

    \b
    Examples:
      huginn crawl https://example.com
      huginn crawl https://example.com -d 3 -l 100
      huginn crawl https://docs.python.org -d 2 -o crawl.json
    """
    sys.exit(_run_async(_do_crawl(url, depth, limit, output, outfmt)) or 0)


# ─── search ──────────────────────────────────────────────────────────────────

@cli.command(name="search")
@click.argument("query")
@click.option("-l", "--limit", default=5, show_default=True, help="Max results")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def search_cmd(query, limit, output, outfmt):
    """Search the web.

    \b
    Examples:
      huginn search "python web scraping"
      huginn search "python web scraping" -l 10
    """
    sys.exit(_run_async(_do_search(query, limit, output, outfmt)) or 0)


# ─── map ─────────────────────────────────────────────────────────────────────

@cli.command(name="map")
@click.argument("url")
@click.option("-l", "--limit", default=5000, show_default=True, help="Max URLs")
@click.option("-s", "--search-filter", default=None, help="Filter URLs")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def map_cmd(url, limit, search_filter, output, outfmt):
    """Map/discover URLs on a site."""
    sys.exit(_run_async(_do_map(url, search_filter, limit, output, outfmt)) or 0)


@cli.command(name="graph")
@click.argument("url")
@click.option("-l", "--limit", default=500, show_default=True, help="Max pages to discover")
@click.option("-d", "--max-depth", default=3, show_default=True, help="BFS depth limit")
@click.option("--include-subdomains", is_flag=True, help="Include subdomains")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def graph_cmd(url, limit, max_depth, include_subdomains, output, outfmt):
    """Map a site as a directed graph (pages + links).

    BFS crawl up to max_depth, returning nodes and edges.
    Useful for site architecture analysis.

    \b
    Examples:
      huginn graph https://example.com
      huginn graph https://example.com --max-depth 5 -o sitemap.json
    """
    sys.exit(_run_async(_do_graph(url, limit, max_depth, include_subdomains, output, outfmt)) or 0)


# ─── research ────────────────────────────────────────────────────────────────

@cli.command(name="research")
@click.argument("query")
@click.option("-d", "--depth", type=click.IntRange(1, 5), default=3, show_default=True,
              help="Rounds of searching and reading")
@click.option("-s", "--sources", type=click.IntRange(1, 100), default=10, show_default=True, help="Most pages to read")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
def research_cmd(query, depth, sources, output, outfmt):
    """Search, read and report on a question. Needs a model and its key.

    \b
    Examples:
      huginn research "AI alignment trends"
      huginn research "climate policy 2024" --depth 5
      huginn research "quantum computing" -o report.md -F markdown
    """
    sys.exit(_run_async(_do_research(query, depth, sources, output, outfmt)) or 0)


# ─── serve ──────────────────────────────────────────────────────────────────────

def _is_news(record) -> bool:
    """False for the traceback of a start that failed, which has its own line, and of a request that a stop cut off."""
    was_cut_off = record.exc_info and record.exc_info[0] is asyncio.CancelledError
    return not was_cut_off and not record.getMessage().startswith("Traceback")


@cli.command(name="serve")
@click.option(
    "--host", default=None, help="Bind host (default: config/HUGINN_HOST or 127.0.0.1)"
)
@click.option(
    "--port", type=int, default=None, help="Bind port (default: config/HUGINN_PORT or 7432)"
)
@click.option("--config", default=None, help="Config file path")
@click.option("--no-stealth/--stealth", default=False, help="Disable stealth modes")
@click.option("--no-headless/--headless", default=False, help="Show browser window")
@click.option("--api-key", default=None, help="API key override")
@click.option(
    "--log-level",
    default=None,
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
    help="Log level (default: config/HUGINN_LOG_LEVEL or INFO)",
)
def serve_cmd(host, port, config, no_stealth, no_headless, api_key, log_level):
    """Start the API server.

    \b
    Examples:
      huginn serve                    # Default: 127.0.0.1:7432
      huginn serve --port 8080        # Custom port
      huginn serve --api-key secret   # Require auth
    """
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    import logging

    import uvicorn

    from .api import create_app
    from .config import load_config
    from .errors import HuginnRuntimeError
    from .keyless import require_loopback

    cfg = load_config(config)
    if host:
        cfg.server.host = host
    if port:
        cfg.server.port = port
    if no_stealth:
        cfg.browser.stealth_mode = False
    if no_headless:
        cfg.browser.headless = False
    if api_key:
        cfg.server.api_key = api_key
    if log_level:
        cfg.log_level = log_level
    if not cfg.server.api_key:
        try:
            require_loopback(cfg.server.host)
        except HuginnRuntimeError as exc:
            _note(f"Error: {exc}"); sys.exit(1)

    console.print(f"[green]Starting server on {cfg.server.host}:{cfg.server.port}[/green]")
    logging.getLogger("uvicorn.error").addFilter(_is_news)
    uvicorn.run(
        create_app(cfg),
        host=cfg.server.host,
        port=cfg.server.port,
        log_level=cfg.log_level.lower(),
        access_log=False,  # It repeats the query. metrics.py logs a line for each request.
        timeout_graceful_shutdown=5,  # A crawl that streams would hold up the stop until its last page.
    )


# ─── templates ─────────────────────────────────────────────────────────────────

@cli.command(name="templates")
def templates_cmd():
    """List available extraction templates."""
    from .templates import get_all_templates
    table = Table(title="[bold]Extraction Templates[/bold]", border_style="cyan")
    table.add_column("Name", style="bold cyan")
    table.add_column("Description", style="dim")
    table.add_column("Required Fields", style="yellow")
    for name, t in get_all_templates().items():
        req = ", ".join(t.schema.get("required", [""]))
        table.add_row(name, t.description, req)
    console.print(table)



# ─── batch ───────────────────────────────────────────────────────────────────

@cli.command(name="batch")
@click.argument("source")
@click.option("-x", "--operation", type=click.Choice(["scrape", "extract", "map"]),
              default="scrape", help="Operation to run on each URL")
@click.option("-t", "--template", default=None, help="Template for extract operation")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json", help="Serialization format")
@click.option("-c", "--concurrency", type=click.IntRange(1, 20), default=1, show_default=True,
              help="URLs read at the same time")
def batch_cmd(source, operation, template, output, outfmt, concurrency):
    """Batch process URLs from a file or stdin (use '-' for stdin)."""
    sys.exit(_run_async(_do_batch(source, operation, template, output, outfmt, concurrency)) or 0)


# ─── memory ──────────────────────────────────────────────────────────────────

@cli.group(name="memory")
def memory_group():
    """Manage research memory."""

@memory_group.command(name="query")
@click.argument("query_text")
@click.option("-n", default=10, show_default=True, help="Max results")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json")
def memory_query_cmd(query_text, n, output, outfmt):
    """Semantic search over accumulated research memory."""
    sys.exit(_run_async(_memory_query(query_text, n, output, outfmt)) or 0)

@memory_group.command(name="reports")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json")
def memory_reports_cmd(output, outfmt):
    """List all stored research reports."""
    sys.exit(_run_async(_memory_reports(output, outfmt)) or 0)

@memory_group.command(name="related")
@click.argument("topic")
@click.option("-n", default=10, show_default=True)
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json")
def memory_related_cmd(topic, n, output, outfmt):
    """Find topics related to a given topic."""
    sys.exit(_run_async(_memory_related(topic, n, output, outfmt)) or 0)

@memory_group.command(name="delete")
@click.argument("report_id")
def memory_delete_cmd(report_id):
    """Delete a research report from memory."""
    sys.exit(_run_async(_memory_delete(report_id)) or 0)


# ─── watch ────────────────────────────────────────────────────────────────────

@cli.group(name="watch")
def watch_group():
    """Manage the page watches of the running server."""

@watch_group.command(name="add")
@click.argument("url")
@click.option("--selector", "selectors", multiple=True, help="Watch only what this CSS selector matches (repeatable)")
@click.option("--interval", default=3600, show_default=True, help="Check interval in seconds")
@click.option("--webhook", default=None, help="Webhook URL for notifications")
def watch_add_cmd(url, selectors, interval, webhook):
    """Add a page watch."""
    sys.exit(_watch_add(url, selectors, interval, webhook))

@watch_group.command(name="list")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json")
def watch_list_cmd(output, outfmt):
    """List all active watches."""
    sys.exit(_ask_server("GET", "/v1/watches", out=output, outfmt=outfmt))

@watch_group.command(name="check")
@click.argument("url")
def watch_check_cmd(url):
    """Check a watched URL for changes now."""
    sys.exit(_ask_server("POST", _watch_path(url) + "/check"))

@watch_group.command(name="remove")
@click.argument("url")
def watch_remove_cmd(url):
    """Remove a page watch."""
    sys.exit(_ask_server("DELETE", _watch_path(url)))


# ─── jobs ────────────────────────────────────────────────────────────────────

@cli.command(name="jobs")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "csv", "markdown", "raw"]),
              default="json")
def jobs_cmd(output, outfmt):
    """List the jobs of the server, the newest first."""
    sys.exit(_run_async(_jobs_list(output, outfmt)) or 0)


# ─── completion ───────────────────────────────────────────────────────────────

@cli.command(name="completion")
@click.option("--shell", type=click.Choice(["bash", "zsh", "fish"]),
              default="bash", help="Shell type")
def completion_cmd(shell):
    """Print shell completion script.

    Example: eval "$(huginn completion --shell zsh)"
    """
    from click.shell_completion import get_completion_class
    click.echo(get_completion_class(shell)(cli, {}, "huginn", "_HUGINN_COMPLETE").source())


# ─── config ──────────────────────────────────────────────────────────────────

@cli.command(name="config")
@click.option("-o", "--output", default="-", help="Output file")
@click.option("-F", "--out-format", "outfmt", type=click.Choice(["json", "yaml", "raw"]),
              default="json")
def config_cmd(output, outfmt):
    """Show current configuration."""
    from .config import load_config
    cfg = load_config()
    data = {
        "browser": {
            "backend": cfg.browser.backend,
            "headless": cfg.browser.headless,
            "viewport": f"{cfg.browser.viewport_width}x{cfg.browser.viewport_height}",
        },
        "crawl": {
            "max_depth": cfg.crawl.max_depth if hasattr(cfg, "crawl") else 3,
            "max_pages": cfg.crawl.max_pages if hasattr(cfg, "crawl") else 100,
        },
        "server": {
            "host": cfg.server.host,
            "port": cfg.server.port,
            "api_key": "***" if cfg.server.api_key else "none",
        },
        "data_dir": str(cfg.data_dir),
        "db_path": str(cfg.db_path),
    }
    _write_output(data, output, outfmt)


# ─── doctor ──────────────────────────────────────────────────────────────────

@cli.command(name="doctor")
def doctor_cmd():
    """Check system health."""
    _run_async(_doctor())


async def _doctor():
    table = Table(title="[bold]System Health[/bold]", border_style="green")
    table.add_column("Component", style="bold")
    table.add_column("Status", style="bold")
    table.add_column("Details", style="dim")
    table.add_row("Python", "[green]OK[/green]", platform.python_version())

    deps = {
        "fastapi": "fastapi",
        "uvicorn": "uvicorn",
        "playwright": "playwright",
        "httpx": "httpx",
        "pydantic": "pydantic",
        "chromadb": "chromadb",
        "rich": "rich",
        "click": "click",
    }
    pw_ok = False
    for name, pkg in deps.items():
        try:
            mod = __import__(pkg)
            ver = getattr(mod, "__version__", "installed")
            if name == "playwright":
                pw_ok = True
            table.add_row(name, "[green]OK[/green]", ver)
        except ImportError:
            table.add_row(name, "[red]MISSING[/red]", "")

    if pw_ok:
        try:
            from playwright.async_api import async_playwright
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.goto("about:blank")
            await browser.close()
            await pw.stop()
            table.add_row("Chromium browser", "[green]OK[/green]", "Launched successfully")
        except Exception as e:
            table.add_row("Chromium browser", "[red]FAIL[/red]", str(e)[:50])
    else:
        table.add_row("Chromium browser", "[red]MISSING[/red]", "")

    from .doctor import run_all_checks
    colors = {"ok": "green", "warn": "yellow", "fail": "red", "skip": "dim"}
    for check in await run_all_checks():
        color = colors[check.status.value]
        table.add_row(check.component, f"[{color}]{check.status.value.upper()}[/{color}]", check.details)

    from .config import load_config
    from .private_files import make_own_folder
    cfg = load_config()
    data_dir = Path(cfg.data_dir) if not isinstance(cfg.data_dir, Path) else cfg.data_dir
    db_path = Path(cfg.db_path) if not isinstance(cfg.db_path, Path) else cfg.db_path
    table.add_row("Data dir", "[green]OK[/green]", str(data_dir))
    table.add_row("DB path", "[green]OK[/green]", str(db_path))
    table.add_row("Default port", "[green]OK[/green]", str(cfg.server.port))

    # Quickstart validation
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((cfg.server.host, cfg.server.port))
        table.add_row("Port free", "[green]OK[/green]", f"{cfg.server.host}:{cfg.server.port}")
    except OSError:
        table.add_row("Port free", "[yellow]IN USE[/yellow]", f"{cfg.server.host}:{cfg.server.port}")
    finally:
        s.close()

    try:
        make_own_folder(data_dir)
        test_file = data_dir / ".write_test"
        test_file.write_text("ok")
        test_file.unlink()
        table.add_row("Data dir writable", "[green]OK[/green]", "")
    except OSError as e:
        table.add_row("Data dir writable", "[red]FAIL[/red]", str(e)[:40])

    console.print(table)


# ─── Interactive Mode Entry ──────────────────────────────────────────────────

def _interactive_mode():
    _print_banner()
    while True:
        _menu()
        choice = console.input("[bold cyan]huginn[/bold cyan] ").strip()
        key = choice.lower()
        if not key:
            continue
        if key in ("q", "quit", "exit"):
            console.print("[dim]Goodbye.[/dim]")
            break
        elif choice == "M" or key == "memory":  # Before the map, which has the small letter.
            _run_async(_i_memory())
        elif key in ("s", "scrape"):
            _run_async(_i_scrape())
        elif key in ("p", "screenshot"):
            _run_async(_i_screenshot())
        elif key in ("c", "crawl"):
            _run_async(_i_crawl())
        elif key in ("e", "extract"):
            _run_async(_i_extract())
        elif key in ("r", "search"):
            _run_async(_i_search())
        elif key in ("m", "map"):
            _run_async(_i_map())
        elif key in ("g", "graph"):
            _run_async(_i_graph())
        elif key in ("d", "research"):
            _run_async(_i_research())
        elif key in ("v", "serve"):
            _i_serve()
        elif key in ("t", "templates"):
            templates_cmd.callback()
        elif key in ("b", "batch"):
            _run_async(_i_batch())
        elif key in ("w", "watch"):
            _i_watch()
        elif key in ("j", "jobs"):
            _run_async(_i_jobs())
        elif key in ("o", "config"):
            config_cmd.callback("-", "json")
        elif key in ("h", "doctor", "health"):
            _run_async(_doctor())
        else:
            console.print(f"[red]Unknown command:[/red] {choice}. Type a command name or its key (s=scrape, q=quit, …)")
        console.print()



async def _i_batch():
    src = Prompt.ask("URL source file (or '-' for stdin)", default="urls.txt", console=console)
    op = Prompt.ask("Operation", choices=["scrape", "extract", "map"], default="scrape", console=console)
    tpl_name = ""
    if op == "extract":
        tpl_name = Prompt.ask("Template (empty for none)", default="", console=console)
    out = Prompt.ask("Output file (empty for stdout)", default="", console=console)
    await _do_batch(src, op, tpl_name or None, out or "-", "json", 1)

async def _i_memory():
    sub = Prompt.ask("Memory command", choices=["query", "reports", "related", "delete"],
                     default="query", console=console)
    if sub == "query":
        q = Prompt.ask("Query text", console=console)
        n = int(Prompt.ask("Max results", default="10", console=console))
        await _memory_query(q, n, "-", "json")
    elif sub == "reports":
        await _memory_reports("-", "json")
    elif sub == "related":
        topic = Prompt.ask("Topic", console=console)
        await _memory_related(topic, 10, "-", "json")
    elif sub == "delete":
        rid = Prompt.ask("Report ID", console=console)
        await _memory_delete(rid)

def _i_watch():
    sub = Prompt.ask("Watch command", choices=["add", "list", "check", "remove"],
                     default="list", console=console)
    if sub == "list":
        _ask_server("GET", "/v1/watches"); return
    url = Prompt.ask("URL", console=console)
    if sub == "add":
        sel = Prompt.ask("CSS selector (empty for whole page)", default="", console=console)
        _watch_add(url, [sel] if sel else [], 3600, None)
    elif sub == "check":
        _ask_server("POST", _watch_path(url) + "/check")
    elif sub == "remove":
        _ask_server("DELETE", _watch_path(url))

async def _i_jobs():
    await _jobs_list("-", "json")

def _i_serve():
    from .config import load_config
    server = load_config().server
    port = int(Prompt.ask("Port", default=str(server.port), console=console))
    host = Prompt.ask("Host", default=server.host, console=console)
    serve_cmd.callback(host=host, port=port, config=None, no_stealth=False, no_headless=False,
                       api_key=None, log_level=None)


# ─── Main Entry Point ─────────────────────────────────────────────────────────

def main():
    cli()


if __name__ == "__main__":
    main()
