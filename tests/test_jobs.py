"""Jobs from the HTTP API to what they do: crawls, batches, webhooks, schedules, cancels and restarts.

The service runs whole. Only the browser is replaced, by the pages in `site`,
and webhooks go to a real receiver on this machine.
"""

import asyncio
import datetime as real_time
import functools
import json
import signal
import socket
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import uvicorn
from aiohttp import web
from aiohttp.test_utils import TestServer

from huginn import api, batch, scheduler, webhook
from huginn import cli as commands
from huginn.api import create_app
from huginn.circuit_breaker import get_circuit_breaker
from huginn.config import HuginnConfig
from huginn.crawler import Crawler, RobotsChecker
from huginn.models import ScrapeData
from huginn.proxy import ProxyEndpoint, StaticProxyProvider
from huginn.scheduler import Scheduler
from huginn.scraper import Scraper
from huginn.state import get_state, reset_state
from tests.waiting import soon

HOME = "https://site.example/"
OVER = ("completed", "failed", "cancelled")
real_scrape, real_fetch_rules = Scraper.scrape, RobotsChecker.fetch_rules
real_sleep = asyncio.sleep


async def turns_of_the_loop(count):
    for _ in range(count):
        await real_sleep(0)


class Site:
    """The pages the fake browser finds.

    While the gate is closed, each page after the first `free` ones takes for ever.
    """

    def __init__(self):
        self.links: dict[str, list[str]] = {}
        self.answers: dict[str, dict] = {}  # Metadata, for a page that is not a plain 200.
        self.texts: dict[str, str] = {}
        self.read: list[str] = []
        self.more: dict = {}  # What each page has besides.
        self.options: dict = {}  # What the last page was asked for with.
        self.open_at_close: list[int] = []  # How many pages were open when a scraper was closed.
        self.free = 0
        self.gate = asyncio.Event()
        self.gate.set()
        self.started = asyncio.Event()
        self.idle = asyncio.Event()
        self._open = 0

    def link_home_to(self, count):
        self.links[HOME] = [f"{HOME}{n}" for n in range(count)]

    async def scrape(self, scraper, url, **options):
        if url not in self.links and not url.startswith(HOME):
            return await real_scrape(scraper, url=url, **options)
        self.read.append(url)
        place = len(self.read)
        self.options = options
        self._open += 1
        self.idle.clear()
        try:
            if len(self.read) > self.free:
                self.started.set()
                await self.gate.wait()
            await turns_of_the_loop(20)  # Long enough for other pages to be opened in the meantime.
        except asyncio.CancelledError:
            await turns_of_the_loop(20 * place)  # A browser takes a moment to close a page.
            self._page_closed()
            raise
        self._page_closed()
        metadata = {"url": url, "status_code": 200, **self.answers.get(url, {})}
        if metadata["status_code"] >= 400:
            return ScrapeData(metadata=metadata)
        return ScrapeData(markdown=self.texts.get(url, f"The page {url}"), links=self.links.get(url, []), metadata=metadata, **self.more)

    def _page_closed(self):
        self._open -= 1
        if not self._open:
            self.idle.set()


@pytest.fixture
async def site(monkeypatch):
    pages = Site()

    async def scrape(scraper, url, **options):
        return await pages.scrape(scraper, url, **options)

    async def close(scraper):
        pages.open_at_close.append(pages._open)

    async def no_robots(checker):
        checker.rules = {"disallow": [], "allow": []}

    monkeypatch.setattr(Scraper, "scrape", scrape)
    monkeypatch.setattr(Scraper, "close", close)
    monkeypatch.setattr(RobotsChecker, "fetch_rules", no_robots)
    return pages


@pytest.fixture
def config(tmp_path, monkeypatch):
    # A port where nothing answers: no test may reach a running browser service.
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    config = HuginnConfig(data_dir=str(tmp_path), db_path=str(tmp_path / "huginn.db"))
    config.browser.backend = "starsearch"
    config.crawl.delay_between_requests = 0
    return config


def copy_of_the_database(config, path):
    """As it is between two writes. A copy of the file alone can hold one half of a write, because the jobs go on."""
    with closing(sqlite3.connect(config.db_path)) as whole, closing(sqlite3.connect(path)) as copy:
        whole.backup(copy)


@asynccontextmanager
async def running(config):
    reset_state()
    app = create_app(config)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            yield client
    finally:
        # Without the error of a failed test: the service would skip its shutdown for it.
        await lifespan.__aexit__(None, None, None)


@pytest.fixture
async def client(config, site):
    async with running(config) as client:
        yield client


@pytest.fixture
async def receiver():
    """A webhook receiver on this machine. What it gets is in `got`, and each path asked for in `asked`.

    While the gate is closed it does not take what arrives.
    """
    got, asked = asyncio.Queue(), []
    arrived, gate = asyncio.Event(), asyncio.Event()
    gate.set()

    @web.middleware
    async def note(request, handler):
        asked.append(request.path)
        return await handler(request)

    async def hook(request):
        arrived.set()
        await gate.wait()
        await got.put(await request.json())
        return web.Response()

    app = web.Application(middlewares=[note])
    app.router.add_post("/hook", hook)
    async with TestServer(app) as server:
        server.got, server.asked, server.arrived, server.gate = got, asked, arrived, gate
        server.hook = str(server.make_url("/hook"))
        yield server
        gate.set()


@pytest.fixture
def private_webhooks(monkeypatch):
    """Let webhooks reach the receiver, which is on a private address."""
    allowed = functools.partial(webhook.resolve_public_url_target, allow_private=True)
    monkeypatch.setattr(webhook, "resolve_public_url_target", allowed)


@pytest.fixture
def clock(monkeypatch):
    """The clock of the scheduler, the job store and the jobs. It goes on, and a test can set it ahead."""

    class Clock(real_time.datetime):
        ahead = real_time.timedelta(0)

        @classmethod
        def now(cls, tz=None):
            return real_time.datetime.now(tz) + cls.ahead

    monkeypatch.setattr("huginn.scheduler.datetime", Clock)
    monkeypatch.setattr("huginn.job_store.datetime", Clock)
    monkeypatch.setattr("huginn.tasks.datetime", Clock)
    return Clock


