"""A page that StarSearch refused because the site's certificate is not valid."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from huginn import state
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import HuginnConfig
from huginn.domain_rate_limiter import DomainRateLimiter
from huginn.errors import CertificateInvalidError, daemon_error
from huginn.models import ScrapeRequest
from huginn.routers import scrape as scrape_router
from huginn.scraper import Scraper
from tests.test_starsearch_scrape import daemon_answering  # noqa: F401 - a fixture

PAGE = "https://self-signed.example/page?token=Secret"
REFUSED = {
    "ok": False,
    "error": "CertificateInvalid",
    "detail": "the site's certificate is not valid: net::ERR_CERT_AUTHORITY_INVALID",
}


@pytest.fixture
def daemon(daemon_answering):  # noqa: F811
    return daemon_answering(REFUSED)


@pytest.mark.parametrize("said", ["CertificateInvalid", "CertificateInvalid: net::ERR_CERT_DATE_INVALID"])
def test_the_daemon_may_say_more_after_the_kind(said):
    assert isinstance(daemon_error("navigate", said), CertificateInvalidError)


@pytest.fixture
def browser():
    """Playwright may step in, and it would take any certificate."""
    return MagicMock(
        backend="starsearch", allow_playwright_fallback=True, allow_private_network=True, new_context=AsyncMock()
    )


async def test_it_is_asked_once_and_no_other_way_is_tried(daemon, browser, monkeypatch):
    breaker, limiter = CircuitBreaker(failure_threshold=1), DomainRateLimiter()
    scraper = Scraper(browser, breaker, limiter)
    monkeypatch.setattr("huginn.scraper.fetch_file", AsyncMock(side_effect=AssertionError("asked over plain HTTP")))

    with pytest.raises(CertificateInvalidError):
        await scraper.scrape(PAGE, max_retries=2)

    assert daemon.sessions == 1
    browser.new_context.assert_not_called()
    assert (await breaker.get_stats())["self-signed.example"]["total_failures"] == 0
    assert limiter.get_current_rate("self-signed.example") == 1.0


async def test_the_caller_is_told_what_is_wrong(daemon, browser, monkeypatch):
    monkeypatch.setattr(state, "_state", state.AppState(browser=browser))
    answer = await scrape_router._do_scrape(ScrapeRequest(url=PAGE), HuginnConfig())

    assert (answer.success, answer.error_code) == (False, "ssl_error")
    assert answer.error == (
        "The site's certificate is not valid, so the page was not loaded "
        "(net::ERR_CERT_AUTHORITY_INVALID) at self-signed.example"
    )
