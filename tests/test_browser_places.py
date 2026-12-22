"""A full browser is waited for. It is never the fault of a site or a search engine."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import browser_places, cache, evidence, scraper, starsearch_scrape
from huginn.api import create_app
from huginn.browser_places import BrowserBusyError, PagePlaces, shared_places
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import SearchConfig
from huginn.domain_rate_limiter import DomainLimitConfig, DomainRateLimiter
from huginn.errors import StarSearchError
from huginn.evidence import Candidate
from huginn.models import ErrorCode, SearchRequest
from huginn.routers import search as search_router
from huginn.routers.evidence import _Pages
from huginn.search_queue import SearchQueue
from huginn.searcher import SearchEngineHealthRegistry, Searcher
from huginn.state import get_state, reset_state
from huginn.utils import _map_exception_to_error_code
from tests.real_server import real_server
from tests.test_starsearch_scrape import egress

PAGE = "https://cats.example/purr"
_REAL_CACHE = cache.get_cached_scrape_result
FULL = StarSearchError("new_session", "CapacityExceeded")
RESULT = [{"title": "Cats purr", "link": PAGE, "snippet": "Why cats purr."}]


class Daemon:
    """Speaks StarSearch's protocol and gives out a fixed number of sessions."""

    def __init__(self, capacity):
        self.capacity, self.open, self.peak, self.refused, self.visited = capacity, 0, 0, 0, 0
        self.visit_takes = 0.03
        self.has_line = False  # A daemon of today keeps a place for who asks with wait_s.
        self.never_loads = False
        self.asked_for = []  # What came with each new_session.
        self.stuck = None  # An event: a visit that began has no answer before it.
        self.began = asyncio.Event()
        self.waits_for = {}  # An event for an address: it loads after that.
        self.urls = []

    async def _stand_in_line(self, message):
        until = time.monotonic() + message.get("wait_s", 0)
        while self.has_line and self.open >= self.capacity and time.monotonic() < until:
            await asyncio.sleep(0.01)

    async def _visit(self, message):
        self.began.set()
        if self.stuck:
            await self.stuck.wait()
            return
        self.urls.append(message["url"])
        if message["url"] in self.waits_for:
            try:
                await asyncio.wait_for(self.waits_for[message["url"]].wait(), message["timeout_s"])
            except asyncio.TimeoutError:
                message["too_late"] = True
            return
        await asyncio.sleep(message["timeout_s"] if self.never_loads else self.visit_takes)

    def _answer(self, message):
        command = message.get("cmd")
        if "starsearch" in message:
            return {"starsearch": "1.0", "compatible": True}
        if command == "status":
            return {"ok": True, "result": {"available": max(0, self.capacity - self.open), "capacity": self.capacity}}
        if command == "new_session":
            if self.open >= self.capacity:
                self.refused += 1
                return {"ok": False, "error": "CapacityExceeded"}
            self.open += 1
            self.peak = max(self.peak, self.open)
            return {"ok": True, "sid": "s", "result": {"egress": egress()}}
        if command == "close_session":
            self.open -= 1
        if command == "navigate":
            self.visited += 1
            if self.never_loads or message.get("too_late"):
                return {"ok": False, "error": "NavigationTimeout"}
            return {"ok": True, "result": {"url": message["url"], "status": 200}}
        if command == "get_content":
            return {"ok": True, "result": {"html": "<main><p>Cats purr when they are calm.</p></main>"}}
        return {"ok": True, "result": {}}

    async def serve(self, reader, writer):
        while line := await reader.readline():
            message = json.loads(line)
            if message.get("cmd") == "new_session":
                self.asked_for.append(message)
                await asyncio.sleep(0.03)
                await self._stand_in_line(message)
            if message.get("cmd") == "navigate":
                await self._visit(message)
            writer.write((json.dumps(self._answer(message)) + "\n").encode())
        writer.close()