@pytest.fixture
def quick_scheduler(monkeypatch):
    """The scheduler looks at once again, in place of every 30 seconds."""
    monkeypatch.setattr(Scheduler.start, "__defaults__", (0.01,))


async def start(client, path, **body):
    answer = await client.post(path, json=body)
    assert answer.status_code == 200, answer.text
    return f"{path}/{answer.json()['id']}"


async def ended(client, job):
    async def poll():
        while (answer := (await client.get(job)).json())["status"] not in OVER:
            await asyncio.sleep(0.01)
        return answer

    return await soon(poll())


def task_of(job):
    return get_state().crawl_tasks[job.rsplit("/", 1)[-1]]


# ─── Crawls ──────────────────────────────────────────────────────────────────


async def test_crawl_opens_no_more_pages_than_its_limit(client, site):
    site.link_home_to(20)
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME, limit=3))
    assert (crawl["completed"], len(crawl["data"]), len(site.read)) == (3, 3, 3)


async def test_depth_zero_is_the_start_page_alone(client, site):
    site.link_home_to(3)
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME, max_depth=0))
    assert (crawl["status"], crawl["completed"], site.read) == ("completed", 1, [HOME])


@pytest.mark.parametrize("wrong", [{"limit": 0}, {"limit": -1}, {"max_depth": -1}])
async def test_crawl_that_could_read_nothing_is_refused(client, wrong):
    """A limit of 0 used to mean the default of 100."""
    answer = await client.post("/v1/crawl", json={"url": HOME, **wrong})
    assert answer.status_code == 422
    assert answer.json()["detail"][0]["loc"] == ["body", *wrong]


async def test_failed_page_leaves_its_place_to_another_and_is_named(client, site):
    site.link_home_to(3)
    site.answers[f"{HOME}0"] = {"status_code": 404, "error": "HTTP 404"}
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME, limit=3))
    assert (crawl["status"], crawl["completed"], crawl["partial"]) == ("completed", 3, True)
    assert crawl["warnings"] == [f"{HOME}0: HTTP 404"]


async def test_crawl_without_a_readable_page_failed(client, site):
    site.answers[HOME] = {"status_code": 404, "error": "HTTP 404"}
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME))
    assert (crawl["success"], crawl["status"], crawl["error"]) == (False, "failed", f"{HOME}: HTTP 404")
    assert crawl["warnings"] == [f"{HOME}: HTTP 404"]


async def test_start_page_that_redirects_names_the_site(client, site):
    www = "https://www.site.example/"
    site.answers[HOME] = {"url": www, "redirected": True}
    site.links = {HOME: [www, f"{www}a", "https://other.example/"], www: [], f"{www}a": []}
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME))
    assert site.read == [HOME, f"{www}a"]
    assert crawl["completed"] == 2


async def test_redirect_keeps_a_crawl_in_the_part_of_the_site_it_led_to(client, site):
    start_page = f"{HOME}docs"
    site.answers[start_page] = {"url": f"{HOME}en/docs/", "redirected": True}
    site.links[start_page] = [f"{HOME}en/docs/a", f"{HOME}shop"]
    await ended(client, await start(client, "/v1/crawl", url=start_page))
    assert site.read == [start_page, f"{HOME}en/docs/a"]


@pytest.mark.parametrize("landed", ["https://other.example/", f"{HOME}skip/x"])
async def test_link_that_redirects_out_of_the_crawl_gives_nothing(client, site, landed):
    site.links = {HOME: [f"{HOME}go", f"{HOME}a"], f"{HOME}go": [f"{HOME}behind"]}
    site.answers[f"{HOME}go"] = {"url": landed, "redirected": True}
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME, exclude_paths=["/skip"]))
    assert [page["metadata"]["url"] for page in crawl["data"]] == [HOME, f"{HOME}a"]
    assert (crawl["partial"], crawl["warnings"]) == (True, [f"{HOME}go: redirected out of the crawl, to {landed}"])
    assert f"{HOME}behind" not in site.read


@pytest.mark.parametrize("landed", ["https://www.site.example/x", f"{HOME}files/x.pdf"])
async def test_link_that_redirects_within_the_site_is_kept(client, site, landed):
    site.links[HOME] = [f"{HOME}go"]
    site.answers[f"{HOME}go"] = {"url": landed, "redirected": True}
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME))
    assert (crawl["completed"], crawl["partial"]) == (2, False)


async def test_link_that_leads_to_a_page_that_was_read_gives_it_once(client, site):
    site.links[HOME] = [f"{HOME}go", f"{HOME}again"]
    site.texts[f"{HOME}again"] = "The same page, with the time of day in it"
    for link in site.links[HOME]:
        site.answers[link] = {"url": f"{HOME}x", "redirected": True}
    crawl = await ended(client, await start(client, "/v1/crawl", url=HOME))
    assert [page["metadata"]["url"] for page in crawl["data"]] == [HOME, f"{HOME}x"]
    assert (crawl["partial"], crawl["warnings"]) == (False, [])


@pytest.mark.parametrize(("first", "second"), [
    (HOME, "https://www.site.example/a"), ("https://www.site.example/", f"{HOME}a"),
])
async def test_host_with_and_without_www_is_one_site(client, site, first, second):
    site.links = {first: [second, "https://www.other.example/"], second: []}
    await ended(client, await start(client, "/v1/crawl", url=first))
    assert site.read == [first, second]


