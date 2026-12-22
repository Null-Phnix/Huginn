"""What a request to the Playwright browser asks of a page, seen from the sites: headers and waiting."""

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web

from huginn.browser import BrowserManager
from huginn.circuit_breaker import CircuitBreaker
from huginn.errors import HuginnRuntimeError
from huginn.scraper import Scraper

pytestmark = pytest.mark.integration
NAME = web.AppKey("name", str)
SECRET = {"X-Api-Key": "secret", "Accept-Language": "nl"}


@pytest.fixture
async def sites(monkeypatch):
    """The site that the caller names, and another one that its pages load from."""
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    asked, runners, release = {}, [], asyncio.Event()

    async def answer(request):
        name = request.app[NAME]
        asked[f"{name}{request.path}"] = request.headers
        if request.path == "/away":
            raise web.HTTPFound(f"{sites.other}/landed")
        if request.path == "/closed":
            text = "<main><p>Members only</p></main>"
            return web.Response(status=401, headers={"WWW-Authenticate": "Basic"}, text=text, content_type="text/html")
        if request.path == "/late.png":
            await release.wait()
        if request.path == "/late":
            text = "<main><p id=p>Early</p></main><img src=/late.png onerror=\"p.textContent = 'Loaded'\">"
        elif request.path == "/mixed":
            text = (
                f"<main><p>Mixed</p></main><img src=/own.png><img src=/away><img src={sites.other}/picture.png>"
                f"<iframe src={sites.other}/frame></iframe><script>fetch('/own.json'); "
                f"fetch('{sites.other}/data.json', {{mode: 'no-cors'}})</script>"
            )
        else:
            text = "<main><p>Something</p></main>"
        return web.Response(text=text, content_type="text/html")

    async def serve(name):
        app = web.Application()
        app[NAME] = name
        app.router.add_route("*", "/{path:.*}", answer)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        runners.append(runner)
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    sites = SimpleNamespace(asked=asked, release=release)
    sites.named, sites.other = await serve("named"), await serve("other")
    yield sites
    release.set()
    for runner in runners:
        await runner.cleanup()


@pytest.fixture
async def read():
    manager = BrowserManager()
    manager.allow_private_network = True  # The sites are on this machine.
    try:
        await manager.start()
    except HuginnRuntimeError as missing:
        if "has no Chromium here" not in str(missing):
            raise
        pytest.skip(str(missing))

    async def run(url, **options):
        options = {"render_mode": "full", "max_retries": 0, **options}
        return await Scraper(manager, CircuitBreaker()).scrape(url, **options)

    yield run
    await manager.stop()


@pytest.mark.parametrize("block_ads", [False, True])
async def test_headers_go_only_to_the_site_that_the_caller_named(sites, read, block_ads):
    page = await read(
        f"{sites.named}/mixed", headers=SECRET, cookies={"session": "one"}, wait_for=700, block_ads=block_ads
    )
    assert "Mixed" in page.markdown
    for path in ("mixed", "own.png", "own.json", "away"):
        headers = sites.asked[f"named/{path}"]
        assert headers.getall("X-Api-Key") == ["secret"], path
        assert headers.getall("Accept-Language") == ["nl"], path
        assert "session=one" in headers["Cookie"], path
    for path in ("picture.png", "frame", "data.json", "landed"):
        assert "X-Api-Key" not in sites.asked[f"other/{path}"], path


async def test_redirect_of_the_page_to_another_site_leaves_the_headers_behind(sites, read):
    page = await read(f"{sites.named}/away", headers=SECRET)
    assert page.metadata["url"] == f"{sites.other}/landed"
    assert sites.asked["named/away"]["X-Api-Key"] == "secret"
    assert "X-Api-Key" not in sites.asked["other/landed"]


async def test_page_that_asks_for_a_login_is_still_an_http_error(sites, read):
    page = await read(f"{sites.named}/closed", headers=SECRET)
    assert page.metadata["status_code"] == 401


async def test_wait_for_load_waits_until_everything_is_loaded(sites, read):
    reading = asyncio.create_task(read(f"{sites.named}/late", wait_for="load", timeout=20000))
    while "named/late.png" not in sites.asked:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.5)
    sites.release.set()
    assert "Loaded" in (await asyncio.wait_for(reading, 10)).markdown
