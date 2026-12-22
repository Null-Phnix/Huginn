"""
Regression tests: a domain circuit breaker that
opened never recovered, tripped too easily, and could not be seen or cleared.

- Every request path gates on ``is_open()``, which used to only read the state.
  Only ``call()`` moved OPEN -> HALF_OPEN, and gated requests never reached
  ``call()``, so an open circuit stayed open until restart.
- One failed scrape counted up to three times (cb.call, Scraper.scrape's own
  except block, and the router), so two bad pages opened a threshold-5 breaker.
- 403/404 pages counted against the whole host.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from huginn.circuit_breaker import (
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    extract_domain,
)
from huginn.documents import DocumentFetchError
from huginn.domain_rate_limiter import DomainRateLimiter
from huginn.models import ScrapeData
from huginn.scraper import Scraper
from huginn.starsearch_scrape import StarSearchEmptyPageError

D = "www.example.com"


async def _open(cb: CircuitBreaker, domain: str = D) -> None:
    pause, cb.recovery_timeout = cb.recovery_timeout, 60  # A slow machine must not find it half open.
    for _ in range(cb.failure_threshold):
        await cb.record_failure(domain)
    assert cb.get_state(domain) == CircuitState.OPEN
    cb.recovery_timeout = pause


class TestIsOpenRecovers:
    async def test_is_open_moves_to_half_open_after_timeout(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=60)
        await _open(cb)
        assert cb.is_open(D)

        cb.recovery_timeout = 0.05
        await asyncio.sleep(0.08)

        # The gate itself must let the probe through; nothing else will.
        assert not cb.is_open(D)
        assert cb.get_state(D) == CircuitState.HALF_OPEN

    async def test_gated_caller_recovers_end_to_end(self):
        """The exact pattern every router uses: check is_open, then call()."""
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)

        async def ok():
            return "page"

        await asyncio.sleep(0.08)
        assert not cb.is_open(D)
        assert await cb.call(D, ok) == "page"
        assert cb.get_state(D) == CircuitState.CLOSED
        assert not cb.is_open(D)

    async def test_only_one_probe_while_half_open(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)

        release = asyncio.Event()

        async def slow_probe():
            await release.wait()
            return "ok"

        probe = asyncio.create_task(cb.call(D, slow_probe))
        await asyncio.sleep(0)  # let the probe take its slot

        # Everyone else is held back while the probe is in flight.
        try:
            assert cb.is_open(D)
            with pytest.raises(CircuitOpenError):
                await cb.call(D, AsyncMock())  # returns at once, so a second probe cannot hang this
        finally:
            release.set()
        assert await probe == "ok"
        assert cb.get_state(D) == CircuitState.CLOSED

    async def test_failed_probe_reopens(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)

        async def boom():
            raise RuntimeError("still down")

        with pytest.raises(RuntimeError):
            await cb.call(D, boom)
        assert cb.get_state(D) == CircuitState.OPEN
        assert cb.is_open(D)

    async def test_abandoned_probe_does_not_wedge_half_open(self):
        """A probe that never reports back (cancelled task) frees its slot after the timeout."""
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)

        async def hang():
            await asyncio.sleep(10)

        probe = asyncio.create_task(cb.call(D, hang))
        await asyncio.sleep(0)
        assert cb.is_open(D)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe

        await asyncio.sleep(0.08)
        assert not cb.is_open(D)

    async def test_caller_who_leaves_gives_the_probe_back_at_once(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)
        began = asyncio.Event()

        async def hang():
            began.set()
            await asyncio.Event().wait()

        probe = asyncio.create_task(cb.call(D, hang))
        await began.wait()
        cb.recovery_timeout = 60  # So no time that runs out can free it.
        assert cb.is_open(D)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        assert not cb.is_open(D)

    async def test_late_failure_does_not_extend_open_window(self):
        """Failures from calls that started before the circuit opened must not push recovery out."""
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.1)
        await _open(cb)
        await asyncio.sleep(0.06)
        await cb.record_failure(D)  # straggler
        await asyncio.sleep(0.06)
        assert not cb.is_open(D)

    async def test_straggler_failure_does_not_reopen_half_open(self):
        """A request that started before the half-open window
        and fails late must not reopen the circuit. Only the probe decides."""
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)
        assert cb.get_state(D) == CircuitState.HALF_OPEN

        await cb.record_failure(D)  # straggler, holds no probe slot
        assert cb.get_state(D) == CircuitState.HALF_OPEN
        assert not cb.is_open(D)

        async def ok():
            return "page"

        assert await cb.call(D, ok) == "page"
        assert cb.get_state(D) == CircuitState.CLOSED

    async def test_straggler_call_failing_during_probe_does_not_reopen(self):
        """Same race through call(): a call admitted while CLOSED fails after
        the circuit went half-open, while the real probe is still in flight."""
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        straggler_release = asyncio.Event()
        probe_release = asyncio.Event()

        async def slow_fail():
            await straggler_release.wait()
            raise RuntimeError("late timeout")

        async def slow_ok():
            await probe_release.wait()
            return "ok"

        straggler = asyncio.create_task(cb.call(D, slow_fail))
        await asyncio.sleep(0)
        await _open(cb)
        await asyncio.sleep(0.08)

        probe = asyncio.create_task(cb.call(D, slow_ok))
        await asyncio.sleep(0)
        straggler_release.set()
        with pytest.raises(RuntimeError):
            await straggler
        assert cb.get_state(D) == CircuitState.HALF_OPEN

        probe_release.set()
        assert await probe == "ok"
        assert cb.get_state(D) == CircuitState.CLOSED

    async def test_straggler_success_does_not_close_half_open(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)
        assert cb.get_state(D) == CircuitState.HALF_OPEN
        await cb.record_success(D)
        assert cb.get_state(D) == CircuitState.HALF_OPEN

    async def test_abandoned_probe_reporting_late_is_ignored(self):
        """After a probe slot times out, the old probe's result is stale."""
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)
        release = asyncio.Event()

        async def late_fail():
            await release.wait()
            raise RuntimeError("finally gave up")

        old_probe = asyncio.create_task(cb.call(D, late_fail))
        await asyncio.sleep(0)
        await asyncio.sleep(0.08)  # slot times out, a new window starts
        assert not cb.is_open(D)

        release.set()
        with pytest.raises(RuntimeError):
            await old_probe
        assert cb.get_state(D) == CircuitState.HALF_OPEN
        assert not cb.is_open(D)

    @pytest.mark.parametrize("looked_at", [False, True])
    @pytest.mark.parametrize("slots", [1, 2])
    @pytest.mark.parametrize(("outcome", "expected"), [(lambda: "page", str), (lambda: 1 / 0, ZeroDivisionError)])
    async def test_probe_past_its_time_decides_nothing(self, monkeypatch, looked_at, slots, outcome, expected):
        """Neither a look at the circuit nor a newer probe makes a difference."""
        clock = SimpleNamespace(now=0.0)
        monkeypatch.setattr("huginn.circuit_breaker.time", SimpleNamespace(monotonic=lambda: clock.now))
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=10, half_open_max_calls=slots)
        await _open(cb)
        clock.now = 11
        release, release_newer = asyncio.Event(), asyncio.Event()

        async def probe():
            await release.wait()
            return outcome()

        late = asyncio.create_task(cb.call(D, probe))
        await asyncio.sleep(0)
        clock.now = 17
        if slots == 2:
            newer = asyncio.create_task(cb.call(D, release_newer.wait))
            await asyncio.sleep(0)
        clock.now = 22
        if looked_at:
            await cb.get_stats()
        release.set()
        (result,) = await asyncio.gather(late, return_exceptions=True)
        assert type(result) is expected
        assert cb.get_state(D) == CircuitState.HALF_OPEN
        if slots == 2:
            release_newer.set()
            await newer
            assert cb.get_state(D) == CircuitState.CLOSED

    async def test_idle_half_open_circuit_gives_its_probe_the_full_time(self):
        """The probe's time starts when it is let through, not when the window opened."""
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=30)
        await _open(cb)
        cb._domains[D].state_since -= 30  # the wait is over
        await cb.get_stats()  # a reader moves it to half-open, then nobody calls
        cb._domains[D].state_since -= 30

        release = asyncio.Event()
        probe = asyncio.create_task(cb.call(D, release.wait))
        await asyncio.sleep(0)
        try:
            with pytest.raises(CircuitOpenError):
                await cb.call(D, AsyncMock())
        finally:
            release.set()
            await probe
        assert cb.get_state(D) == CircuitState.CLOSED

    @staticmethod
    async def _recovered_with_an_old_probe(cb, outcome):
        """Give up on one probe, recover through another, and return the first, still running."""
        await _open(cb)
        await asyncio.sleep(0.08)
        release = asyncio.Event()

        async def old_probe():
            await release.wait()
            return outcome()

        task = asyncio.create_task(cb.call(D, old_probe))
        await asyncio.sleep(0.08)
        await cb.call(D, AsyncMock())
        assert cb.get_state(D) == CircuitState.CLOSED
        return task, release

    async def test_old_probe_failure_does_not_open_a_recovered_circuit(self):
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05)
        task, release = await self._recovered_with_an_old_probe(cb, lambda: 1 / 0)
        release.set()
        with pytest.raises(ZeroDivisionError):
            await task
        assert cb.get_state(D) == CircuitState.CLOSED

    async def test_old_probe_success_does_not_erase_new_failures(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
        task, release = await self._recovered_with_an_old_probe(cb, lambda: "page")
        cb.recovery_timeout = 60
        await cb.record_failure(D)
        release.set()
        await task
        await cb.record_failure(D)
        assert cb.get_state(D) == CircuitState.OPEN

    async def test_call_from_before_a_reset_does_not_count_after_it(self):
        cb = CircuitBreaker(failure_threshold=1)
        release = asyncio.Event()

        async def fails():
            await release.wait()
            raise RuntimeError("old")

        task = asyncio.create_task(cb.call(D, fails))
        await asyncio.sleep(0)
        await cb.reset(D)
        release.set()
        with pytest.raises(RuntimeError):
            await task
        assert cb.get_state(D) == CircuitState.CLOSED

    async def test_retry_after_gives_the_rest_of_a_running_probe(self):
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=30)
        await _open(cb)
        cb._domains[D].state_since -= 30  # the wait is over
        assert cb.retry_after(D) == 0.0  # a probe may go now
        release = asyncio.Event()
        probe = asyncio.create_task(cb.call(D, release.wait))
        await asyncio.sleep(0)
        assert 25 < cb.retry_after(D) <= 30
        release.set()
        await probe

    async def test_retry_after_counts_down(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=30)
        assert cb.retry_after(D) == 0.0
        await _open(cb)
        assert 29 < cb.retry_after(D) <= 30
        stats = await cb.get_stats()
        assert 29 <= stats[D]["retry_after_seconds"] <= 30

    async def test_can_call_alias(self):
        cb = CircuitBreaker(failure_threshold=2, recovery_timeout=30)
        assert await cb.can_call(D)
        await _open(cb)
        assert not await cb.can_call(D)