@pytest.mark.parametrize(("start_page", "kept"), [(HOME, [HOME]), (f"{HOME}go", [])])
async def test_redirect_opens_no_way_past_robots_txt(client, site, monkeypatch, start_page, kept):
    """The rules are those of the site it landed on, for the start page as for a link."""

    async def rules(checker):
        refused = ["/private"] if checker.base_url == "https://www.site.example" else []
        checker.rules = {"disallow": refused, "allow": []}

    monkeypatch.setattr(RobotsChecker, "fetch_rules", rules)
    landed = "https://www.site.example/private/x"
    site.links = {HOME: [f"{HOME}go"], f"{HOME}go": [f"{HOME}behind", "https://www.site.example/behind"]}
    site.answers[f"{HOME}go"] = {"url": landed, "redirected": True}
    crawl = await ended(client, await start(client, "/v1/crawl", url=start_page, allow_external_links=True))
    assert crawl["warnings"] == [f"{HOME}go: redirected to {landed}, which robots.txt blocks"]
    assert [page["metadata"]["url"] for page in crawl["data"] or []] == kept
    assert site.read == [*kept, f"{HOME}go"]


async def test_own_site_goes_before_other_sites(client, site):
    own, other = f"{HOME}a-longer-address-than-the-other", "https://o.example/"
    site.links = {HOME: [other, own], other: [], own: []}
    await ended(client, await start(client, "/v1/crawl", url=HOME, limit=2, allow_external_links=True))
    assert site.read == [HOME, own]


async def test_crawl_passes_the_scrape_options_on(client, site):
    options = {"timeout": 1234, "include_tags": ["main"], "only_main_content": False}
    await ended(client, await start(client, "/v1/crawl", url=HOME, scrape_options=options))
    assert {name: site.options[name] for name in options} == options


async def test_crawl_waits_between_pages_as_configured(config, site, monkeypatch):
    waits = []

    async def sleep(seconds, *result):
        if seconds != 7:
            return await real_sleep(seconds, *result)
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    config.crawl.delay_between_requests = 7
    site.link_home_to(1)
    async with running(config) as client:
        await ended(client, await start(client, "/v1/crawl", url=HOME))
    assert waits == [7, 7]


async def test_redirect_opens_no_way_to_a_private_address(client, site, monkeypatch, receiver):
    """Neither the page nor robots.txt of the private host may be asked for."""
    monkeypatch.setattr(RobotsChecker, "fetch_rules", real_fetch_rules)
    private = str(receiver.make_url("/"))
    site.answers[HOME] = {"url": private, "redirected": True}
    site.links[HOME] = [f"{private}secret"]
    job = await start(client, "/v1/crawl", url=HOME, max_depth=1)
    crawl = await ended(client, job)
    assert crawl["warnings"] == [f"{private}secret: SSRF blocked non-public address: 127.0.0.1"]
    assert receiver.asked == []


async def test_crawl_keeps_to_robots_txt(config, site, monkeypatch):
    async def robots(request):
        return web.Response(text=(
            "User-agent: *\nUser-agent: OtherBot\nDisallow: /private # not for robots\n"
            "Disallow: /*/edit\nDisallow: /*?draft=\n"
        ))

    monkeypatch.setattr(RobotsChecker, "fetch_rules", real_fetch_rules)
    config.browser.allow_private_network = True
    app = web.Application()
    app.router.add_get("/robots.txt", robots)
    async with TestServer(app) as server, running(config) as client:
        home = str(server.make_url("/"))
        paths = ["private/x", "a/edit", "a?draft=1", "open", "a/editor-in-chief"]
        site.links = {home: [home + path for path in paths], **{home + path: [] for path in paths}}
        await ended(client, await start(client, "/v1/crawl", url=home))
    assert site.read == [home, f"{home}open"]


async def test_overlapping_crawls_give_ctrl_c_back(site):
    before = signal.getsignal(signal.SIGINT)
    site.link_home_to(1)
    site.gate.clear()
    first, second = (asyncio.create_task(Crawler(None, delay=0).crawl(url)) for url in (HOME, f"{HOME}0"))
    await soon(site.started.wait())
    first.cancel()
    await asyncio.wait([first])
    assert signal.getsignal(signal.SIGINT) is not before
    site.gate.set()
    assert (await soon(second)).completed == 1
    assert signal.getsignal(signal.SIGINT) is before


async def test_ctrl_c_ends_a_crawl_with_the_pages_it_has(site):
    site.link_home_to(3)
    site.free = 1
    site.gate.clear()
    crawl = asyncio.create_task(Crawler(None, delay=0).crawl(HOME))
    await soon(site.started.wait())
    signal.raise_signal(signal.SIGINT)
    result = await soon(crawl)
    assert [page.metadata["url"] for page in result.pages] == [HOME]
    assert site.idle.is_set()


# ─── Batches ─────────────────────────────────────────────────────────────────


@pytest.fixture(params=["/v1/flock", "/v1/batch/scrape"])
def scrape_batch(request, client):
    """A batch by both routes: the one that answers at once, and the one that starts a job."""

    async def run(urls, **options):
        if request.param == "/v1/flock":
            answer = (await client.post("/v1/flock", json={"urls": urls, **options})).json()
        else:
            answer = await ended(client, await start(client, "/v1/batch/scrape", urls=urls, **options))
        return answer, {item["url"]: item for item in answer["data"]}

    return run


async def test_page_that_fails_before_it_is_read_does_not_lose_the_batch(scrape_batch, site, monkeypatch):
    async def cache(url, *_, **options):
        if url.endswith("broken"):
            raise OSError("disk full")

    monkeypatch.setattr(batch, "get_cached_scrape_result", cache)
    _, pages = await scrape_batch([HOME, f"{HOME}broken"])
    assert (pages[HOME]["success"], pages[f"{HOME}broken"]["success"]) == (True, False)


async def test_batch_says_for_each_page_how_it_went(scrape_batch, site, monkeypatch):
    async def is_slow(scraper, url, **options):
        if url.endswith("slow"):
            raise asyncio.TimeoutError
        return await site.scrape(scraper, url, **options)

    monkeypatch.setattr(Scraper, "scrape", is_slow)
    site.answers[f"{HOME}gone"] = {"status_code": 404, "error": "HTTP 404"}
    monkeypatch.setattr(get_circuit_breaker(), "is_open", lambda host: host == "shut.example")
    urls = [f"{HOME}good", f"{HOME}gone", f"{HOME}slow", "https://shut.example/", "nonsense"]
    answer, pages = await scrape_batch(urls, timeout=50)

    assert list(pages) == urls
    assert answer["partial"] is True
    assert pages[f"{HOME}good"]["success"] and pages[f"{HOME}good"]["data"]["markdown"] == f"The page {HOME}good"
    failed = {url: (page["error_code"], page["error"]) for url, page in pages.items() if not page["success"]}
    assert failed == {
        f"{HOME}gone": ("not_found", "HTTP 404"),
        f"{HOME}slow": ("timeout", "Request timed out after 50ms"),
        "https://shut.example/": ("circuit_open", "Circuit breaker open for shut.example"),
        "nonsense": ("invalid_url", "Invalid URL (bad scheme or missing host): nonsense"),
    }


