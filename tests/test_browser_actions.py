"""Actions and waits in a real browser, through the scrape API.

A small stand-in for the daemon passes each command on to Chromium.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Error, TimeoutError, async_playwright

from huginn import cache, circuit_breaker
from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.state import get_state, reset_state
from tests.test_starsearch_scrape import egress

BUTTON = "<form action='/found'><input name=q value=fish>{}<button name=go value=yes>Go</button></form>"
PAGES = {
    "button": BUTTON.format(""),
    "two fields": BUTTON.format("<input name=size value=big>"),
    "no button": "<form action='/found'><input name=q value=fish></form>",
    "two fields and no button": "<form action='/found'><input name=q value=fish><input name=size></form>",
    "button switched off": BUTTON.format("").replace("<button", "<button disabled"),
    "empty field": BUTTON.format("<input name=must required>"),
    "script answers": "<form><input name=q value=fish onkeydown=\"if (event.keyCode === 13) "
    "{ event.preventDefault(); document.querySelector('p').textContent = 'Script saw ' + event.key }\"></form>",
    "script sends": BUTTON.format("").replace(
        "<form", "<form onsubmit=\"event.preventDefault(); document.querySelector('p').textContent = 'Script sent it'\""
    ),
    "script stops the event": BUTTON.format("").replace("<form", "<form onsubmit='event.stopPropagation()'"),
    "script sends it by itself": BUTTON.format("").replace("<form", "<form onsubmit='event.preventDefault(); this.submit()'"),
    "script stops the event and the answer opens elsewhere": BUTTON.format("").replace(
        "<form", "<form target=_blank onsubmit='event.stopPropagation()'"
    ),
    "script goes on": "<input name=q onkeydown=\"location.href = '/found?by=script'\">",
    "field with a name of the form's own": "<form action='/found'><input name=q value=fish><input type=hidden name=elements></form>",
    "no form": "<input name=q>",
}


def press(key):
    return {"type": "press", "selector": "[name=q]", "key": key}


@pytest.fixture
async def site():
    visits = []

    async def page(request):
        visits.append(request.query_string)
        if request.query["page"] == "slow":
            await ended.wait()
        html = PAGES[request.query["page"]]
        return web.Response(text=f"<title>Ask</title><main><p>Start</p>{html}</main>", content_type="text/html")

    async def found(request):
        await asyncio.sleep(1)  # An answer that takes a moment.
        return web.Response(text=f"<title>Found</title><main><p>Found {request.query_string}</p></main>", content_type="text/html")

    ended = asyncio.Event()
    app = web.Application()
    app.router.add_get("/page", page)
    app.router.add_get("/found", found)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{runner.addresses[0][1]}/page", visits=visits)
    ended.set()
    await runner.cleanup()


@pytest.fixture
async def chromium():
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch()
        except Error as missing:
            pytest.skip(f"no Chromium here: {str(missing).splitlines()[0]}")
        yield browser
        await browser.close()


@pytest.fixture
def features():
    """What the daemon can do beyond the oldest one."""
    return []


@pytest.fixture
async def scrape(chromium, monkeypatch, features):
    async def carry_out(page, asked):
        name = asked.get("cmd")
        if name == "new_session":
            return {"egress": egress()}
        if name == "navigate":
            answer = await page.goto(asked["url"], timeout=asked["timeout_s"] * 1000)
            return {"url": page.url, "status": answer.status}
        if name == "status":
            return {"features": run.features}
        if name == "press_key":
            await page.focus(asked["selector"])
            await page.keyboard.press(asked["key"])
        if name == "evaluate":
            return {"value": await page.evaluate(asked["script"])}
        if name == "wait_for":
            # The daemon looks again and again, also for a selector that is no CSS.
            valid = await page.evaluate("(s) => { try { document.querySelector(s); return true } catch { return false } }", asked["selector"])
            await page.wait_for_selector(asked["selector"] if valid else "never", timeout=asked["timeout_s"] * 1000)
        if name == "get_content":
            return {"html": await page.content(), "url": page.url}
        return {}

    async def serve(reader, writer):
        page = await chromium.new_page()
        while line := await reader.readline():
            asked = json.loads(line)
            if "cmd" not in asked:
                answer = {"starsearch": "1.0", "compatible": True}
            else:
                try:
                    answer = {"ok": True, "sid": "s", "result": await carry_out(page, asked)}
                except TimeoutError:
                    kind = {"navigate": "NavigationTimeout"}.get(asked["cmd"], "WaitForTimeout")
                    answer = {"ok": False, "sid": "s", "error": kind}
                except Error as error:
                    answer = {"ok": False, "sid": "s", "error": f"EvaluateFailed: {error}"}
            writer.write(json.dumps(answer).encode() + b"\n")
        await page.close()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    reset_state()
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", f"127.0.0.1:{server.sockets[0].getsockname()[1]}")
    await cache.invalidate_cache()
    config = HuginnConfig()
    get_state().config = config
    get_state().browser = SimpleNamespace(backend="starsearch", allow_playwright_fallback=False, allow_private_network=True)
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://127.0.0.1") as client:

        async def run(url, **options):
            return (await client.post("/v1/scrape", json={"url": url, **options}, timeout=60)).json()

        run.features = []  # A daemon from before press_key.
        yield run
    server.close()
    reset_state()


@pytest.mark.integration
@pytest.mark.parametrize("features", [[], ["press_key"]], ids=["events", "real key"])
@pytest.mark.parametrize(
    ("page", "text"),
    [
        ("button", "Found q=fish&go=yes"),
        ("two fields", "Found q=fish&size=big&go=yes"),
        ("no button", "Found q=fish"),
        ("script answers", "Script saw Enter"),
        ("script sends", "Script sent it"),
        ("script stops the event", "Found q=fish&go=yes"),
        ("script sends it by itself", "Found q=fish"),
        ("script goes on", "Found by=script"),
        ("field with a name of the form's own", "Found q=fish&elements="),
    ],
)
@pytest.mark.parametrize("features", [[], ["press_key"]], ids=["older daemon", "real key"])
async def test_enter_does_what_it_does_for_a_visitor(scrape, site, page, text, features):
    scrape.features = features
    answer = await scrape(f"{site.url}?page={page}", actions=[press("Enter")])
    assert answer["success"], answer
    assert text in answer["data"]["markdown"]
    assert not answer["warnings"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("page", "key", "warning"),
    [
        ("two fields and no button", "Enter", "did not send the form"),
        ("button switched off", "Enter", "did not send the form"),
        ("empty field", "Enter", "did not send the form"),
        ("no form", "Enter", "did nothing with the key"),
        ("no form", "Tab", "did nothing with the key"),
        ("script stops the event and the answer opens elsewhere", "Enter", "no new page had opened"),
    ],
)
async def test_key_that_did_nothing_is_said(scrape, site, page, key, warning):
    answer = await scrape(f"{site.url}?page={page}", actions=[press(key)])
    assert "Start" in answer["data"]["markdown"]
    assert any(warning in line for line in answer["warnings"]), answer["warnings"]


@pytest.mark.integration
@pytest.mark.parametrize("page", ["two fields and no button", "button switched off", "empty field"])
async def test_form_that_a_real_enter_cannot_send_is_said(scrape, site, page):
    scrape.features = ["press_key"]
    answer = await scrape(f"{site.url}?page={page}", actions=[press("Enter")])
    assert "Start" in answer["data"]["markdown"]
    assert any("did not send the form" in line for line in answer["warnings"]), answer["warnings"]


@pytest.mark.integration
async def test_real_key_does_what_the_key_does(scrape, site):
    scrape.features = ["press_key"]
    answer = await scrape(f"{site.url}?page=no button", actions=[press("ArrowRight"), press("Backspace"), press("Enter")])
    assert "Found q=ish" in answer["data"]["markdown"]


@pytest.mark.integration
@pytest.mark.parametrize("state", ["load", "domcontentloaded", "networkidle"])
async def test_load_state_is_no_selector(scrape, site, state):
    answer = await scrape(f"{site.url}?page=button", wait_for=state)
    assert "Start" in answer["data"]["markdown"]
    assert len(site.visits) == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    "options",
    [
        {"wait_for": "div[["},
        {"actions": [{"type": "wait_for_selector", "selector": "div[["}]},
        {"actions": [{**press("Enter"), "selector": "div[["}]},
    ],
    ids=["wait_for", "wait_for_selector", "press"],
)
async def test_invalid_selector_costs_one_visit_and_no_blame(scrape, site, options):
    answer = await scrape(f"{site.url}?page=button", timeout=20_000, **options)
    assert answer["error_code"] == "bad_request"
    assert "is not a valid CSS selector" in answer["error"]
    assert len(site.visits) == 1
    assert (await blame())["consecutive_failures"] == 0


@pytest.mark.integration
async def test_selector_that_only_the_browser_knows_is_used(scrape, site):
    answer = await scrape(f"{site.url}?page=button", wait_for="input:user-valid, p:not(:popover-open)", timeout=20_000)
    assert "Start" in answer["data"]["markdown"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("page", "options", "timeout", "failures"),
    # The second one must have opened its page before the time is over, also on a busy machine.
    [("slow", {}, 1000, 1), ("button", {"wait_for": "#never"}, 8000, 0)],
    ids=["page", "element"],
)
async def test_timeout_is_called_one(scrape, site, page, options, timeout, failures):
    answer = await scrape(f"{site.url}?page={page}", timeout=timeout, max_retries=0, **options)
    assert (answer["success"], answer["error_code"]) == (False, "timeout")
    # A page without the element is no fault of its host.
    assert (await blame())["consecutive_failures"] == failures


async def blame():
    [host] = (await circuit_breaker.get_circuit_breaker().get_stats()).values()
    return host