class TestFailureIf:
    async def test_returned_failure_counts(self):
        cb = CircuitBreaker(failure_threshold=2)

        async def returns_error():
            return {"status": 503}

        for _ in range(2):
            await cb.call(D, returns_error, failure_if=lambda r: r["status"] >= 500)
        assert cb.get_state(D) == CircuitState.OPEN

    async def test_returned_success_resets(self):
        cb = CircuitBreaker(failure_threshold=2)
        await cb.record_failure(D)

        async def fine():
            return {"status": 200}

        await cb.call(D, fine, failure_if=lambda r: r["status"] >= 500)
        await cb.record_failure(D)
        assert cb.get_state(D) == CircuitState.CLOSED


class TestCountsAgainstDomain:
    @pytest.mark.parametrize(
        "status,expected",
        [(200, False), (403, False), (404, False), (410, False), (429, True), (500, True), (503, True)],
    )
    def test_status_classes(self, status, expected):
        from huginn.scraper import _counts_against_domain

        assert _counts_against_domain(ScrapeData(metadata={"status_code": status})) is expected

    def test_own_circuit_rejection_is_not_a_failure(self):
        from huginn.scraper import _counts_against_domain

        data = ScrapeData(metadata={"status_code": 503, "circuit_open": True})
        assert _counts_against_domain(data) is False

    def test_missing_result_counts(self):
        from huginn.scraper import _counts_against_domain

        assert _counts_against_domain(None) is True


