"""The press action in a real browser, through the scrape API.

A small stand-in for the daemon passes each command on to Chromium.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Error, async_playwright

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
    "no form": "<input name=q>",
}


@pytest.fixture
async def site():
    async def page(request):
        html = PAGES[request.query["page"]]
        return web.Response(text=f"<title>Ask</title><main><p>Start</p>{html}</main>", content_type="text/html")

    async def found(request):
        await asyncio.sleep(0.3)  # An answer that takes a moment.
        return web.Response(text=f"<title>Found</title><main><p>Found {request.query_string}</p></main>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/page", page)
    app.router.add_get("/found", found)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    yield f"http://127.0.0.1:{runner.addresses[0][1]}/page"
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
async def scrape(chromium, monkeypatch):
    async def carry_out(page, asked):
        name = asked.get("cmd")
        if name == "new_session":
            return {"egress": egress()}
        if name == "navigate":
            answer = await page.goto(asked["url"])
            return {"url": page.url, "status": answer.status}
        if name == "evaluate":
            return {"value": await page.evaluate(asked["script"])}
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

        async def run(url, key="Enter"):
            press = {"type": "press", "selector": "[name=q]", "key": key}
            return (await client.post("/v1/scrape", json={"url": url, "actions": [press]}, timeout=60)).json()

        yield run
    server.close()
    reset_state()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("page", "text"),
    [
        ("button", "Found q=fish&go=yes"),
        ("two fields", "Found q=fish&size=big&go=yes"),
        ("no button", "Found q=fish"),
        ("script answers", "Script saw Enter"),
        ("script sends", "Script sent it"),
    ],
)
async def test_enter_does_what_it_does_for_a_visitor(scrape, site, page, text):
    answer = await scrape(f"{site}?page={page}")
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
    ],
)
async def test_key_that_did_nothing_is_said(scrape, site, page, key, warning):
    answer = await scrape(f"{site}?page={page}", key)
    assert "Start" in answer["data"]["markdown"]
    assert any(warning in line for line in answer["warnings"]), answer["warnings"]
