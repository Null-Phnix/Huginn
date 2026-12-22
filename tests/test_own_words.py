"""No answer of the API, and no log, repeats the text of an error that Huginn did not write."""

import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import huginn
from huginn import starsearch_scrape, tasks
from huginn.api import create_app
from huginn.browser import BrowserManager, WaitStrategy
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import HuginnConfig, read_secret_file
from huginn.crawler import Crawler
from huginn.errors import HuginnRuntimeError, HuginnValueError, StarSearchError
from huginn.llm import ask_model
from huginn.models import FlockRequest
from huginn.proxy import ProxyEndpoint, StaticProxyProvider
from huginn.scheduler import Scheduler
from huginn.scraper import Scraper, UnsupportedRenderModeError
from huginn.searcher import Searcher
from huginn.security import validate_public_url
from huginn.session_downloads import PieceError, checked_began, checked_downloads, checked_piece
from huginn.state import get_state, reset_state
from huginn.web_address import own_words

EGRESS = {
    "gateway_enforced": True, "mode": "direct", "upstream_scheme": None, "upstream_identity": None, "resolution": "local_frozen",
}
SECRET = "failed at https://files.example/a?token=Secret"
PAGE = "https://shop.example/w?token=Secret"


@pytest.fixture(autouse=True)
def clean_log(caplog):
    """The server logs at INFO. A traceback counts too."""
    caplog.set_level(logging.INFO)
    yield
    assert "Secret" not in "\n".join(map(logging.Formatter().format, caplog.get_records("call")))


class UnprintableError(Exception):
    def __str__(self):
        raise ValueError(SECRET)


@pytest.fixture(params=["library", "daemon", "unprintable"])
def failure(request):
    return {
        "library": RuntimeError(SECRET),
        "daemon": StarSearchError("navigate", "NavigationFailed", SECRET),
        "unprintable": UnprintableError(),
    }[request.param]


@pytest.fixture
async def client():
    reset_state()
    get_state().browser = MagicMock()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1") as client:
        yield client
    reset_state()


def _clean(error):
    assert error and "Secret" not in error and "files.example" not in error
    return error


async def test_scrape_and_batch(client, monkeypatch, failure):
    monkeypatch.setattr("huginn.scraper.Scraper.scrape", AsyncMock(side_effect=failure))
    one = (await client.post("/v1/scrape", json={"url": PAGE})).json()
    many = (await client.post("/v1/flock", json={"urls": [PAGE]})).json()
    assert _clean(one["error"]).endswith(" at shop.example")
    assert _clean(many["data"][0]["error"]).endswith(" at shop.example")


async def test_failure_that_the_scraper_returns(client, monkeypatch, failure):
    """The Playwright path gives its errors back as a result."""
    from huginn.scraper import Scraper

    browser = MagicMock(backend="playwright", allow_private_network=True, last_status_code=0)
    browser.new_context = AsyncMock(side_effect=failure)
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    data = await Scraper(browser).scrape(PAGE, max_retries=0, render_mode="full")
    assert _clean(data.metadata["error"]).endswith(" at shop.example")


async def test_search_and_the_evidence_made_from_it(client, monkeypatch, failure):
    monkeypatch.setattr(Searcher, "search", AsyncMock(side_effect=failure))
    _clean((await client.post("/v1/search", json={"query": "cats"})).json()["error"])
    monkeypatch.setattr("huginn.routers.evidence._may_go_around_the_browser", lambda config: False)
    _clean((await client.post("/v1/evidence", json={"query": "do cats purr"})).json()["error"])


async def test_attempt_of_an_engine(failure):
    _clean(Searcher._classify_engine_error(failure).message)


@pytest.mark.parametrize(("path", "method"), [("/v1/map", "chart_site"), ("/v1/graph", "map_site_graph")])
async def test_map_and_graph(client, monkeypatch, failure, path, method):
    monkeypatch.setattr(f"huginn.mapper.Mapper.{method}", AsyncMock(side_effect=failure))
    _clean((await client.post(path, json={"url": PAGE})).json()["error"])