@pytest.fixture
async def daemon(monkeypatch):
    fake = Daemon(capacity=3)
    server = await asyncio.start_server(fake.serve, "127.0.0.1", 0)
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", f"127.0.0.1:{server.sockets[0].getsockname()[1]}")
    monkeypatch.setattr(browser_places, "_LOOK_AGAIN", 0.02)
    monkeypatch.setattr(browser_places, "_FIRST_PAUSE", 0.02)
    yield fake
    server.close()


def page_scraper(breaker=None, limiter=None):
    browser = MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=False)
    return scraper.Scraper(browser, breaker, limiter)


class TestPage:
    async def test_full_browser_is_waited_for_without_any_retries_asked_for(self, daemon):
        daemon.open = daemon.capacity
        reading = asyncio.create_task(page_scraper().scrape(PAGE, max_retries=0, timeout=5000))
        await until(lambda: daemon.refused > 1)
        daemon.open -= 1
        assert "Cats purr" in (await reading).markdown

    async def test_daemon_with_a_line_keeps_the_place(self, daemon):
        daemon.open, daemon.has_line = daemon.capacity, True
        reading = asyncio.create_task(page_scraper().scrape(PAGE, max_retries=0, timeout=5000))
        await until(lambda: daemon.asked_for)
        await asyncio.sleep(0.1)
        daemon.open -= 1
        assert "Cats purr" in (await reading).markdown
        assert daemon.refused == 0
        assert len(daemon.asked_for) == 1
        assert 1 <= daemon.asked_for[0]["wait_s"] <= 5

    async def test_session_of_a_huginn_that_died_does_not_stay_for_an_hour(self, daemon):
        await page_scraper().scrape(PAGE)
        assert 120 <= daemon.asked_for[0]["opts"]["capabilities"]["max_idle_s"] <= 300

    async def test_wait_ends_with_the_time_of_the_request(self, daemon):
        daemon.open, began = daemon.capacity, time.monotonic()
        with pytest.raises(BrowserBusyError):
            await page_scraper().scrape(PAGE, max_retries=3, timeout=1000)
        assert 0.9 < time.monotonic() - began < 3
        assert daemon.visited == 0

    async def test_site_is_not_blamed(self, monkeypatch):
        async def full(*_, **__):
            raise FULL

        monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
        monkeypatch.setattr(starsearch_scrape, "scrape", full)
        breaker, limiter = CircuitBreaker(failure_threshold=1), DomainRateLimiter()
        with pytest.raises(StarSearchError):
            await page_scraper(breaker, limiter).scrape(PAGE)
        assert (await breaker.get_stats())["cats.example"]["total_failures"] == 0
        assert limiter.get_current_rate("cats.example") == 1.0


class TestTimeout:
    """The timeout is for the whole request, and nothing goes on after it."""

    async def test_all_tries_share_it(self, daemon):
        daemon.never_loads, began = True, time.monotonic()
        with pytest.raises(StarSearchError, match="NavigationTimeout"):
            await page_scraper().scrape(PAGE, max_retries=3, timeout=2000)
        assert daemon.visited == 1
        assert time.monotonic() - began < 3

    async def test_session_is_closed_after_a_command_with_no_answer(self, daemon):
        daemon.stuck = asyncio.Event()
        with pytest.raises(asyncio.TimeoutError, match="No answer within 1000 ms"):
            await page_scraper().scrape(PAGE, max_retries=3, timeout=1000)
        assert daemon.open == 1
        daemon.stuck.set()
        await until(lambda: daemon.open == 0)
        assert len(daemon.asked_for) == 1

    async def test_pages_of_a_crawl_wait_for_their_turn_as_long_as_it_takes(self, daemon):
        limiter = taken_turns()
        reading = asyncio.create_task(page_scraper(limiter=limiter).scrape(PAGE, timeout=1000))
        await asyncio.sleep(1.2)
        assert not reading.done()
        limiter.set_domain_config("cats.example", DomainLimitConfig(requests_per_minute=600, burst_size=5))
        assert "Cats purr" in (await asyncio.wait_for(reading, 5)).markdown


