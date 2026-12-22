"""A click of one request is done once, whatever fails around it. The site counts its orders."""

import asyncio
import json

import pytest
from aiohttp import web
from httpx import ASGITransport, AsyncClient

from huginn import cache, circuit_breaker, starsearch_scrape
from huginn.api import create_app
from huginn.browser import BrowserManager
from huginn.config import HuginnConfig
from huginn.errors import HuginnRuntimeError
from huginn.job_store import JobStore
from huginn.state import get_state, reset_state
from tests.stand_in_site import like
from tests.test_starsearch_scrape import egress

pytestmark = pytest.mark.integration
ORDER = [{"type": "wait", "amount": 1}, {"type": "click", "selector": "#order"}, {"type": "wait", "amount": 300}]
SHOP = """<title>Shop</title><main><p>A lamp for ten euros</p><button id=order>Order</button></main>
<script>order.onclick = () => { const asked = new XMLHttpRequest(); asked.open('POST', '/order', %s); asked.send(); }</script>"""


class Shop:
    """The site, and a StarSearch that visits it. *fails* names the moment at which a browser fails, each time or *once*."""

    def __init__(self):
        self.orders, self.visits, self.fails, self.once = 0, 0, None, False
        self.closing = asyncio.Event()

    def fail_now(self, moment):
        if self.fails != moment:
            return False
        if self.once:
            self.fails = None
        return True

    async def page(self, request):
        waits_for_its_answer = "false" if self.fails == "during" else "true"
        return web.Response(text=SHOP % waits_for_its_answer, content_type="text/html")

    async def order(self, request):
        self.orders += 1
        if self.fails == "during":
            await self.closing.wait()
        return web.Response(text="Thank you")

    async def starsearch(self, reader, writer):
        while line := await reader.readline():
            answer = self.answer(json.loads(line))
            if answer is None:
                break  # The connection is lost.
            writer.write(json.dumps({"sid": "s", **answer}).encode() + b"\n")
        writer.close()

    def answer(self, asked):
        name, result = asked.get("cmd"), {}
        if name is None:
            return {"starsearch": "1.0", "compatible": True}
        if name == "new_session":
            result = {"egress": egress()}
        elif name == "navigate":
            self.visits += 1
            if self.fail_now("before"):
                return {"ok": False, "error": "NavigationFailed: net::ERR_CONNECTION_RESET"}
        elif name == "status":
            result = {"features": ["press_key"]}
        elif name in ("click", "press_key"):
            if self.fail_now("no element"):
                return {"ok": False, "error": "ElementNotFound"}
            self.orders += 1
            if self.fail_now("during"):
                return None
        elif name == "get_content":
            if self.fail_now("after"):
                return {"ok": False, "error": "GetContentFailed"}
            result = {"html": SHOP % "true"}
        return {"ok": True, "result": result}


@pytest.fixture
async def shop():
    shop = Shop()
    app = web.Application()
    app.router.add_get("/", shop.page)
    app.router.add_post("/order", shop.order)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    shop.url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
    server = await asyncio.start_server(shop.starsearch, "127.0.0.1", 0)
    shop.daemon = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    yield shop
    shop.closing.set()
    server.close()
    await runner.cleanup()


@pytest.fixture
async def browser():
    manager = BrowserManager()
    manager.allow_private_network = True  # The shop is on this machine.
    try:
        await manager.start()
    except HuginnRuntimeError as missing:
        if "has no Chromium here" not in str(missing):
            raise
        pytest.skip(str(missing))
    yield manager
    await manager.stop()


@pytest.fixture
async def ask(shop, browser, monkeypatch, tmp_path):
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", shop.daemon)
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    await cache.invalidate_cache()
    reset_state()
    config = HuginnConfig()
    get_state().config, get_state().browser = config, browser
    get_state().job_store = JobStore(str(tmp_path / "jobs.db"))
    await get_state().job_store.init()
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://127.0.0.1") as client:

        async def ask(path, **body):
            return (await client.post(path, json=body, timeout=60)).json()

        yield ask
    await get_state().job_store.close()  # Or its thread keeps the test run from ending.
    reset_state()


