"""
Tests for Huginn Scraper — Unit tests for retry logic and error classification.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from huginn import starsearch_scrape
from huginn.circuit_breaker import CircuitBreaker
from huginn.models import OutputFormat, ScrapeData
from huginn.scraper import RenderMode, Scraper, detect_render_mode


class TestClassifyError:
    """Test error classification for retry decisions."""

    def test_timeout_error(self):
        from huginn.scraper import classify_error
        result = classify_error(asyncio.TimeoutError("timed out"))
        assert result == ("timeout", 408)

    def test_connection_refused(self):
        from huginn.scraper import classify_error
        result = classify_error(ConnectionRefusedError("refused"))
        assert result == ("connection", 502)

    def test_connection_error(self):
        from huginn.scraper import classify_error
        result = classify_error(ConnectionError("reset"))
        assert result == ("connection", 502)

    def test_generic_error(self):
        from huginn.scraper import classify_error
        result = classify_error(RuntimeError("unknown"))
        assert result == ("unknown", 500)

    def test_type_error(self):
        from huginn.scraper import classify_error
        result = classify_error(TypeError("bad type"))
        assert result == ("unknown", 500)

    def test_value_error(self):
        from huginn.scraper import classify_error
        result = classify_error(ValueError("bad value"))
        assert result == ("unknown", 500)


class TestRetryConstants:
    """Test retry configuration constants."""

    def test_default_max_retries(self):
        from huginn.scraper import DEFAULT_MAX_RETRIES
        assert DEFAULT_MAX_RETRIES == 2

    def test_backoff_durations(self):
        from huginn.scraper import RETRY_BACKOFFS
        assert len(RETRY_BACKOFFS) > 0
        # Backoff should increase
        for i in range(1, len(RETRY_BACKOFFS)):
            assert RETRY_BACKOFFS[i] >= RETRY_BACKOFFS[i - 1]


class TestScraperRetry:
    """Test retry logic in Scraper.scrape()."""

    @pytest.mark.asyncio
    async def test_success_on_first_try(self):
        """No retry needed when scrape succeeds."""
        from huginn.scraper import Scraper
        mock_browser = AsyncMock()
        mock_browser.last_status_code = 200
        mock_context = AsyncMock()
        mock_page = AsyncMock()
        mock_browser.new_context.return_value = mock_context
        mock_browser.new_page.return_value = mock_page
        mock_browser.navigate.return_value = True
        mock_browser.extract_content.return_value = {
            "url": "https://example.com",
            "title": "Example",
            "description": "",
            "language": "en",
        }
        mock_browser.to_markdown.return_value = "# Hello"

        scraper = Scraper(mock_browser)
        result = await scraper.scrape("https://example.com")

        assert result.metadata["status_code"] == 200
        assert mock_browser.navigate.call_count == 1

    @pytest.mark.asyncio
    async def test_retries_on_timeout(self):
        """Should retry on TimeoutError."""
        from huginn.scraper import Scraper
        mock_browser = AsyncMock()
        mock_browser.new_context.return_value = AsyncMock()
        mock_browser.new_page.return_value = AsyncMock()
        # Fail twice, succeed third time
        mock_browser.navigate.side_effect = [
            asyncio.TimeoutError("timed out"),
            asyncio.TimeoutError("timed out"),
            True,
        ]
        mock_browser.extract_content.return_value = {
            "url": "https://example.com",
            "title": "OK",
            "description": "",
            "language": "en",
        }
        mock_browser.last_status_code = 200
        mock_browser.to_markdown.return_value = "OK"

        scraper = Scraper(mock_browser)
        result = await scraper.scrape("https://example.com", max_retries=2)

        assert result.metadata["status_code"] == 200
        assert mock_browser.navigate.call_count == 3

    @pytest.mark.asyncio
    async def test_returns_408_after_exhausted_retries(self):
        """Should return 408 when all retries fail on timeout."""
        from huginn.scraper import Scraper
        mock_browser = AsyncMock()
        mock_browser.new_context.return_value = AsyncMock()
        mock_browser.new_page.return_value = AsyncMock()
        mock_browser.navigate.side_effect = asyncio.TimeoutError("timed out")

        scraper = Scraper(mock_browser)
        result = await scraper.scrape("https://example.com", max_retries=1)

        assert result.metadata["status_code"] == 408
        assert "408" in str(result.metadata) or "timed out" in result.metadata.get("error", "").lower() or result.metadata["error"] == "Request timed out"

    @pytest.mark.asyncio
    async def test_no_retry_on_zero_max_retries(self):
        """With max_retries=0, should fail immediately."""
        from huginn.scraper import Scraper
        mock_browser = AsyncMock()
        mock_browser.new_context.return_value = AsyncMock()
        mock_browser.new_page.return_value = AsyncMock()
        mock_browser.navigate.side_effect = asyncio.TimeoutError("timed out")

        scraper = Scraper(mock_browser)
        result = await scraper.scrape("https://example.com", max_retries=0)

        assert result.metadata["status_code"] == 408
        assert mock_browser.navigate.call_count == 1


class TestScrapeRequestMaxRetries:
    """Test that ScrapeRequest model accepts max_retries."""

    def test_default_max_retries(self):
        from huginn.models import ScrapeRequest
        req = ScrapeRequest(url="https://example.com")
        assert req.max_retries == 2

    def test_custom_max_retries(self):
        from huginn.models import ScrapeRequest
        req = ScrapeRequest(url="https://example.com", max_retries=0)
        assert req.max_retries == 0

    def test_max_retries_validation(self):
        import pydantic

        from huginn.models import ScrapeRequest
        with pytest.raises(pydantic.ValidationError):
            ScrapeRequest(url="https://example.com", max_retries=10)

class TestRenderMode:
    """Test RenderMode enum and detection logic."""

    def test_render_mode_enum_values(self):
        assert RenderMode.AUTO == "auto"
        assert RenderMode.FULL == "full"
        assert RenderMode.LIGHT == "light"
        assert RenderMode.STARSEARCH == "starsearch"

    def test_detect_static_headers(self):
        """Static HTML headers should suggest LIGHT rendering."""
        headers = {
            "content-type": "text/html",
            "server": "nginx",
            "content-length": "45230",
        }
        mode = detect_render_mode(url="https://example.com", headers=headers)
        assert mode == RenderMode.LIGHT

    def test_detect_js_framework_headers(self):
        """JS framework headers should suggest FULL rendering."""
        headers = {
            "content-type": "text/html",
            "x-nextjs-cache": "hit",
            "server": "Vercel",
        }
        mode = detect_render_mode(url="https://example.com", headers=headers)
        assert mode == RenderMode.FULL

    def test_detect_vite_headers(self):
        """Vite dev server suggests JS-heavy page."""
        headers = {
            "content-type": "text/html",
            "x-powered-by": "Express",
            "server": "Vite",
        }
        mode = detect_render_mode(url="https://example.com", headers=headers)
        assert mode == RenderMode.FULL

    def test_detect_cloudflare_headers(self):
        """Cloudflare-protected pages likely need full browser."""
        headers = {
            "content-type": "text/html",
            "server": "cloudflare",
            "cf-ray": "abc123-DFW",
        }
        mode = detect_render_mode(url="https://example.com", headers=headers)
        assert mode == RenderMode.FULL

    def test_detect_small_content_suggests_js(self):
        """Very small HTML response likely needs JS to render."""
        headers = {
            "content-type": "text/html",
            "content-length": "512",
        }
        mode = detect_render_mode(url="https://example.com", headers=headers)
        assert mode == RenderMode.FULL

    def test_detect_pdf_content_type(self):
        """PDF content type should bypass rendering."""
        headers = {
            "content-type": "application/pdf",
        }
        mode = detect_render_mode(url="https://example.com/doc.pdf", headers=headers)
        assert mode == RenderMode.FULL

    def test_detect_force_full(self):
        """When render_mode=FULL, always use full rendering."""
        headers = {"content-type": "text/html", "content-length": "45230"}
        mode = detect_render_mode(url="https://example.com", headers=headers, force=RenderMode.FULL)
        assert mode == RenderMode.FULL

    def test_detect_force_light(self):
        """When render_mode=LIGHT, always use lightweight rendering."""
        headers = {"content-type": "text/html", "x-nextjs-cache": "hit"}
        mode = detect_render_mode(url="https://example.com", headers=headers, force=RenderMode.LIGHT)
        assert mode == RenderMode.LIGHT

    def test_detect_js_url_patterns(self):
        """URLs that suggest JS apps (SPA routes) should use FULL."""
        headers = {"content-type": "text/html", "content-length": "32000"}
        # Hash-based routing suggests SPA
        mode = detect_render_mode(url="https://app.example.com/#/dashboard", headers=headers)
        assert mode == RenderMode.FULL


class TestLightweightScrape:
    """Test lightweight scraping path (httpx + markdownify)."""

    def test_render_mode_on_scrape_request(self):
        """ScrapeRequest should accept render_mode field."""
        from huginn.models import ScrapeRequest
        req = ScrapeRequest(url="https://example.com", render_mode="light")
        assert req.render_mode == "light"

    def test_render_mode_default_auto(self):
        """Default render_mode should be 'auto'."""
        from huginn.models import ScrapeRequest
        req = ScrapeRequest(url="https://example.com")
        assert req.render_mode == "auto"

    def test_render_mode_on_scrape_options(self):
        """ScrapeOptions should also accept render_mode."""
        from huginn.models import ScrapeOptions
        opts = ScrapeOptions(render_mode="full")
        assert opts.render_mode == "full"

    def test_explicit_starsearch_render_mode_is_accepted(self):
        from huginn.models import ScrapeRequest
        req = ScrapeRequest(url="https://example.com", render_mode="starsearch")
        assert req.render_mode == "starsearch"


class TestErrorClassification:
    """Test enhanced classify_error with text-pattern detection."""

    def test_captcha_detection(self):
        from huginn.scraper import classify_error
        assert classify_error(RuntimeError("Blocked by CAPTCHA")) == ("captcha", 403)
        assert classify_error(RuntimeError("recaptcha challenge")) == ("captcha", 403)
        assert classify_error(RuntimeError("Are you human?")) == ("captcha", 403)

    def test_paywall_detection(self):
        from huginn.scraper import classify_error
        assert classify_error(RuntimeError("Subscription required")) == ("paywall", 402)
        assert classify_error(RuntimeError("Login to view premium content")) == ("paywall", 402)

    def test_rate_limit_from_text(self):
        from huginn.scraper import classify_error
        assert classify_error(RuntimeError("429 Too Many Requests")) == ("rate_limited", 429)
        assert classify_error(RuntimeError("Server returned 503")) == ("server_error", 503)
        assert classify_error(RuntimeError("502 bad gateway")) == ("server_error", 502)
        assert classify_error(RuntimeError("504 gateway timeout")) == ("server_error", 504)


class TestBackoffArray:
    """Test retry backoff configuration."""

    def test_backoff_extended(self):
        from huginn.scraper import RETRY_BACKOFFS
        assert len(RETRY_BACKOFFS) == 6
        assert RETRY_BACKOFFS == [1, 2, 4, 8, 16, 32]


class TestScraperResilienceConstructor:
    """Test Scraper accepts rate_limiter and proxy_pool."""

    def test_constructor_accepts_optional_params(self):
        from huginn.scraper import Scraper
        scraper = Scraper(browser=None)
        assert scraper._rl is None
        assert scraper._proxy_pool == []

    def test_constructor_with_proxy_pool(self):
        from huginn.scraper import Scraper
        pool = [{"server": "http://proxy1:8080"}, {"server": "http://proxy2:8080"}]
        scraper = Scraper(browser=None, proxy_pool=pool)
        assert scraper._proxy_pool == pool


class TestStarSearchFailClosed:
    @pytest.mark.asyncio
    async def test_explicit_starsearch_mode_uses_daemon(self):
        from huginn.scraper import Scraper

        browser = MagicMock()
        browser.backend = "playwright"
        browser.allow_playwright_fallback = True
        browser.allow_private_network = False
        scraper = Scraper(browser)
        daemon_result = ScrapeData(
            markdown="# Example",
            metadata={
                "url": "https://starsearch-success.example.com",
                "status_code": 200,
            },
        )

        with patch("huginn.starsearch_scrape.tcp_addr", return_value="127.0.0.1:7676"), patch(
            "huginn.starsearch_scrape.scrape",
            AsyncMock(return_value=daemon_result),
        ) as daemon_scrape:
            result = await scraper.scrape(
                "https://starsearch-success.example.com",
                render_mode="starsearch",
            )

        assert result.markdown == "# Example"
        daemon_scrape.assert_awaited_once()
        browser.new_context.assert_not_called()

    @pytest.mark.asyncio
    async def test_explicit_starsearch_mode_never_falls_back(self):
        from huginn.scraper import Scraper

        browser = MagicMock()
        browser.backend = "playwright"
        browser.allow_playwright_fallback = True
        browser.allow_private_network = False
        scraper = Scraper(browser)

        with patch("huginn.starsearch_scrape.tcp_addr", return_value="127.0.0.1:7676"), patch(
            "huginn.starsearch_scrape.scrape",
            AsyncMock(side_effect=RuntimeError("daemon unavailable")),
        ):
            with pytest.raises(RuntimeError, match="daemon unavailable"):
                await scraper.scrape(
                    "https://starsearch-failure.example.com",
                    render_mode="starsearch",
                )

        browser.new_context.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_render_mode_has_typed_error(self):
        from huginn.scraper import Scraper, UnsupportedRenderModeError

        browser = MagicMock()
        browser.allow_private_network = False
        scraper = Scraper(browser)

        with pytest.raises(UnsupportedRenderModeError, match="expected one of"):
            await scraper.scrape(
                "https://invalid-render-mode.example.com",
                render_mode="not-a-renderer",
            )

    @pytest.mark.asyncio
    async def test_daemon_failure_does_not_fall_back_to_playwright(self):
        from huginn.scraper import Scraper

        browser = MagicMock()
        browser.backend = "starsearch"
        browser.allow_playwright_fallback = False
        browser.allow_private_network = False
        scraper = Scraper(browser)

        with patch("huginn.starsearch_scrape.tcp_addr", return_value="127.0.0.1:7676"), patch(
            "huginn.starsearch_scrape.scrape",
            AsyncMock(side_effect=RuntimeError("daemon unavailable")),
        ):
            with pytest.raises(RuntimeError, match="daemon unavailable"):
                await scraper.scrape("https://example.com", render_mode="full")

        browser.new_context.assert_not_called()

    @pytest.mark.asyncio
    async def test_unsupported_control_is_not_silently_weakened(self):
        from huginn.scraper import Scraper, UnsupportedStarSearchOptionError

        browser = MagicMock()
        browser.backend = "starsearch"
        browser.allow_playwright_fallback = False
        scraper = Scraper(browser)

        with pytest.raises(UnsupportedStarSearchOptionError, match="headers"):
            await scraper.scrape(
                "https://example.com",
                render_mode="full",
                headers={"X-Test": "value"},
            )

        browser.new_context.assert_not_called()


@pytest.mark.parametrize("landed", ["https://example.com/a", "https://example.com/b"])
async def test_http_error_belongs_to_the_page_that_gave_it(landed):
    from huginn.browser import BrowserManager
    from huginn.scraper import Scraper

    browser = BrowserManager()
    page = AsyncMock()
    page.goto.return_value = MagicMock(status=404, ok=False, url=landed)
    page.set_default_timeout = MagicMock()
    browser.new_context = AsyncMock()
    browser.new_page = AsyncMock(return_value=page)
    browser._is_challenge_page = AsyncMock(return_value=False)
    with patch("huginn.security.validate_public_url", AsyncMock()):
        data = await Scraper(browser).scrape("https://example.com/a", max_retries=0, render_mode="full")
    assert (data.metadata["status_code"], data.metadata["url"]) == (404, landed)
    assert data.metadata["source_url"] == "https://example.com/a"
    assert data.metadata["redirected"] is (landed != "https://example.com/a")


@pytest.mark.parametrize("landed", ["", "  ", "not a URL", "about:blank", None])
async def test_unusable_landing_address_is_not_reported(landed):
    from huginn.scraper import Scraper

    browser = AsyncMock(last_status_code=404, last_url=landed)
    browser.navigate.return_value = False
    data = await Scraper(browser).scrape("https://example.com/a", max_retries=0)
    assert (data.metadata["url"], data.metadata["redirected"]) == ("https://example.com/a", None)


async def test_two_navigations_keep_their_own_outcome():
    from huginn.browser import BrowserManager

    browser, gate = BrowserManager(), asyncio.Event()

    def page(status, url):
        return AsyncMock(goto=AsyncMock(return_value=MagicMock(status=status, ok=status < 400, url=url)), url=url)

    async def challenge(which):
        if which.url.endswith("/slow"):
            await gate.wait()
        return False

    browser._is_challenge_page = challenge

    async def visit(which):
        await browser.navigate(which, which.url)
        return browser.last_status_code, browser.last_url

    slow = asyncio.create_task(visit(page(404, "https://a.example/slow")))
    await asyncio.sleep(0)
    assert await visit(page(200, "https://b.example/")) == (200, "https://b.example/")
    gate.set()
    assert await slow == (404, "https://a.example/slow")


async def test_navigation_without_an_answer_does_not_show_that_of_another():
    from huginn.browser import BrowserManager

    browser, gate = BrowserManager(), asyncio.Event()
    browser._is_challenge_page = AsyncMock(return_value=False)

    async def no_answer(*_, **__):
        await gate.wait()

    slow = asyncio.create_task(browser.navigate(AsyncMock(goto=no_answer), "https://a.example/"))
    await asyncio.sleep(0)
    refused = MagicMock(status=429, ok=False, url="https://b.example/")
    await browser.navigate(AsyncMock(goto=AsyncMock(return_value=refused)), "https://b.example/")
    gate.set()
    assert await slow is False
    assert (browser.last_status_code, browser.last_url) == (0, "https://a.example/")


@pytest.mark.parametrize("formats", [["markdown"], ["metadata"]])
async def test_no_other_browser_asks_a_site_that_wants_fewer_requests(monkeypatch, formats):
    async def refused(addr, url, *, navigation, **_):
        navigation.update(asked=True, final_url=url, status=429, blank=False)
        return "<main><p>Too many requests. Slow down.</p></main>", None, {}

    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", refused)
    monkeypatch.setattr(Scraper, "_postprocess_result", AsyncMock(side_effect=RuntimeError("broken")))
    browser = MagicMock(backend="starsearch", allow_playwright_fallback=True, allow_private_network=False)
    browser.new_context = AsyncMock()
    with pytest.raises(RuntimeError):
        await Scraper(browser, CircuitBreaker()).scrape("https://busy.example/", [OutputFormat(f) for f in formats])
    browser.new_context.assert_not_called()