def _rate_limiter():
    rl = MagicMock(spec=DomainRateLimiter)
    rl.acquire_or_wait = AsyncMock(return_value=0.0)
    rl.record_outcome = AsyncMock()
    return rl


class TestScraperCountsOnce:
    async def test_exception_counts_exactly_once(self, monkeypatch):
        from huginn.scraper import Scraper

        cb = CircuitBreaker(failure_threshold=5)
        scraper = Scraper(AsyncMock(), circuit_breaker=cb, rate_limiter=_rate_limiter())
        monkeypatch.setattr(scraper, "_scrape_impl", AsyncMock(side_effect=RuntimeError("navigation failed")))

        with pytest.raises(RuntimeError):
            await scraper.scrape("https://www.example.com/p/1")

        stats = await cb.get_stats()
        assert stats[D]["consecutive_failures"] == 1

    async def test_bot_wall_pages_do_not_open_host(self, monkeypatch):
        from huginn.scraper import Scraper

        cb = CircuitBreaker(failure_threshold=3)
        scraper = Scraper(AsyncMock(), circuit_breaker=cb, rate_limiter=_rate_limiter())
        walled = ScrapeData(metadata={"url": "x", "status_code": 403, "error": "bot wall"})
        monkeypatch.setattr(scraper, "_scrape_impl", AsyncMock(return_value=walled))

        for i in range(5):
            await scraper.scrape(f"https://www.example.com/p/{i}")
        assert cb.get_state(D) == CircuitState.CLOSED

    async def test_server_errors_still_open_host(self, monkeypatch):
        from huginn.scraper import Scraper

        cb = CircuitBreaker(failure_threshold=3)
        scraper = Scraper(AsyncMock(), circuit_breaker=cb, rate_limiter=_rate_limiter())
        down = ScrapeData(metadata={"url": "x", "status_code": 502, "error": "bad gateway"})
        monkeypatch.setattr(scraper, "_scrape_impl", AsyncMock(return_value=down))

        for i in range(3):
            await scraper.scrape(f"https://www.example.com/p/{i}")
        assert cb.get_state(D) == CircuitState.OPEN


