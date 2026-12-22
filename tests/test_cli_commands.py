"""The commands of `huginn`, from the command line to the written result.

Only the web, the model and the search engines are stand-ins.
"""

import asyncio
import base64
import csv
import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from huginn import cli as commands
from huginn import memory, search_queue, searcher, starsearch_scrape
from huginn.job_store import JobStore
from huginn.search_queue import SearchQueue
from tests.stand_in_model import model  # noqa: F401 - a fixture
from tests.stand_in_server import server  # noqa: F401 - a fixture
from tests.stand_in_site import (  # noqa: F401 - site is a fixture
    BOT_CHECK,
    article,
    browser,
    like,
    site,
)
from tests.test_research import WordsAsMeaning

HOME = "https://shop.example/"
LAMP = f"{HOME}lamp"
WALL = f"{HOME}wall"
PICTURE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


@pytest.fixture
def run(site, model, monkeypatch, tmp_path):  # noqa: F811
    site.pages[HOME] = article("Shop", "All that we sell is here.", f"<a href='{LAMP}'>Lamp</a>")
    site.pages[LAMP] = article("Lamp", "A lamp of brass for forty euros.")
    site.pages[WALL] = BOT_CHECK
    model.answer = lambda prompt: {"product_name": "Lamp", "price": "40 EUR"}

    async def search(query):
        if query == "nothing":
            return []
        return [{"title": "Brass lamp", "link": LAMP, "snippet": "A brass lamp."}]

    async def start():
        return browser()

    monkeypatch.setattr(starsearch_scrape, "search_web", like(starsearch_scrape.search_web, search))
    monkeypatch.setattr(search_queue, "SEARCH_QUEUE", SearchQueue())
    monkeypatch.setattr(searcher, "SEARCH_ENGINE_HEALTH", searcher.SearchEngineHealthRegistry())
    monkeypatch.setattr(commands, "_get_browser", start)
    monkeypatch.setattr(memory, "_embedding_function", WordsAsMeaning)
    monkeypatch.setenv("HUGINN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HUGINN_SEARCH_GAP_SECONDS", "0")
    monkeypatch.chdir(tmp_path)

    def run(*argv, code=0, text=False, **more):
        result = CliRunner().invoke(commands.cli, argv, **more)
        assert result.exit_code == code, result.output
        return result if text or code else json.loads(result.stdout)

    return run


def test_extract(run, model):  # noqa: F811
    done = run("extract", LAMP, "-t", "product")
    assert done["data"] == {"product_name": "Lamp", "price": "40 EUR"}
    assert "Task" not in model.prompts[0] and "original_price" in model.prompts[0]