async def test_watch(client, failure):
    get_state().watcher = MagicMock(check=AsyncMock(side_effect=failure))
    _clean((await client.post("/v1/watch", json={"url": PAGE})).json()["error"])


async def test_session_routes(client, monkeypatch, failure):
    monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", AsyncMock(side_effect=failure))
    _clean((await client.post("/v1/browser/sessions", json={})).json()["detail"]["message"])


async def test_health_needs_no_key_so_it_says_least(client, monkeypatch, failure):
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr("huginn.starsearch_scrape.asyncio.open_connection", AsyncMock(side_effect=failure))
    _clean((await client.get("/health")).json()["starsearch"]["error"])


async def test_job_records(client, failure):
    store = AsyncMock()
    get_state().job_store, get_state().config = store, HuginnConfig()
    store.update_job.side_effect = [failure, None]  # The first write says that the job runs.
    await tasks.run_flock("job", FlockRequest(urls=[PAGE]))
    _clean(store.update_job.await_args.kwargs["error"])


async def test_streams(client, monkeypatch, failure):
    monkeypatch.setattr("huginn.scraper.Scraper.scrape", AsyncMock(side_effect=failure))
    ask = {"urls": [PAGE], "prompt": "the price", "stream": True}
    answer = await client.post("/v1/distill", json=ask)
    assert "No content could be extracted" in answer.text and "files.example" not in answer.text
    monkeypatch.setattr("huginn.extractor.Extractor.extract", AsyncMock(side_effect=failure))
    assert "files.example" not in (await client.post("/v1/distill", json=ask)).text
    monkeypatch.setattr("huginn.tasks.Crawler.crawl", AsyncMock(side_effect=failure))
    assert "files.example" not in (await client.post("/v1/crawl", json={"url": PAGE, "stream": True})).text


async def test_schedule_that_cannot_start(failure):
    store = AsyncMock()
    scheduler = Scheduler(store)
    scheduler._start_job = AsyncMock(side_effect=failure)
    schedule = {"id": "s", "name": "n", "job_type": "sweep", "request": {}, "webhook_url": None, "cron": None, "interval_seconds": 60, "last_job_id": None}
    store.is_unfinished.return_value = False
    assert await scheduler._fire_schedule(schedule, turn="now") is False
    stored = store.update_schedule.call_args.kwargs["last_error"]
    assert stored and "files.example" not in stored


async def test_page_and_actions_of_playwright(failure):
    page = MagicMock(goto=AsyncMock(side_effect=failure), click=AsyncMock(side_effect=failure))
    manager = BrowserManager()
    assert await manager.navigate(page, PAGE) is False
    page.goto = AsyncMock(return_value=None)
    assert await manager.navigate(page, PAGE) is False
    await manager.execute_actions(page, [{"type": "click", "selector": "a"}, {"type": "select", "selector": "a", "text": "Secret"}])
    page.wait_for_selector = AsyncMock(side_effect=failure)
    await manager.smart_wait(page, WaitStrategy.SELECTOR, "#price")


def test_status_of_a_proxy():
    """The text a proxy failure leaves behind is shown by the status route."""
    provider = StaticProxyProvider([ProxyEndpoint.parse("http://proxy.example:8080")])
    provider.acquire().report_failure(own_words(RuntimeError(SECRET)))
    assert "Secret" not in str(provider.status())