async def test_flock_names_the_addresses_it_skips(client, site):
    body = {"urls": [HOME, "nonsense"], "ignore_invalid_urls": True}
    assert (await client.post("/v1/flock", json=body)).json()["warnings"] == ["Skipped invalid URL: nonsense"]


async def test_batch_tells_the_proxy_which_pages_it_failed(scrape_batch, site):
    """A page that the site itself refuses says nothing about the proxy."""
    proxies = StaticProxyProvider([ProxyEndpoint.parse("http://proxy.example:8080")], failure_threshold=9)
    get_state().proxy_provider = proxies
    site.answers[f"{HOME}gone"] = {"status_code": 404, "error": "HTTP 404"}
    site.answers[f"{HOME}refused"] = {"status_code": 407, "error": "HTTP 407"}
    await scrape_batch([f"{HOME}good", f"{HOME}gone", f"{HOME}refused"], include_tags=[f"p.{uuid.uuid4().hex}"])
    [proxy] = proxies.status()["endpoints"]
    assert (proxy["successes"], proxy["failures"]) == (1, 1)


async def test_batch_takes_a_page_it_has_from_the_cache(scrape_batch, site):
    options = {"include_tags": [f"p.{uuid.uuid4().hex}"]}  # Its own cache entry.
    _, first = await scrape_batch([HOME], **options)
    _, second = await scrape_batch([HOME], **options)
    assert (first[HOME]["cached"], second[HOME]["cached"]) == (False, True)
    assert first[HOME]["data"]["markdown"] == second[HOME]["data"]["markdown"]
    assert site.read == [HOME]


# ─── Streams ─────────────────────────────────────────────────────────────────


@asynccontextmanager
async def served(config):
    """The service on a real port, so that a client can really leave."""
    reset_state()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(create_app(config), log_config=None))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await serving


@pytest.mark.parametrize("form", ["sse", "jsonl"])
async def test_client_that_leaves_a_stream_ends_its_crawl(config, site, form):
    site.link_home_to(50)
    site.free = 1
    site.gate.clear()
    body = {"url": HOME, "stream": True, "format": form}
    async with served(config) as address, httpx.AsyncClient() as client:
        async with client.stream("POST", f"{address}/v1/crawl", json=body) as answer:
            assert HOME in await soon(anext(line async for line in answer.aiter_lines() if HOME in line))
            await soon(site.started.wait())  # It goes on with the next pages.
        # The gate stays closed, so only a crawl that was stopped lets go of its pages.
        await soon(site.idle.wait())
        read = len(site.read)
        site.gate.set()
        assert (await client.get(f"{address}/health/live")).status_code == 200
        assert len(site.read) == read < 50


def test_open_stream_does_not_hold_up_a_stop(config, site, monkeypatch, tmp_path, capfd):
    """`huginn serve` as a whole, on a page that never loads."""
    site.link_home_to(3)
    site.free = 1
    site.gate.clear()
    monkeypatch.setenv("HUGINN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HUGINN_BROWSER_BACKEND", "starsearch")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]

    def stop_during_a_stream():
        with httpx.Client(transport=httpx.HTTPTransport(retries=8), timeout=20) as client:
            body = {"url": HOME, "stream": True}
            with client.stream("POST", f"http://127.0.0.1:{port}/v1/crawl", json=body) as answer:
                lines = answer.iter_lines()
                next(line for line in lines if HOME in line)
                signal.raise_signal(signal.SIGTERM)
                list(lines)  # Until one of the two ends it.

    # uvicorn passes the signal on once it has stopped.
    before = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        with ThreadPoolExecutor(1) as other:
            streaming = other.submit(stop_during_a_stream)
            commands.cli(["serve", "--port", str(port)], standalone_mode=False)
            with pytest.raises(httpx.RemoteProtocolError):  # Not a timeout: the server ended it.
                streaming.result()
    finally:
        signal.signal(signal.SIGTERM, before)
    assert site.idle.is_set()
    assert "Traceback" not in capfd.readouterr().err


async def test_browser_that_does_not_close_does_not_hold_up_a_stop(config, monkeypatch, caplog):
    monkeypatch.setattr(api, "_SECONDS_TO_CLOSE_BROWSER", 0.01)

    async def serve_and_stop():
        async with running(config):
            monkeypatch.setattr(get_state().browser, "stop", asyncio.Event().wait)

    await soon(serve_and_stop())
    assert "The browser did not close" in caplog.text


async def test_stop_goes_on_after_a_step_that_fails(config, monkeypatch, caplog):
    async with running(config):
        state = get_state()
        for part in (state.watcher, state.scheduler, state.browser):
            monkeypatch.setattr(part, "stop_all" if part is state.watcher else "stop", Mock(side_effect=OSError("broken")))
    assert caplog.text.count("A step of the stop failed") == 3
    assert (state.job_store._db, state.replay_log._db) == (None, None)
    async with running(config):  # The data folder is free again.
        pass


async def test_failed_start_says_why_also_when_the_stop_fails(config, monkeypatch):
    monkeypatch.setattr(api, "register_scheduler_handlers", Mock(side_effect=ValueError("the reason")))
    monkeypatch.setattr(api, "stop_jobs", Mock(side_effect=OSError("broken")))
    with pytest.raises(ValueError, match="the reason"):
        async with running(config):
            pass