class TestEmptyPageStatus:
    """An empty page carries its status, so 429 and 5xx count like any other answer."""

    @pytest.fixture
    def scrape(self, monkeypatch):
        from huginn.scraper import Scraper
        from huginn.starsearch_scrape import StarSearchEmptyPageError

        async def run(cb, status):
            scraper = Scraper(AsyncMock(), circuit_breaker=cb, rate_limiter=_rate_limiter())
            error = StarSearchEmptyPageError("https://www.example.com/p", None, status)
            monkeypatch.setattr(scraper, "_scrape_impl", AsyncMock(side_effect=error))
            with pytest.raises(StarSearchEmptyPageError):
                await scraper.scrape("https://www.example.com/p")

        return run

    @pytest.mark.parametrize(("status", "failures"), [(429, 1), (503, 1), (200, 0), (404, 0), (None, 0)])
    async def test_closed_circuit_counts_it_once(self, scrape, status, failures):
        cb = CircuitBreaker(failure_threshold=5)
        await scrape(cb, status)
        assert (await cb.get_stats())[D]["consecutive_failures"] == failures

    @pytest.mark.parametrize(("status", "state"), [(503, CircuitState.OPEN), (200, CircuitState.CLOSED)])
    async def test_half_open_probe_is_judged_by_it(self, scrape, status, state):
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05)
        await _open(cb)
        await asyncio.sleep(0.08)
        assert cb.get_state(D) == CircuitState.HALF_OPEN
        cb.recovery_timeout = 60  # A slow machine must not reach the next window.
        await scrape(cb, status)
        assert cb.get_state(D) == state


