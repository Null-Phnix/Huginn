"""A full browser is waited for. It is never the fault of a site or a search engine."""

import asyncio
import json
import time
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import browser_places, scraper, starsearch_scrape
from huginn.api import create_app
from huginn.browser_places import BrowserBusyError, PagePlaces, shared_places
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import SearchConfig
from huginn.domain_rate_limiter import DomainRateLimiter
from huginn.errors import StarSearchError
from huginn.models import ErrorCode, SearchRequest
from huginn.routers import search as search_router
from huginn.search_queue import SearchQueue
from huginn.searcher import SearchEngineHealthRegistry, Searcher
from huginn.state import get_state, reset_state
from huginn.utils import _map_exception_to_error_code
from tests.test_starsearch_scrape import egress

PAGE = "https://cats.example/purr"
FULL = StarSearchError("new_session", "CapacityExceeded")
RESULT = [{"title": "Cats purr", "link": PAGE, "snippet": "Why cats purr."}]


class Daemon:
    """Speaks StarSearch's protocol and gives out a fixed number of sessions."""

    def __init__(self, capacity):
        self.capacity, self.open, self.peak, self.refused, self.visited = capacity, 0, 0, 0, 0
        self.visit_takes = 0.03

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
            return {"ok": True, "result": {"url": message["url"], "status": 200}}
        if command == "get_content":
            return {"ok": True, "result": {"html": "<main><p>Cats purr when they are calm.</p></main>"}}
        return {"ok": True, "result": {}}

    async def serve(self, reader, writer):
        while line := await reader.readline():
            message = json.loads(line)
            if message.get("cmd") == "new_session":
                await asyncio.sleep(0.03)
            if message.get("cmd") == "navigate":
                await asyncio.sleep(self.visit_takes)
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
        while daemon.refused < 2:
            await asyncio.sleep(0.01)
        daemon.open -= 1
        assert "Cats purr" in (await reading).markdown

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