@pytest.mark.parametrize("form", ["sse", "jsonl"])
async def test_stream_without_a_readable_page_says_that_it_failed(client, site, form):
    site.answers[HOME] = {"status_code": 404, "error": "HTTP 404"}
    answer = await client.post("/v1/crawl", json={"url": HOME, "stream": True, "format": form})
    last = json.loads(answer.text.strip().splitlines()[-1].removeprefix("data: "))
    end = last if form == "jsonl" else last["data"]
    assert (end["success"], end["status"], end["error"]) == (False, "failed", f"{HOME}: HTTP 404")


# ─── Cancel and Delete ───────────────────────────────────────────────────────

JOBS = [("/v1/crawl", {"url": HOME}), ("/v1/batch/scrape", {"urls": [HOME, f"{HOME}0"]})]


@pytest.mark.parametrize(("path", "body"), JOBS)
async def test_cancel_stops_the_reading(client, site, path, body):
    site.gate.clear()
    job = await start(client, path, **body)
    await soon(site.started.wait())
    task = task_of(job)
    assert (await client.delete(job)).json()["status"] == "cancelled"
    await asyncio.wait([task])
    assert site.open_at_close == [0], "the scraper is closed once, after the last page"
    assert (await client.get(job)).json()["status"] == "cancelled"


@pytest.mark.parametrize(("path", "body"), JOBS)
async def test_cancel_of_a_finished_job_keeps_its_result(client, site, path, body):
    job = await start(client, path, **body)
    before = await ended(client, job)
    assert site.open_at_close == [0]
    assert (await client.delete(job)).json()["status"] == "completed"
    after = (await client.get(job)).json()
    assert after["data"] and after == before


@pytest.mark.parametrize("path", ["/v1/crawl", "/v1/sweep", "/v1/batch/scrape"])
async def test_cancel_of_an_unknown_job_is_a_404(client, path):
    assert (await client.delete(f"{path}/none")).status_code == 404


async def test_deleted_job_stops_reading(client, site):
    site.gate.clear()
    job = await start(client, "/v1/crawl", url=HOME)
    await soon(site.started.wait())
    task = task_of(job)
    assert (await client.delete(job.replace("crawl", "jobs"))).json() == {"success": True}
    await asyncio.wait([task])
    assert site.idle.is_set() and task.exception() is None
    assert (await client.get(job)).status_code == 404


async def test_deleted_job_is_stopped_before_it_leaves_the_store(client, site, monkeypatch):
    site.gate.clear()
    job = await start(client, "/v1/crawl", url=HOME)
    await soon(site.started.wait())
    task, store = task_of(job), get_state().job_store
    delete, stopped = store.delete_job, []

    async def note(job_id):
        stopped.append(bool((await asyncio.wait([task], timeout=2))[0]))
        return await delete(job_id)

    monkeypatch.setattr(store, "delete_job", note)
    await client.delete(job.replace("crawl", "jobs"))
    assert stopped == [True]


# ─── Webhooks ────────────────────────────────────────────────────────────────


async def test_webhook_of_a_crawl(client, site, receiver, private_webhooks):
    site.link_home_to(1)
    job = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
    told = await soon(receiver.got.get())
    assert told.pop("completed_at")
    assert told == {
        "event": "job.completed", "job_id": job.rsplit("/", 1)[-1], "job_type": "sweep", "status": "completed",
        "success": True, "data": {"completed": 2, "total": 2}, "error": None,
    }


async def test_webhook_of_a_failed_crawl(client, site, receiver, private_webhooks):
    site.answers[HOME] = {"status_code": 404, "error": "HTTP 404"}
    await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
    told = await soon(receiver.got.get())
    assert (told["event"], told["status"], told["error"]) == ("job.failed", "failed", f"{HOME}: HTTP 404")


async def test_flock_refuses_a_webhook_it_would_never_call(client):
    answer = await client.post("/v1/flock", json={"urls": ["https://example.com"], "webhook_url": "https://example.com/hook"})

    assert answer.status_code == 422
    assert "/v1/batch/scrape" in answer.json()["detail"]


async def test_webhook_of_a_batch(client, receiver, private_webhooks):
    job = await start(client, "/v1/batch/scrape", urls=[HOME, "nonsense"], webhook_url=receiver.hook)
    told = await soon(receiver.got.get())
    assert (told["job_type"], told["status"], told["data"]) == ("flock", "completed", {"completed": 1, "total": 2})
    batch = (await client.get(job)).json()
    assert (batch["status"], batch["error"], batch["partial"]) == ("completed", None, True)


async def test_webhook_of_an_extraction(client, monkeypatch, receiver, private_webhooks):
    class Extractor:
        def __init__(self, **options):
            pass

        async def extract(self, **request):
            return {"data": {"title": "Widget"}, "success": True}

    monkeypatch.setattr("huginn.tasks.Extractor", Extractor)
    await start(client, "/v1/extract", urls=[HOME], prompt="title", webhook_url=receiver.hook)
    told = await soon(receiver.got.get())
    assert (told["job_type"], told["status"]) == ("extract", "completed")


async def test_webhook_of_a_cancelled_crawl(client, site, receiver, private_webhooks):
    site.gate.clear()
    job = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
    await soon(site.started.wait())
    await client.delete(job)
    told = await soon(receiver.got.get())
    assert (told["status"], told["success"]) == ("cancelled", False)


async def test_webhook_never_goes_to_a_private_address(client, site, receiver, monkeypatch):
    monkeypatch.setattr(webhook, "RETRY_DELAYS", [0])
    site.gate.clear()
    job = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
    task = task_of(job)
    site.gate.set()
    await soon(task)
    assert receiver.asked == []
    assert (await client.get(job)).json()["status"] == "completed"


# ─── Schedules ───────────────────────────────────────────────────────────────


async def add_schedule(client, **fields):
    body = {"name": "daily", "job_type": "sweep", "cron": "0 9 * * *", "request": {"url": HOME}, **fields}
    answer = await client.post("/v1/schedule", json=body)
    assert answer.status_code == 200, answer.text
    return answer.json()