def test_pdf_nobody_can_read_is_not_the_host_failing():
    from huginn.documents import DocumentError, DocumentFetchError
    from huginn.scraper import _host_answered

    assert _host_answered(DocumentError("a scan"))
    assert not _host_answered(DocumentFetchError("timed out"))
    assert not _host_answered(DocumentFetchError("HTTP 503", 503))
    assert _host_answered(DocumentFetchError("HTTP 403", 403))


@pytest.mark.parametrize("options", [{"headers": {"X-Key": "v"}, "render_mode": "starsearch"}, {"render_mode": "odd"}])
async def test_request_refused_here_says_nothing_about_the_host(options):
    """It was never sent, so it can neither close the circuit nor use up its probe."""
    from huginn.scraper import Scraper

    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05)
    await _open(cb)
    await asyncio.sleep(0.08)
    limits = _rate_limiter()
    with pytest.raises(ValueError):
        await Scraper(AsyncMock(), circuit_breaker=cb, rate_limiter=limits).scrape("https://www.example.com/p", **options)
    assert cb.get_state(D) == CircuitState.HALF_OPEN
    assert not cb.is_open(D)
    limits.record_outcome.assert_not_called()


def test_api_text_does_not_excuse_the_host_that_refused():
    from huginn.scraper import _counts_against_domain

    read = {"status_code": 200, "browser_status_code": 429}
    assert _counts_against_domain(ScrapeData(markdown="text", metadata=read))
    assert not _counts_against_domain(ScrapeData(markdown="text", metadata={**read, "browser_status_code": 403}))


def test_extract_domain_is_case_insensitive():
    assert extract_domain("https://WWW.Example.COM/a") == "www.example.com"
    assert extract_domain("https://alice:Secret@example.com:8443/a") == "example.com:8443"


class TestCircuitEndpoints:
    @pytest.fixture
    async def client(self, monkeypatch):
        import huginn.circuit_breaker as cb_mod
        from huginn.api import create_app
        from huginn.config import HuginnConfig

        monkeypatch.setattr(cb_mod, "_cb_registry", {})
        config = HuginnConfig()
        config.server.api_key = "test-key"
        app = create_app(config)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            yield c

    AUTH = {"Authorization": "Bearer test-key"}

    async def test_health_shows_counts_but_not_hosts(self, client):
        from huginn.circuit_breaker import get_circuit_breaker

        await _open(get_circuit_breaker(), "secret-host.example")
        body = (await client.get("/health")).json()
        assert body["domain_circuits"] == {"tracked": 1, "open": 1, "half_open": 0}
        assert "secret-host.example" not in str(body)

    async def test_list_requires_auth(self, client):
        assert (await client.get("/v1/circuit-breakers")).status_code in (401, 403)

    async def test_list_and_reset_one(self, client):
        from huginn.circuit_breaker import get_circuit_breaker

        cb = get_circuit_breaker()
        await _open(cb, D)
        await _open(cb, "other.example")

        listed = (await client.get("/v1/circuit-breakers", headers=self.AUTH)).json()
        assert [entry["domain"] for entry in listed["open"]] == ["other.example", D]
        assert listed["open"][0]["retry_after_seconds"] > 0

        resp = await client.post("/v1/circuit-breakers/reset", json={"domain": "WWW.Example.com"}, headers=self.AUTH)
        assert resp.status_code == 200
        assert resp.json()["reset"] == [D]
        assert not cb.is_open(D)
        assert cb.is_open("other.example")

    async def test_reset_all(self, client):
        from huginn.circuit_breaker import get_circuit_breaker

        cb = get_circuit_breaker()
        await _open(cb, D)
        await _open(cb, "other.example")
        resp = await client.post("/v1/circuit-breakers/reset", json={}, headers=self.AUTH)
        assert sorted(resp.json()["reset"]) == ["other.example", D]
        assert not cb.is_open(D) and not cb.is_open("other.example")

    async def test_reset_requires_auth(self, client):
        assert (await client.post("/v1/circuit-breakers/reset", json={})).status_code in (401, 403)

    async def test_list_holds_a_half_open_host_only_while_its_probe_runs(self, client):
        from huginn.circuit_breaker import get_circuit_breaker

        cb = get_circuit_breaker(failure_threshold=1, recovery_timeout=30)
        await _open(cb)
        cb._domains[D].state_since -= 30  # the wait is over

        async def listed():
            return (await client.get("/v1/circuit-breakers", headers=self.AUTH)).json()

        body = await listed()
        assert body["open"] == []
        assert body["domains"][D]["state"] == "half_open"
        release = asyncio.Event()
        probe = asyncio.create_task(cb.call(D, release.wait))
        await asyncio.sleep(0)
        assert [entry["domain"] for entry in (await listed())["open"]] == [D]
        release.set()
        await probe

    @pytest.mark.parametrize("body", [{"domains": [D]}, {"domain": None}, {"domain": " "}, {"domain": 5}, None])
    async def test_malformed_reset_clears_nothing(self, client, body):
        from huginn.circuit_breaker import get_circuit_breaker

        cb = get_circuit_breaker()
        await _open(cb, D)
        await _open(cb, "other.example")
        resp = await client.post("/v1/circuit-breakers/reset", json=body, headers=self.AUTH)
        assert resp.status_code == 422
        assert cb.is_open(D) and cb.is_open("other.example")