def taken_turns():
    """A limiter that gives cats.example no turn for the next minute."""
    limiter = DomainRateLimiter()
    limiter.set_domain_config("cats.example", DomainLimitConfig(requests_per_minute=1, burst_size=1))
    limiter._get_bucket("cats.example").tokens = 0.0
    limiter._get_bucket("cats.example").request_timestamps.append(time.monotonic())
    return limiter


async def until(happened, seconds=5):
    async with asyncio.timeout(seconds):
        while not happened():
            await asyncio.sleep(0.01)


@pytest.fixture
async def service(daemon, monkeypatch):
    monkeypatch.setattr("huginn.security.validate_public_url", _any_address)
    monkeypatch.setattr("huginn.scraper.validate_public_url", _any_address)
    monkeypatch.setattr("huginn.cache.get_cached_scrape_result", _nothing)
    app = create_app()
    get_state().browser = MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=False)
    async with real_server(app) as client:
        yield client
    reset_state()


class TestCaller:
    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/v1/scrape", {"url": "https://left.example/", "timeout": 60000}),
            ("/v1/probe", {"url": "https://left.example/", "timeout": 60000}),
            ("/v1/evidence", {"query": "do cats purr", "urls": [f"https://left.example/{n}" for n in range(8)]}),
        ],
    )
    async def test_nothing_is_asked_for_a_caller_who_left(self, service, daemon, path, body):
        log = get_state().replay_log = AsyncMock()
        daemon.stuck = asyncio.Event()
        asking = asyncio.create_task(service.post(path, json=body))
        await daemon.began.wait()
        asking.cancel()
        await asyncio.sleep(1)  # Longer than it takes to notice.
        asked = len(daemon.asked_for)
        assert {call.kwargs["status"] for call in log.log_scrape.call_args_list} == {"cancelled"}
        daemon.never_loads = True
        daemon.stuck.set()
        await asyncio.sleep(1)  # Longer than the pause before another try.
        assert daemon.open == 0
        assert len(daemon.asked_for) == asked

    async def test_slow_page_of_an_evidence_answer_is_kept_for_the_next_caller(self, service, daemon, monkeypatch):
        """And one that never comes ends with its own time."""
        monkeypatch.setattr("huginn.cache.get_cached_scrape_result", _REAL_CACHE)
        monkeypatch.setattr("huginn.evidence.SLOW_AFTER", 0.1)
        await cache.invalidate_cache()
        daemon.waits_for["https://slow.example/"] = asyncio.Event()
        daemon.waits_for["https://never.example/"] = asyncio.Event()
        pages = [Candidate(f"https://{name}.example/", "Cats purr") for name in ("slow", "never", "one", "two")]
        monkeypatch.setattr("huginn.routers.evidence._find_pages", AsyncMock(return_value=_Pages(pages, searched="web")))
        body = {"query": "do cats purr", "max_sources": 2, "timeout_per_page": 5000}
        answer = (await service.post("/v1/evidence", json=body)).json()
        assert [source["url"] for source in answer["sources"]] == ["https://one.example/", "https://two.example/"]
        await asyncio.sleep(1)  # Longer than it takes to notice that the caller has its answer.
        daemon.waits_for["https://slow.example/"].set()
        await until(lambda: len(evidence._left_running) == 1)
        [source] = (await service.post("/v1/evidence", json={**body, "urls": ["https://slow.example/"]})).json()["sources"]
        assert source["cached"] is True
        assert daemon.urls.count("https://slow.example/") == 1
        await until(lambda: daemon.open == 0, 8)

    @pytest.mark.parametrize("path", ["/v1/search", "/v1/seek", "/v1/evidence"])
    async def test_search_ends_with_its_caller(self, service, daemon, monkeypatch, path):
        official = []

        async def ask_official_sources(query, pages):
            official.append(query)

        monkeypatch.setattr("huginn.routers.evidence._ask_official_sources", ask_official_sources)
        monkeypatch.setattr("huginn.searcher.SEARCH_ENGINE_HEALTH", SearchEngineHealthRegistry())
        monkeypatch.setattr("huginn.search_queue.SEARCH_QUEUE", SearchQueue(SearchConfig(gap_seconds=0)))
        daemon.stuck = asyncio.Event()
        asking = asyncio.create_task(service.post(path, json={"query": "cats purr"}))
        await daemon.began.wait()
        asking.cancel()
        await asyncio.sleep(1)  # Longer than it takes to notice.
        daemon.never_loads = True
        daemon.stuck.set()
        await asyncio.sleep(1)  # Long enough to ask another engine.
        assert daemon.open == 0
        assert len(daemon.asked_for) == 1
        assert official == []

    async def test_page_whose_turn_does_not_come_is_a_timeout(self, service, daemon, monkeypatch):
        monkeypatch.setattr(scraper, "get_domain_rate_limiter", taken_turns)
        answer = (await service.post("/v1/scrape", json={"url": PAGE, "timeout": 1000})).json()
        assert (answer["success"], answer["error_code"]) == (False, "timeout")
        assert "no turn within 1000 ms" in answer["error"]
        assert daemon.asked_for == []