@pytest.mark.parametrize(("job_type", "request_body", "path"), [
    ("sweep", {"url": HOME}, "/v1/crawl"), ("flock", {"urls": [HOME]}, "/v1/batch/scrape"),
])
async def test_schedule_fires_by_itself(
    config, site, receiver, private_webhooks, clock, quick_scheduler, job_type, request_body, path
):
    async with running(config) as client:
        made = await add_schedule(client, job_type=job_type, request=request_body, webhook_url=receiver.hook)
        assert (await client.get("/v1/schedule")).json() == [made]
        assert json.loads(made["request_json"]) == request_body

        clock.ahead = real_time.timedelta(days=1)
        told = await soon(receiver.got.get())
        assert (told["event"], told["schedule_id"]) == ("schedule.fired", made["id"])
        assert (await ended(client, f"{path}/{told['job_id']}"))["data"]

        after = (await client.get(f"/v1/schedule/{made['id']}")).json()
        assert after["last_run"] and after["next_run"] > made["next_run"]


async def test_paused_schedule_rests_until_it_is_resumed(client, site, clock):
    made = await add_schedule(client)
    tick = get_state().scheduler.tick
    await client.post(f"/v1/schedule/{made['id']}/pause")
    clock.ahead = real_time.timedelta(days=1)
    assert await tick() == []

    await client.post(f"/v1/schedule/{made['id']}/resume")
    assert await tick() == []
    clock.ahead = real_time.timedelta(days=2)
    assert await tick() == [made["id"]]
    await soon(site.started.wait())


@pytest.mark.parametrize("acts", [["pause"], ["pause", "resume"], ["delete"]])
async def test_schedule_that_is_stopped_during_a_tick_does_not_fire(client, clock, monkeypatch, acts):
    victim = await add_schedule(client)
    first = await add_schedule(client, job_type="flock", request={"urls": [HOME]})
    start_flock = scheduler._HANDLERS["flock"]

    async def stop_the_other(job_type, request):
        path = f"/v1/schedule/{victim['id']}"
        for act in acts:
            await (client.delete(path) if act == "delete" else client.post(f"{path}/{act}"))
        return await start_flock(job_type, request)

    monkeypatch.setitem(scheduler._HANDLERS, "flock", stop_the_other)
    clock.ahead = real_time.timedelta(days=1)
    assert await get_state().scheduler.tick() == [first["id"]]
    [job] = (await client.get("/v1/jobs")).json()["jobs"]
    assert job["type"] == "flock"


async def test_slow_webhook_does_not_hold_up_the_tick(client, clock, receiver, private_webhooks):
    receiver.gate.clear()
    for name in ("one", "two"):
        await add_schedule(client, name=name, webhook_url=receiver.hook)
    clock.ahead = real_time.timedelta(days=1)
    # Shorter than the 10 seconds a webhook may take.
    assert len(await asyncio.wait_for(get_state().scheduler.tick(), 5)) == 2
    receiver.gate.set()
    assert {(await soon(receiver.got.get()))["schedule_name"] for _ in range(2)} == {"one", "two"}


async def test_last_turn_of_a_schedule_fires_and_leaves_the_others_theirs(client, site, clock):
    daily = await add_schedule(client)
    next_year = real_time.datetime.now(real_time.timezone.utc).year + 1
    once = await add_schedule(client, cron=f"0 9 1 1 * 0 {next_year}")
    tick = get_state().scheduler.tick

    new_year = real_time.datetime(next_year, 1, 1, 9, 1, tzinfo=real_time.timezone.utc)
    clock.ahead = new_year - real_time.datetime.now(real_time.timezone.utc)
    assert set(await tick()) == {daily["id"], once["id"]}
    after = (await client.get(f"/v1/schedule/{once['id']}")).json()
    assert after["last_run"] and after["next_run"] is None
    for job in (await client.get("/v1/jobs")).json()["jobs"]:
        await ended(client, f"/v1/crawl/{job['id']}")

    clock.ahead += real_time.timedelta(days=1)
    assert await tick() == [daily["id"]]


async def test_broken_schedule_leaves_the_others_their_turn(client, clock):
    daily = await add_schedule(client)
    await get_state().job_store.create_schedule("broken", "broken", "sweep", {}, clock.now(real_time.timezone.utc))
    clock.ahead = real_time.timedelta(days=1)
    assert await get_state().scheduler.tick() == [daily["id"]]


async def test_schedules_fire_when_old_jobs_cannot_be_deleted(client, site, clock, monkeypatch, caplog):
    daily = await add_schedule(client)
    clock.ahead = real_time.timedelta(days=1)
    monkeypatch.setattr(get_state().job_store, "cleanup_expired", AsyncMock(side_effect=OSError("disk full")))
    assert await get_state().scheduler.tick() == [daily["id"]]
    assert "Old jobs were not deleted" in caplog.text


async def test_resume_of_a_schedule_that_can_never_run_is_refused(client):
    """Older versions stored a cron without a look at it."""
    store = get_state().job_store
    await store.create_schedule("old", "old", "sweep", {"request": {"url": HOME}}, None, cron="every day")
    answer = await client.post("/v1/schedule/old/resume")
    assert (answer.status_code, answer.json()["detail"]) == (400, "cron or interval_seconds gives no time to run at")
    assert (await client.get("/v1/schedule/old")).json()["status"] == "paused"


@pytest.mark.parametrize(("job_type", "request_body", "reason"), [
    ("probe", {"url": HOME}, "job_type must be one of"),
    ("sweep", {"url": HOME, "depth": 2}, "request.depth: Extra inputs are not permitted"),
])
async def test_resume_of_a_schedule_with_a_job_that_cannot_run_is_refused(client, job_type, request_body, reason):
    """Older versions stored any job without a look at it."""
    await get_state().job_store.create_schedule("old", "old", job_type, {"request": request_body}, None, cron="0 9 * * *")
    answer = await client.post("/v1/schedule/old/resume")
    assert answer.status_code == 400
    assert reason in answer.json()["detail"]
    assert (await client.get("/v1/schedule/old")).json()["status"] == "paused"