def _quoted_errors(tree: ast.AST) -> list[str]:
    """Functions that pass the text of a caught error on, or that fail when it has none.

    text_of() never fails, so it may stand in a log or a decision. str() and an
    f-string fail with an error that cannot be printed, so they may stand nowhere.
    """
    found = []

    def look(node, function, names, harmless):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
            names = names | {arg.arg for arg in node.args.args if arg.annotation and "Exception" in ast.unparse(arg.annotation)}
        if isinstance(node, ast.ExceptHandler) and node.name:
            names = names | {node.name}
        if isinstance(node, ast.Call):
            called = ast.unparse(node.func)
            harmless = harmless or ".getLogger(" in called or called.startswith("logger.") or called == "proxy_failure_likely"
        harmless = harmless or isinstance(node, ast.Compare)
        if isinstance(node, ast.keyword) and node.arg == "error" and ast.unparse(node.value) in ("str(item)", "str(result)"):
            found.append(function)  # What asyncio.gather gave back in place of a result.
        quoted, safe = None, False
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("str", "text_of") and node.args:
            quoted, safe = node.args[0], harmless and ast.unparse(node.func) == "text_of"
        elif isinstance(node, ast.FormattedValue):
            quoted = node.value
        if isinstance(quoted, ast.Name) and quoted.id in names and not safe:
            found.append(function)
        for child in ast.iter_child_nodes(node):
            look(child, function, names, harmless)

    look(tree, "", frozenset(), False)
    return found


# Where the text of a caught error may go on, and why that is no answer to a caller.
_MAY_QUOTE = {
    "cli.py": "the terminal of the person who typed the command",
    "doctor.py": "the same",
    "config.py": "the start of the server, with the name of a file or a setting",
    "proxy.py": "the same",
    "pdf_reader.py": "only its own UnreadablePdfError",
    "routers/browser_sessions.py": "only errors of session_downloads.py, which Huginn writes",
}


# These read the text to decide something, and give none of it away. _command_error takes two numbers out of it.
_DECIDES = {"_command_error", "certificate_refusal", "classify_error", "_classify_engine_error", "own_words", "text_of", "daemon_category"}


def test_no_other_place_passes_the_text_of_an_error_on():
    root = Path(huginn.__file__).parent
    quoting = {
        path.relative_to(root).as_posix(): sorted(found)
        for path in root.rglob("*.py")
        if "tests" not in path.relative_to(root).parts and (found := set(_quoted_errors(ast.parse(path.read_text(encoding="utf-8")))) - _DECIDES)
    }
    assert {name: where for name, where in quoting.items() if name not in _MAY_QUOTE} == {}
    # run_command quotes one error: checked_began's, about a list of begun downloads.
    assert set(quoting["routers/browser_sessions.py"]) == {
        "read_piece",
        "list_downloads",
        "get_download",
        "run_command",
    }


def test_the_rule_sees_what_it_should():
    leak = "def f():\n try: g()\n except Exception as e:\n  logger.error(text_of(e)); h(error={})\n"
    assert _quoted_errors(ast.parse(leak.format("str(e)"))) == ["f"]
    assert _quoted_errors(ast.parse(leak.format("f'no: {e}'"))) == ["f"]
    assert _quoted_errors(ast.parse(leak.format("text_of(e)"))) == ["f"]
    assert _quoted_errors(ast.parse(leak.format("own_words(e)"))) == []
    assert _quoted_errors(ast.parse(leak.format("1").replace("text_of(e)", "f'{e}'"))) == ["f"]


# Huginn's own words do not repeat what a caller, a page or the daemon gave.