class FullBrowser:
    """Gives a search its results after it was full for some tries."""

    def __init__(self, monkeypatch, *, tries):
        self.tries, self.engines = tries, []
        monkeypatch.setattr(starsearch_scrape, "search_web", self._search)
        monkeypatch.setattr(browser_places, "_FIRST_PAUSE", 0.01)

    async def _search(self, engine, *_, **__):
        self.engines.append(engine)
        if len(self.engines) <= self.tries:
            raise FULL
        return RESULT


class TestSearch:
    async def test_engine_is_asked_again_and_not_blamed(self, monkeypatch):
        FullBrowser(monkeypatch, tries=2)
        health = SearchEngineHealthRegistry(failure_threshold=1)
        queue = SearchQueue(SearchConfig(gap_seconds=0, wait_seconds=5))
        found = await Searcher(None, health_registry=health, queue=queue).search("cats purr", scrape_results=False)
        assert found[0].metadata["engine"] == "duckduckgo"
        assert health.snapshot()["duckduckgo"].status == "healthy"

    async def test_search_stands_in_the_same_line_as_the_pages(self, daemon):
        """A free session goes to the line first, so a search that only looks now and then would never get one."""
        daemon.open, daemon.has_line = daemon.capacity, True
        queue = SearchQueue(SearchConfig(gap_seconds=0, wait_seconds=5))
        asking = asyncio.create_task(
            Searcher(None, health_registry=SearchEngineHealthRegistry(), queue=queue).search("cats", scrape_results=False)
        )
        await until(lambda: daemon.asked_for)
        asking.cancel()
        assert 1 <= daemon.asked_for[0]["wait_s"] <= 5

    async def test_route_says_that_the_browser_is_full(self, monkeypatch):
        browser = FullBrowser(monkeypatch, tries=1000)
        health = SearchEngineHealthRegistry(failure_threshold=1)
        monkeypatch.setattr("huginn.searcher.SEARCH_ENGINE_HEALTH", health)
        monkeypatch.setattr(
            "huginn.search_queue.SEARCH_QUEUE", SearchQueue(SearchConfig(gap_seconds=0, wait_seconds=0.05))
        )
        reset_state()
        get_state().browser = object()
        try:
            answer = await search_router._do_search(SearchRequest(query="cats purr"))
        finally:
            reset_state()
        assert (answer.success, answer.error_code, answer.retry_after_seconds) == (False, "browser_busy", 5)
        assert set(browser.engines) == {"duckduckgo"}  # Another engine needs the same browser.
        assert [state.attempts for state in health.snapshot().values()] == [0, 0, 0]