def _is_told_not_to_repeat(answer):
    assert answer["retryable"] is False
    assert "may have been done" in answer["error"]
    assert "a repeat can do them twice" in answer["error"]


@pytest.mark.parametrize("mode", ["auto", "starsearch"])
@pytest.mark.parametrize("moment", ["during", "after"])
@pytest.mark.parametrize("act", [{"type": "click"}, {"type": "press", "key": "Enter"}], ids=["click", "press"])
async def test_starsearch_that_fails_from_the_click_on_is_the_only_try(ask, shop, mode, moment, act):
    shop.fails = moment
    actions = [ORDER[0], {**act, "selector": "#order"}, ORDER[2]]
    answer = await ask("/v1/scrape", url=shop.url, actions=actions, render_mode=mode)
    assert (answer["success"], shop.orders, shop.visits) == (False, 1, 1)
    _is_told_not_to_repeat(answer)


@pytest.mark.parametrize("moment", ["before", "no element"])
async def test_starsearch_that_fails_before_the_click_tries_again(ask, shop, moment):
    shop.fails, shop.once = moment, True
    answer = await ask("/v1/scrape", url=shop.url, actions=ORDER, render_mode="starsearch")
    assert (answer["success"], shop.orders, shop.visits) == (True, 1, 2), answer
    assert answer["retryable"] is None


@pytest.mark.parametrize("moment", ["before", "no element"])
async def test_playwright_stands_in_when_starsearch_failed_before_the_click(ask, shop, moment):
    shop.fails = moment
    answer = await ask("/v1/scrape", url=shop.url, actions=ORDER, max_retries=0)
    assert (answer["success"], shop.orders) == (True, 1), answer


async def test_failure_before_any_click_may_be_repeated(ask, shop):
    shop.fails = "before"
    answer = await ask("/v1/scrape", url=shop.url, actions=ORDER, render_mode="starsearch", max_retries=0)
    assert (answer["success"], shop.orders, answer["retryable"]) == (False, 0, None)
    assert "may have been done" not in answer["error"]


@pytest.mark.parametrize("moment", ["before", "during", "after"])
async def test_playwright_clicks_once(ask, shop, browser, monkeypatch, moment):
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP")
    shop.fails = moment
    opened, new_page = [], browser.new_page

    async def new_page_once_it_works(*args, **options):
        opened.append(args)
        if moment == "before" and len(opened) == 1:
            raise ConnectionError("The browser is gone")
        return await new_page(*args, **options)

    async def lost(page):
        raise ConnectionError("The browser is gone")

    monkeypatch.setattr(browser, "new_page", new_page_once_it_works)
    if moment == "after":
        monkeypatch.setattr(browser, "extract_content", lost)
    answer = await ask("/v1/scrape", url=shop.url, actions=ORDER, timeout=4000)
    assert (answer["success"], shop.orders) == (moment == "before", 1), answer
    if moment != "before":
        assert len(opened) == 1
        _is_told_not_to_repeat(answer)


async def test_search_and_crawl_click_once_on_a_page_and_say_so(ask, shop, monkeypatch):
    async def search():
        return [{"title": "Shop", "link": shop.url, "snippet": "A lamp for ten euros"}]

    monkeypatch.setattr(starsearch_scrape, "search_web", like(starsearch_scrape.search_web, search))
    shop.fails = "after"
    answer = await ask("/v1/search", query="lamp for ten euros", limit=1, scrape_options={"actions": ORDER})
    assert shop.orders == 1
    _is_told_not_to_repeat(answer["data"][0]["metadata"])

    async with asyncio.timeout(20):
        job = await ask("/v1/crawl", url=shop.url, limit=1, ignore_robots=True, scrape_options={"actions": ORDER})
        while (ended := await get_state().job_store.get_job(job["id"]))["status"] in ("pending", "running"):
            await asyncio.sleep(0.05)
    assert shop.orders == 2
    assert "may have been done" in ended["error"]