async def test_words_about_a_wrong_option_do_not_repeat_it(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    wrong = [
        Searcher(None).search("cats", engine="Secret"),
        starsearch_scrape.search_web("Secret", "cats"),
        ask_model("Cats?", provider="Secret"),
        Scraper(MagicMock(allow_private_network=True), CircuitBreaker()).scrape("http://a.example/", render_mode="Secret"),
    ]
    for call in wrong:
        with pytest.raises((HuginnValueError, HuginnRuntimeError, UnsupportedRenderModeError)) as info:
            await call
        assert "Secret" not in own_words(info.value)


def test_words_about_a_reply_of_the_daemon_do_not_repeat_it():
    download = "0f000000-0000-4000-8000-000000000001"
    good = {"id": download, "offset": 0, "size": 1, "data": "YQ==", "last": True}
    for wrong in ({"id": "Secret"}, {"offset": {"token": "Secret"}}, {"size": "Secret"}, {"last": "Secret"}, {"data": "Secret!"}):
        with pytest.raises(PieceError) as info:
            checked_piece({**good, **wrong}, download_id=download, offset=0, size=None)
        assert "Secret" not in str(info.value)
    # The list of downloads and the list of begun downloads: what a page or the daemon put in them is not repeated.
    with pytest.raises(HuginnValueError) as info:
        checked_downloads({"downloads": [{"id": "Secret", "size": 1, "complete": True}]})
    assert "Secret" not in str(info.value)
    for began in ([{"id": "Secret", "suggested_filename": "a"}], [{"id": download, "suggested_filename": {"x": "Secret"}}], "Secret"):
        with pytest.raises(HuginnValueError) as info:
            checked_began({"download": {"began": began}})
        assert "Secret" not in str(info.value)
    with pytest.raises(HuginnValueError) as info:
        starsearch_scrape.validate_egress_descriptor({"gateway_enforced": True, "mode": "Secret"}, proxy_configured=False)
    assert "Secret" not in str(info.value)


async def test_refused_download_names_the_page_without_its_query(client, monkeypatch):
    session = {"sid": "s", "daemon_instance_id": "a" * 32, "egress": EGRESS}

    async def daemon(payload, timeout=30.0):
        if payload["cmd"] == "navigate":
            raise StarSearchError("navigate", "DownloadRefused", PAGE)
        return {"ok": True, "sid": "s", "result": session}

    monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", daemon)
    status = {"configured": True, "reachable": True, "instance_id": "a" * 32}
    monkeypatch.setattr("huginn.routers.browser_sessions.daemon_status", AsyncMock(return_value=status))
    opened = (await client.post("/v1/browser/sessions", json={})).json()
    refused = await client.post(f"/v1/browser/sessions/{opened['id']}/commands", json={"command": "navigate", "url": PAGE})
    assert refused.status_code == 403
    assert "https://shop.example/w is a file download" in _clean(refused.json()["detail"]["message"])


async def test_failed_page_of_a_crawl(failure):
    crawler = Crawler(MagicMock())
    crawler.scraper = MagicMock(scrape=AsyncMock(side_effect=failure))
    result = await crawler.crawl(PAGE)
    assert _clean(result.errors[0]).startswith("https://shop.example/w: ")


async def test_whether_a_session_is_gone_is_read_from_the_kind(client, monkeypatch):
    """The detail can hold any word, also one that names another kind."""
    session = {"sid": "s", "daemon_instance_id": "a" * 32, "egress": EGRESS}

    async def daemon(payload, timeout=30.0):
        if payload["cmd"] == "close_session":
            raise StarSearchError("close_session", "AuditUnavailable", "SessionNotFound is in the log")
        return {"ok": True, "sid": "s", "result": session}

    monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", daemon)
    opened = (await client.post("/v1/browser/sessions", json={})).json()
    tracked = await client.delete(f"/v1/browser/sessions/{opened['id']}")
    unknown = await client.delete("/v1/browser/sessions/other")
    assert (tracked.status_code, unknown.status_code) == (502, 502)
    assert get_state().browser_sessions["s"]["status"] == "close_failed"


async def test_daemon_that_is_not_configured_is_a_503_and_not_quoted(client, monkeypatch):
    gone = RuntimeError(f"not configured: {SECRET}")
    monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", AsyncMock(side_effect=gone))
    response = await client.post("/v1/browser/sessions", json={})
    assert response.status_code == 503
    _clean(response.json()["detail"]["message"])


async def test_blocked_name_is_repeated_only_when_it_is_one():
    for url, said in (("http://printer.localhost/", "printer.localhost"), ("http://token=Secret x.localhost/", "not a usable name")):
        with pytest.raises(HuginnValueError) as info:
            await validate_public_url(url)
        assert str(info.value) == f"SSRF blocked hostname: {said}"


def test_secret_file_is_named_by_its_setting(tmp_path):
    with pytest.raises(HuginnRuntimeError) as info:
        read_secret_file(str(tmp_path / "Secret"), "HUGINN_TOKEN_FILE", "HUGINN_OWNER")
    assert str(info.value) == "Cannot securely open the file of HUGINN_TOKEN_FILE: FileNotFoundError"