class TestEvidence:
    @pytest.fixture
    async def ask(self, daemon, monkeypatch):
        monkeypatch.setattr("huginn.security.validate_public_url", _any_address)
        monkeypatch.setattr("huginn.cache.get_cached_scrape_result", _nothing)
        app = create_app()
        get_state().browser = MagicMock(
            backend="starsearch", allow_playwright_fallback=False, allow_private_network=False
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:

            async def run(site, pages=4, timeout=20_000):
                urls = [f"https://{site}{n}.example/purr" for n in range(pages)]
                body = {"query": "do cats purr", "urls": urls, "timeout_per_page": timeout}
                return (await client.post("/v1/evidence", json=body)).json()

            yield run
        reset_state()

    async def test_requests_together_ask_for_no_more_than_is_free(self, daemon, ask):
        answers = await asyncio.gather(ask("a"), ask("b"), ask("c"))
        assert [len(answer["sources"]) for answer in answers] == [4, 4, 4]
        assert (daemon.refused, daemon.peak) == (0, 3)

    async def test_page_beside_an_open_one_does_not_wait_for_it(self, daemon, ask):
        daemon.capacity, daemon.visit_takes = 2, 1.0
        first = asyncio.create_task(ask("a", pages=1))
        while not daemon.open:
            await asyncio.sleep(0.01)
        await ask("b", pages=1)
        await first
        assert daemon.peak == 2

    async def test_full_browser_is_named_and_not_called_no_evidence(self, daemon, ask):
        daemon.open, began = daemon.capacity, time.monotonic()
        answer = await ask("a", pages=12, timeout=1500)
        assert (answer["error_code"], answer["retry_after_seconds"]) == ("browser_busy", 5)
        assert "own browser" in answer["skipped"][0]["reason"]
        # Only the first pages wait as long as they may. The rest look once.
        assert time.monotonic() - began < 6


async def _any_address(*_, **__):
    return None


async def _nothing(*_, **__):
    return None


class TestPlaces:
    async def test_limit_without_a_known_capacity(self, monkeypatch):
        monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
        monkeypatch.setattr(browser_places, "_LOOK_AGAIN", 0.01)
        places, running, peak = PagePlaces(), 0, 0

        async def read():
            nonlocal running, peak
            async with places.page(time.monotonic() + 5):
                running += 1
                peak = max(peak, running)
                await asyncio.sleep(0.02)
                running -= 1

        with shared_places():
            await asyncio.gather(*(read() for _ in range(9)))
        assert peak == 4

    async def test_place_is_given_back_after_a_failure(self, monkeypatch):
        monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
        places = PagePlaces()
        with shared_places():
            for _ in range(5):
                with pytest.raises(ValueError):
                    async with places.page(time.monotonic()):
                        raise ValueError
        assert not places._held

    async def test_open_page_is_not_counted_a_second_time(self, monkeypatch):
        async def one_is_free(**_):
            return {"available": 1}

        monkeypatch.setattr(starsearch_scrape, "daemon_status", one_is_free)
        places = PagePlaces()
        with shared_places():
            async with places.page(time.monotonic()):
                browser_places.session_opened()
                async with places.page(time.monotonic()):
                    pass

    async def test_after_one_long_wait_the_next_pages_look_once(self, monkeypatch):
        async def none_is_free(**_):
            return {"available": 0}

        monkeypatch.setattr(starsearch_scrape, "daemon_status", none_is_free)
        monkeypatch.setattr(browser_places, "_ONE_LOOK", 0.05)
        places = PagePlaces()
        with shared_places() as reader:
            for longest in (0.4, 0.2):
                began = time.monotonic()
                with pytest.raises(BrowserBusyError):
                    async with places.page(began + 0.4):
                        pass
                assert time.monotonic() - began < longest + 0.1
        assert reader.refused


def test_error_code_of_a_page_read():
    assert _map_exception_to_error_code(BrowserBusyError()) == ErrorCode.BROWSER_BUSY