class TestRefusalOfARedirectTarget:
    A, B = "https://a.example/go", "https://b.example/page"

    async def _scrape(self, monkeypatch, outcome, times=1):
        monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
        answers = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
        monkeypatch.setattr("huginn.starsearch_scrape.scrape", AsyncMock(**answers))
        browser = MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=False)
        cb, limits = CircuitBreaker(failure_threshold=2), MagicMock(acquire_or_wait=AsyncMock(return_value=0), record_outcome=AsyncMock())
        for _ in range(times):
            try:
                await Scraper(browser, cb, limits).scrape(self.A, max_retries=0)
            except (StarSearchEmptyPageError, DocumentFetchError):
                pass
        slowed = [call for call in limits.record_outcome.await_args_list if call.kwargs["success"] is False]
        return cb, slowed

    @staticmethod
    def _page(url, status, **more):
        return ScrapeData(markdown="slow down", metadata={"url": url, "redirected": True, "status_code": status, **more})

    @pytest.mark.parametrize("kind", ["page", "empty", "document"])
    async def test_it_counts_against_the_host_that_refused(self, monkeypatch, kind):
        outcome = {
            "page": self._page(self.B, 429),
            "empty": StarSearchEmptyPageError(self.A, self.B, 429),
            "document": DocumentFetchError("no", 503, self.B),
        }[kind]
        cb, slowed = await self._scrape(monkeypatch, outcome, times=2)
        assert (cb.is_open("a.example"), cb.is_open("b.example"), slowed) == (False, True, [])

    async def test_it_counts_there_too_when_an_api_gave_the_page(self, monkeypatch):
        cb, _ = await self._scrape(monkeypatch, self._page(self.B, 200, browser_status_code=429), times=2)
        assert (cb.is_open("a.example"), cb.is_open("b.example")) == (False, True)

    async def test_redirect_within_a_host_counts_against_it(self, monkeypatch):
        cb, _ = await self._scrape(monkeypatch, self._page("https://a.example/login", 429), times=2)
        assert cb.is_open("a.example")

    async def test_good_page_ends_the_streak_of_the_other_host(self, monkeypatch):
        cb, _ = await self._scrape(monkeypatch, self._page(self.B, 200))
        assert (await cb.get_stats())["b.example"]["total_successes"] == 1


async def test_schema_of_a_reset_says_what_is_refused():
    from huginn.routers.health import CircuitResetRequest

    domain = CircuitResetRequest.model_json_schema()["properties"]["domain"]
    assert (domain["type"], domain["minLength"], "default" in domain) == ("string", 1, False)
    assert CircuitResetRequest().domain is None
    for wrong in (None, "", " "):
        with pytest.raises(ValueError):
            CircuitResetRequest(domain=wrong)