def test_extract_uses_the_configured_model(run, model, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HUGINN_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("HUGINN_LLM_MODEL", "claude-sonnet-5-6")
    run("extract", LAMP)
    assert model.asked[0].url.host == "api.anthropic.com"
    assert json.loads(model.asked[0].content)["model"] == "claude-sonnet-5-6"


def test_extract_that_fails_ends_with_an_error(run):
    failed = run("extract", WALL, code=1)
    assert json.loads(failed.stdout)["success"] is False
    assert "No content could be extracted" in failed.stderr
    assert "Known are product" in run("extract", LAMP, "-t", "lamp", code=2).output


def test_crawl(run):
    done = run("crawl", HOME, "-d", "1")
    assert [page["title"] for page in done["pages"]] == ["Shop", "Lamp"]
    assert "bot check" in run("crawl", WALL, code=1).stderr


def test_search(run):
    assert run("search", "brass lamp")[0]["url"] == LAMP
    assert "No search engine gave a result. " in run("search", "nothing", code=1).stderr


def test_map_and_graph(run):
    assert run("map", HOME) == {"links": [LAMP], "count": 1}
    assert run("map", HOME, "-s", "vase") == {"links": [], "count": 0}
    assert [node["url"] for node in run("graph", HOME, "-d", "1")["nodes"]] == [HOME, LAMP]
    assert "bot check" in run("map", WALL, code=1).stderr


@pytest.mark.parametrize("command", [("map", HOME), ("search", "brass lamp"), ("crawl", HOME), ("scrape", LAMP), ("extract", LAMP)])
def test_every_result_can_be_a_table(run, command):
    rows = list(csv.DictReader(io.StringIO(run(*command, "-F", "csv", text=True).stdout)))
    assert rows and LAMP in str(rows) + str(command)


def test_output_file(run, tmp_path):
    done = run("map", HOME, "-o", "links.json", text=True)
    assert json.loads((tmp_path / "links.json").read_text())["links"] == [LAMP]
    assert (done.stdout, [path.name for path in tmp_path.glob("-*")]) == ("", [])


@pytest.mark.parametrize("concurrency", ["1", "3"])
def test_batch(run, tmp_path, concurrency):
    (tmp_path / "urls.txt").write_text(f"# lamps\n{LAMP}\n{WALL}\n")
    failed = run("batch", "urls.txt", "-c", concurrency, code=1)
    good, bad = json.loads(failed.stdout)
    assert (good["status"], good["title"], bad["status"]) == ("ok", "Lamp", "error")
    assert "bot check" in bad["error"] and "1 of 2 URLs failed" in failed.stderr
    assert run("batch", "-", "-x", "map", input=HOME)[0]["links"] == [LAMP]
    assert run("batch", "-", "-x", "extract", "-t", "product", input=LAMP)[0]["data"]["data"]["price"] == "40 EUR"


def test_research_and_what_memory_keeps_of_it(run, model):  # noqa: F811
    claim = {"claim": "A lamp costs forty euros", "topic": "price", "quote": "for forty euros"}
    model.answer = lambda prompt: (
        {"claims": [claim]} if prompt.startswith("List") else {"summary": "Forty."} if prompt.startswith("These") else "It costs forty."
    )
    report = run("research", "brass lamp price", "-d", "1")
    assert (report["findings"][0]["claim"], report["warnings"]) == (claim["claim"], [])
    assert "It costs forty." in run("research", "brass lamp", "-d", "1", "-F", "markdown", text=True).stdout
    listed = run("memory", "reports")
    assert (listed["count"], listed["reports"][1]["query"]) == (2, "brass lamp price")
    assert run("memory", "query", "forty euros", "-n", "1")[0]["text"] == claim["claim"]
    assert run("memory", "related", "lamp")["related"] == ["price"]
    gone = listed["reports"][1]["id"]
    assert run("memory", "delete", gone)["id"] == gone
    assert "no report" in run("memory", "delete", gone, code=1).stderr


def test_watch(run, server, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HUGINN_PORT", str(server.port))
    page = f"{LAMP}?color=red&size=2"
    server.site.pages[page] = article("Lamp", "Forty euros.")
    run("watch", "add", page, "--selector", "h1", "--selector", "p", "--interval", "600")
    watched = run("watch", "list")["watches"]
    assert [(w["url"], w["selectors"]) for w in watched] == [(f"{LAMP}?color=***&size=***", ["h1", "p"])]
    server.site.pages[page] = article("Lamp", "Fifty euros.")
    assert any("Fifty euros" in change for change in run("watch", "check", page)["changes"])
    server.site.pages[page] = BOT_CHECK
    assert "bot check" in run("watch", "check", page, code=1).stderr
    run("watch", "remove", page)
    assert run("watch", "list")["count"] == 0


@pytest.mark.parametrize("answer", ["[]", '["no"]', '"no"', "null", "<html>"])
def test_refusal_that_is_no_object_is_an_error(run, monkeypatch, answer):
    monkeypatch.setattr(httpx, "request", lambda *_, **__: httpx.Response(502, text=answer))
    assert "Error: HTTP 502: refused" in run("watch", "list", code=1).stderr


@pytest.mark.parametrize("created", ["2026-12-01T10:00:00", "yesterday", ""])
def test_job_without_a_usable_time_is_listed(run, tmp_path, created):
    async def store_job():
        store = JobStore(str(tmp_path / "huginn.db"))
        await store.init()
        try:
            await store.create_job("sweep", {})
            await store._db.execute("UPDATE jobs SET created_at = ?", [created])
            await store._db.commit()
        finally:
            await store.close()

    asyncio.run(store_job())
    [job] = run("jobs")["jobs"]
    assert job["age"] == "unknown"


def test_watch_without_a_server_says_so(run, monkeypatch):
    monkeypatch.setenv("HUGINN_PORT", "1")
    assert "Start it with huginn serve" in run("watch", "list", code=1).stderr


def test_jobs(run, tmp_path, monkeypatch):
    assert run("jobs") == {"jobs": [], "count": 0}

    async def add():
        store = JobStore(str(tmp_path / "huginn.db"))
        await store.init()
        await store.create_job("distill", {"urls": [LAMP]})
        await store.close()

    asyncio.run(add())
    (job,) = run("jobs")["jobs"]
    assert (job["type"], job["status"], job["age"][:5]) == ("distill", "pending", "0:00:")
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("HUGINN_DATA_DIR", str(tmp_path / "file"))
    failed = run("jobs", code=1)
    assert failed.stdout == "" and failed.stderr.startswith("Error: ") and "Traceback" not in failed.output


def test_scrape_and_screenshot(run, tmp_path, monkeypatch):
    assert "forty euros" in run("scrape", LAMP, "-F", "json")["markdown"]
    load = starsearch_scrape._fetch_page

    async def with_picture(*args, screenshot=False, **more):
        html, _, egress = await load(*args, **more)
        return html, PICTURE if screenshot else None, egress

    monkeypatch.setattr(starsearch_scrape, "_fetch_page", with_picture)
    run("screenshot", LAMP, "-o", "lamp.png", text=True)
    assert (tmp_path / "lamp.png").read_bytes() == base64.b64decode(PICTURE)


def test_templates_and_config(run):
    assert "research_paper" in run("templates", text=True).stdout
    assert run("config")["data_dir"]


def test_serve_starts_the_app_with_what_is_asked(run, monkeypatch):
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **more: started.append((app.state.config.server.port, more["host"])))
    run("serve", "--port", "7999", "--host", "127.0.0.1", text=True)
    assert started == [(7999, "127.0.0.1")]


def test_every_command_is_run_in_this_file():
    """A new command needs a test that runs it, so that none can break unseen."""

    def names(group, before=()):
        for name, command in group.commands.items():
            yield from names(command, (*before, name)) if hasattr(command, "commands") else [(*before, name)]

    tests = Path(__file__).read_text()
    unseen = [name for name in names(commands.cli) if f"run({', '.join(map(json.dumps, name))}" not in tests]
    assert unseen == []


def test_menu_shows_its_keys():
    with commands.console.capture() as shown:
        commands._menu()
    assert set(re.findall(r"\[(\w)\]", shown.get())) == set("spcebrmgdvtMWjohq")


def test_doctor_checks_the_model_too(run, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    assert "openai at https://api.openai.com/v1" in run("doctor", text=True).output
    monkeypatch.delenv("OPENAI_API_KEY")
    assert "needs the OPENAI_API_KEY" in run("doctor", text=True).output


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_offers_the_commands(run, shell):
    script = run("completion", "--shell", shell, text=True).output
    assert f"_HUGINN_COMPLETE={shell}_complete" in script
    if shutil.which(shell):
        assert subprocess.run([shell, "-n"], input=script, text=True).returncode == 0
    env = {"_HUGINN_COMPLETE": "bash_complete", "COMP_WORDS": "huginn res", "COMP_CWORD": "1"}
    offered = CliRunner().invoke(commands.cli, [], env=env, prog_name="huginn").output
    assert "research" in offered


def test_without_a_command_and_a_terminal_it_shows_the_help(run):
    assert "Commands:" in run(text=True).output


@pytest.mark.parametrize(
    ("typed", "asks", "shown"),
    [
        ("m", [HOME, "", "10", ""], LAMP),
        ("map", [HOME, "", "10", ""], LAMP),
        ("g", [HOME, "10", "1", "n", ""], '"edges"'),
        ("M", ["reports"], '"reports"'),
        ("memory", ["reports"], '"reports"'),
        ("t", [], "research_paper"),
        ("o", [], "data_dir"),
        ("W", ["list"], "Goodbye"),
        ("e", [LAMP, "product", ""], "40 EUR"),
    ],
)
def test_menu(run, monkeypatch, typed, asks, shown):
    """After each command the menu comes back, until quit."""
    monkeypatch.setenv("HUGINN_PORT", "1")
    typing = iter([typed, *asks, "q"])
    monkeypatch.setattr(commands.console, "input", lambda *_, **__: next(typing))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    result = CliRunner().invoke(_menu_command)
    assert result.exit_code == 0, result.output
    assert shown in result.output and "Goodbye" in result.output
    assert next(typing, None) is None


@commands.click.command()
def _menu_command():
    commands._interactive_mode()