async def test_schedule_says_why_its_last_run_failed(config, site, clock):
    async def last_error(client):
        [schedule] = (await client.get("/v1/schedule")).json()
        return schedule["last_error"]

    async with running(config) as client:
        made = await add_schedule(client)
        tick = get_state().scheduler.tick
        assert await last_error(client) is None

        site.answers[HOME] = {"status_code": 404, "error": "HTTP 404"}
        now = clock.now(real_time.timezone.utc)
        clock.ahead = now.replace(hour=9, minute=5) + real_time.timedelta(days=2) - now  # Just after it is due.
        await tick()
        [job] = (await client.get("/v1/jobs")).json()["jobs"]
        reason = (await ended(client, f"/v1/crawl/{job['id']}"))["error"]
        assert "404" in reason
        assert await last_error(client) == reason

    async with running(config) as client:  # A restart, and long after the job was to be kept.
        clock.ahead += real_time.timedelta(hours=20)
        tick = get_state().scheduler.tick
        assert await tick() == []
        assert await last_error(client) == reason

        site.answers.clear()
        clock.ahead += real_time.timedelta(days=1)
        assert await tick() == [made["id"]]
        job_id = (await client.get(f"/v1/schedule/{made['id']}")).json()["last_job_id"]
        assert (await ended(client, f"/v1/crawl/{job_id}"))["status"] == "completed"
        assert await last_error(client) is None


async def test_schedule_says_why_its_last_run_could_not_start(client, clock):
    await get_state().job_store.create_schedule(
        "old", "old", "probe", {"request": {"url": HOME}}, clock.now(real_time.timezone.utc), cron="0 9 * * *"
    )
    assert await get_state().scheduler.tick() == []
    schedule = (await client.get("/v1/schedule/old")).json()
    assert schedule["last_run"]
    assert (schedule["last_job_id"], schedule["last_error"]) == (None, "A schedule cannot start this type of job")


async def test_schedule_made_paused_is_kept(client, clock):
    made = await add_schedule(client, enabled=False)
    assert (made["status"], made["next_run"]) == ("paused", None)
    assert (await client.get("/v1/schedule")).json() == [made]
    await client.post(f"/v1/schedule/{made['id']}/resume")
    clock.ahead = real_time.timedelta(days=1)
    assert await get_state().scheduler.tick() == [made["id"]]


async def test_schedule_waits_for_its_last_job(client, site, clock):
    await add_schedule(client)
    tick = get_state().scheduler.tick
    site.gate.clear()
    clock.ahead = real_time.timedelta(days=1)
    assert len(await tick()) == 1
    clock.ahead = real_time.timedelta(days=2)
    assert await tick() == []

    [job] = (await client.get("/v1/jobs")).json()["jobs"]
    site.gate.set()
    await ended(client, f"/v1/crawl/{job['id']}")
    assert await tick() == []  # The turn it skipped is over.
    clock.ahead = real_time.timedelta(days=3)
    assert len(await tick()) == 1


async def test_job_that_cannot_start_is_told_once_for_each_turn(client, clock, receiver, private_webhooks):
    """Older versions stored job types that nothing can start."""
    state = get_state()
    await state.scheduler.add_schedule("old", "probe", {"url": HOME}, cron="0 9 * * *", webhook_url=receiver.hook)
    clock.ahead = real_time.timedelta(days=1)
    assert await state.scheduler.tick() == []
    assert (await soon(receiver.got.get()))["error"] == "A schedule cannot start this type of job"
    assert await state.scheduler.tick() == []
    assert receiver.got.empty()


@pytest.mark.parametrize(("request_body", "named"), [
    ({}, "request.url: "),
    ({"url": HOME, "max_dept": 1}, "request.max_dept: "),
    ({"url": HOME, "scrape_options": {"timeout": "long"}}, "request.scrape_options.timeout: "),
    ({"url": HOME, "scrape_options": {"nonsense": 1}}, "request.scrape_options.nonsense: "),
])
async def test_schedule_with_a_wrong_field_is_refused_by_name(client, request_body, named):
    body = {"name": "daily", "job_type": "sweep", "cron": "0 9 * * *", "request": request_body}
    answer = await client.post("/v1/schedule", json=body)
    assert answer.status_code == 422
    assert answer.json()["detail"].startswith(named)


@pytest.mark.parametrize("wrong", [
    {"cron": "every day"},
    {"cron": "0 0 30 2 *"},
    {"cron": None},
    {"cron": None, "interval_seconds": 0},
    {"cron": None, "interval_seconds": -5},
    {"cron": None, "interval_seconds": 10**15},
    {"job_type": "probe"},
])
async def test_schedule_that_could_never_run_is_refused(client, wrong):
    body = {"name": "daily", "job_type": "sweep", "cron": "0 9 * * *", "request": {"url": HOME}, **wrong}
    answer = await client.post("/v1/schedule", json=body)
    assert answer.status_code in (400, 422)
    assert (await client.get("/v1/schedule")).json() == []


# ─── Restarts and Old Jobs ───────────────────────────────────────────────────


@pytest.mark.parametrize("event", ["job.completed", "schedule.fired", "page_changed"])
async def test_webhook_on_its_way_arrives_before_the_service_stops(
    config, receiver, private_webhooks, site, clock, event
):
    receiver.gate.clear()
    async with running(config) as client:
        if event == "job.completed":
            await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
        elif event == "page_changed":
            for text in ("Price: 10", "Price: 12"):
                site.texts[HOME] = text
                await client.post("/v1/watch", json={"url": HOME, "webhook_url": receiver.hook})
        else:
            await add_schedule(client, webhook_url=receiver.hook)
            clock.ahead = real_time.timedelta(days=1)
            await get_state().scheduler.tick()
        await soon(receiver.arrived.wait())
        asyncio.get_running_loop().call_later(0.1, receiver.gate.set)
    assert receiver.got.get_nowait()["event"] == event


