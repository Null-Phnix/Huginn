"""No answer of the API repeats the text of an error that Huginn did not write."""

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import huginn
from huginn import starsearch_scrape, tasks
from huginn.api import create_app
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import HuginnConfig
from huginn.crawler import Crawler
from huginn.errors import HuginnRuntimeError, HuginnValueError, StarSearchError
from huginn.extractor import Extractor
from huginn.models import FlockRequest
from huginn.proxy import ProxyEndpoint, StaticProxyProvider
from huginn.research import ResearchAgent
from huginn.scraper import Scraper, UnsupportedRenderModeError
from huginn.searcher import Searcher
from huginn.session_downloads import PieceError, checked_piece
from huginn.state import get_state, reset_state
from huginn.web_address import own_words

EGRESS = {
    "gateway_enforced": True, "mode": "direct", "upstream_scheme": None, "upstream_identity": None, "resolution": "local_frozen",
}
SECRET = "failed at https://files.example/a?token=Secret"
PAGE = "https://shop.example/w?token=Secret"


@pytest.fixture(params=["library", "daemon"])
def failure(request):
    return RuntimeError(SECRET) if request.param == "library" else StarSearchError("navigate", "NavigationFailed", SECRET)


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


async def test_research_report(failure):
    agent = ResearchAgent.__new__(ResearchAgent)  # Only the last step is wanted here.
    agent.extractor = MagicMock(_call_llm=AsyncMock(side_effect=failure))
    page = MagicMock(relevance=1, title="Cats", url="https://a.example/", summary="Cats purr.")
    said = await agent._synthesize("cats", MagicMock(sources=[page], contradictions=[]), passes=1)
    assert _clean(said).startswith("Synthesis failed: ")


def test_status_of_a_proxy():
    """The text a proxy failure leaves behind is shown by the status route."""
    provider = StaticProxyProvider([ProxyEndpoint.parse("http://proxy.example:8080")])
    provider.acquire().report_failure(own_words(RuntimeError(SECRET)))
    assert "Secret" not in str(provider.status())


def _quoted_errors(tree: ast.AST) -> list[str]:
    """Functions that put the text of a caught error into something other than a log or a decision."""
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
        quoted = None
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("str", "text_of") and node.args:
            quoted = node.args[0]
        elif isinstance(node, ast.FormattedValue):
            quoted = node.value
        if isinstance(quoted, ast.Name) and quoted.id in names and not harmless:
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
    "routers/evidence.py": "only OfficialSourceError and NothingToSearchError, which Huginn writes",
    "routers/browser_sessions.py": "only errors of session_downloads.py, which Huginn writes",
}


# These read the text to decide something, and give none of it away.
_DECIDES = {"classify_error", "_classify_engine_error", "own_words", "text_of", "daemon_category"}


def test_no_other_place_passes_the_text_of_an_error_on():
    root = Path(huginn.__file__).parent
    quoting = {
        str(path.relative_to(root)): sorted(found)
        for path in root.rglob("*.py")
        if "tests" not in path.relative_to(root).parts and (found := set(_quoted_errors(ast.parse(path.read_text()))) - _DECIDES)
    }
    assert {name: where for name, where in quoting.items() if name not in _MAY_QUOTE} == {}
    assert set(quoting["routers/evidence.py"]) == {"evidence"}
    assert set(quoting["routers/browser_sessions.py"]) == {"read_piece", "list_downloads", "get_download"}


def test_the_rule_sees_what_it_should():
    leak = "def f():\n try: g()\n except Exception as e:\n  logger.error(str(e)); h(error={})\n"
    assert _quoted_errors(ast.parse(leak.format("str(e)"))) == ["f"]
    assert _quoted_errors(ast.parse(leak.format("f'no: {e}'"))) == ["f"]
    assert _quoted_errors(ast.parse(leak.format("own_words(e)"))) == []


# Huginn's own words do not repeat what a caller, a page or the daemon gave.


async def test_words_about_a_wrong_option_do_not_repeat_it(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    wrong = [
        Searcher(None).search("cats", engine="Secret"),
        starsearch_scrape.search_web("Secret", "cats"),
        Extractor(browser=None, llm_provider="Secret")._call_openai_compatible([], None, False),
        Scraper(MagicMock(allow_private_network=True), CircuitBreaker()).scrape("http://a.example/", render_mode="Secret"),
    ]
    for call in wrong:
        with pytest.raises((HuginnValueError, HuginnRuntimeError, UnsupportedRenderModeError)) as info:
            await call
        assert "Secret" not in own_words(info.value)


def test_words_about_a_reply_of_the_daemon_do_not_repeat_it():
    good = {"name": "f", "offset": 0, "size": 1, "data": "YQ==", "last": True, "complete": True}
    for wrong in ({"name": "Secret"}, {"offset": {"token": "Secret"}}, {"complete": "Secret"}, {"last": "Secret"}, {"data": "Secret!"}):
        with pytest.raises(PieceError) as info:
            checked_piece({**good, **wrong}, name="f", offset=0, size=None)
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