async def test_job_that_a_stop_or_a_crash_cut_off_has_failed(config, site, tmp_path, receiver, private_webhooks):
    site.gate.clear()
    async with running(config) as client:
        job = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
        await soon(site.started.wait())
        copy_of_the_database(config, tmp_path / "at-the-crash.db")

    told_at_the_stop = receiver.got.get_nowait()
    async with running(config) as client:
        stopped = (await client.get(job)).json()
    assert receiver.got.empty(), "it was told already"

    config.db_path = str(tmp_path / "at-the-crash.db")
    async with served(config) as address, httpx.AsyncClient() as client:
        crawl = (await client.get(address + job)).json()  # The first answer must be right.
        assert (crawl["status"], crawl["success"]) == ("failed", False)
        assert crawl["error"].startswith("Interrupted")
        assert {**crawl, "expires_at": None} == {**stopped, "expires_at": None}
        told_at_the_start = await soon(receiver.got.get())
    for told in (told_at_the_stop, told_at_the_start):
        assert (told["event"], told["job_id"]) == ("job.failed", job.rsplit("/", 1)[-1])
        assert (told["status"], told["error"]) == ("failed", crawl["error"])


async def test_start_tells_no_webhook_of_a_job_from_long_ago(config, site, tmp_path, clock, receiver, private_webhooks):
    site.gate.clear()
    async with running(config) as client:
        old = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
        clock.ahead = real_time.timedelta(hours=25)
        new = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
        copy_of_the_database(config, tmp_path / "at-the-crash.db")
    while not receiver.got.empty():
        receiver.got.get_nowait()  # Told at the stop.

    config.db_path = str(tmp_path / "at-the-crash.db")
    async with running(config) as client:
        assert [(await client.get(job)).json()["status"] for job in (old, new)] == ["failed", "failed"]
    assert receiver.got.get_nowait()["job_id"] == new.rsplit("/", 1)[-1]
    assert receiver.got.empty()


async def test_job_with_an_unreadable_request_costs_no_other_its_webhook(config, site, tmp_path, receiver, private_webhooks, caplog):
    """A row that somebody edited or that was cut off must not keep the service from its start."""
    site.gate.clear()
    async with running(config) as client:
        good = await start(client, "/v1/crawl", url=HOME, webhook_url=receiver.hook)
        copy_of_the_database(config, tmp_path / "at-the-crash.db")
    while not receiver.got.empty():
        receiver.got.get_nowait()  # Told at the stop.

    config.db_path = str(tmp_path / "at-the-crash.db")
    broken = {"empty": "", "text": "no JSON", "cut": '{"webhook_url": "https://ho', "list": "[1]", "null": "null", "bytes": b"\xff"}
    with sqlite3.connect(config.db_path) as stored:
        for name, request in broken.items():
            stored.execute(
                "INSERT INTO jobs (id, type, status, request_json, created_at, updated_at, expires_at) "
                "SELECT ?, type, 'running', ?, created_at, updated_at, expires_at FROM jobs WHERE id = ?",
                (name, request, good.rsplit("/", 1)[-1]),
            )
    async with running(config) as client:
        assert (await soon(receiver.got.get()))["job_id"] == good.rsplit("/", 1)[-1]
        for name in broken:
            assert (await client.get(f"/v1/crawl/{name}")).json()["status"] == "failed"
            assert f"The request of job {name} cannot be read" in caplog.text
    assert receiver.got.empty()


async def test_schedule_outlives_a_restart(config, site, clock, receiver, private_webhooks, quick_scheduler):
    async with running(config) as client:
        await add_schedule(client, webhook_url=receiver.hook)
    clock.ahead = real_time.timedelta(days=1)
    async with running(config) as client:
        told = await soon(receiver.got.get())
        assert (await ended(client, f"/v1/crawl/{told['job_id']}"))["completed"] == 1


async def test_old_entries_of_the_replay_log_are_deleted_by_the_scheduler(client, site, clock, monkeypatch):
    monkeypatch.setattr("huginn.replay_log.datetime", clock)
    await client.post("/v1/scrape", json={"url": HOME})
    for days, left in ((6, 1), (8, 0)):
        clock.ahead = real_time.timedelta(days=days)
        await get_state().scheduler.tick()
        assert (await client.get("/v1/replay")).json()["count"] == left


async def test_finished_job_is_deleted_when_its_time_is_up(client, site, clock):
    site.gate.clear()
    job = await start(client, "/v1/crawl", url=HOME)
    await soon(site.started.wait())
    tick = get_state().scheduler.tick

    clock.ahead = real_time.timedelta(hours=2)  # A result is kept for one hour.
    await tick()
    site.gate.set()
    await ended(client, job)
    await tick()
    assert (await client.get(job)).json()["data"], "the hour starts when the job ends"

    clock.ahead = real_time.timedelta(hours=2, minutes=58)
    await tick()
    assert (await client.get(job)).status_code == 200
    clock.ahead = real_time.timedelta(hours=3, minutes=2)
    await tick()
    assert (await client.get(job)).status_code == 404


# ─── What is stored ──────────────────────────────────────────────────────────


async def test_secrets_of_a_request_reach_the_site_and_no_record(client, config, site):
    secrets = {"headers": {"X-Shop-Key": "hush-1"}, "cookies": {"session": "hush-2"}}
    typing = {"actions": [{"type": "type", "selector": "#password", "text": "hush-3"}]}

    await client.post("/v1/scrape", json={"url": HOME, **secrets, **typing})
    assert (site.options["headers"], site.options["cookies"]) == (secrets["headers"], secrets["cookies"])
    assert site.options["actions"][0]["text"] == "hush-3"
    await ended(client, await start(client, "/v1/crawl", url=HOME, scrape_options={**secrets, **typing}))
    assert site.options["headers"] == secrets["headers"]

    [entry] = (await client.get("/v1/replay")).json()["entries"]
    stored = json.loads(entry["request_json"])
    assert stored["headers"] == {"X-Shop-Key": "***"}
    assert stored["actions"][0] == {**stored["actions"][0], "selector": "#password", "text": "***"}
    for path in ("/v1/replay", "/v1/jobs"):
        assert "hush" not in (await client.get(path)).text
    assert b"hush" not in Path(config.db_path).read_bytes()
