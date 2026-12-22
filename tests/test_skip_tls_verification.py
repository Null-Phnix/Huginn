"""Whether a certificate that is not valid stops a page, on each way Huginn reads one.

The server here is real and signs its own certificate. Chromium is a stand-in
that checks as Chromium does, by what its context was opened with.
"""

import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import AsyncMock, MagicMock

import pytest

from huginn import scraper as scraper_module
from huginn import state
from huginn.browser import BrowserManager
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import HuginnConfig
from huginn.domain_rate_limiter import DomainRateLimiter
from huginn.errors import CertificateInvalidError
from huginn.models import ScrapeOptions, ScrapeRequest
from huginn.routers import scrape as scrape_router
from huginn.scraper import Scraper
from tests.test_documents import pdf_bytes
from tests.test_starsearch_scrape import daemon_answering  # noqa: F401 - a fixture

REFUSED = {"ok": False, "error": "CertificateInvalid", "detail": "net::ERR_CERT_AUTHORITY_INVALID"}


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tls")
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert],
        check=True, capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


@pytest.fixture
def self_signed(certificate):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(pdf_bytes("Mine") if ".pdf" in self.path else b"<main><p>Mine</p></main>")

    class Server(HTTPServer):
        def handle_error(self, *_):
            pass  # A client that refuses the certificate hangs up.

    server = Server(("127.0.0.1", 0), Handler)
    server.socket = certificate.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{server.server_port}/page?token=Secret"
    server.shutdown()
    server.server_close()


class Chromium:
    """Opens contexts, and keeps what each was opened with. *on_open* may do something in between."""

    def __init__(self):
        self.opened: list[bool] = []
        self.on_open = AsyncMock()

    async def new_context(self, *, ignore_https_errors, **_):
        self.opened.append(ignore_https_errors)
        await self.on_open()
        page = MagicMock(add_init_script=AsyncMock(), evaluate=AsyncMock(return_value="text/html"))

        async def goto(url, **_):
            if not ignore_https_errors:
                raise RuntimeError(f"Page.goto: net::ERR_CERT_AUTHORITY_INVALID at {url}")
            return MagicMock(status=200, ok=True, url=url)

        page.goto = goto
        return MagicMock(new_page=AsyncMock(return_value=page), add_init_script=AsyncMock(), add_cookies=AsyncMock(), close=AsyncMock())


@pytest.fixture
def chromium():
    return Chromium()


@pytest.fixture
def browser(chromium, monkeypatch):
    """The real manager with its Playwright side on the stand-in. Reading a loaded page is not the point here."""
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    manager = BrowserManager()
    manager._browser = chromium
    manager.allow_private_network = True
    manager._is_challenge_page = AsyncMock(return_value=False)
    manager.extract_content = AsyncMock(return_value={"title": "Mine"})
    manager.to_markdown = AsyncMock(return_value="# Mine")
    monkeypatch.setattr(state, "_state", state.AppState(browser=manager))
    monkeypatch.setattr(scraper_module, "RETRY_BACKOFFS", [0])
    return manager


async def _ask(url, **options):
    return await scrape_router._do_scrape(ScrapeRequest(url=url, **options), HuginnConfig())


def test_the_check_is_on_unless_the_caller_turns_it_off():
    for options in (ScrapeRequest(url="https://example.com"), ScrapeOptions()):
        assert options.skip_tls_verification is False
    assert ScrapeRequest(url="https://example.com", skipTlsVerification=True).skip_tls_verification is True


@pytest.mark.parametrize("mode", ["auto", "full"])
async def test_playwright_reads_a_self_signed_site_only_when_asked_to(self_signed, browser, chromium, mode):
    refused = await _ask(self_signed, render_mode=mode)

    assert (refused.success, refused.error_code) == (False, "ssl_error")
    assert refused.error.startswith("The site's certificate is not valid, so the page was not loaded (net::ERR_CERT_AUTHORITY_INVALID)")
    assert refused.error.endswith("Send skip_tls_verification: true to read it without the check")
    assert "Secret" not in refused.error
    assert chromium.opened == [False]  # It is not tried again.

    read = await _ask(self_signed, render_mode=mode, skip_tls_verification=True)

    assert (read.success, read.data.markdown) == (True, "# Mine")


WHAT_CAN = "render_mode light can skip the check, and so can render_mode full on a server without StarSearch"


@pytest.mark.parametrize("mode", ["auto", "full", "starsearch"])
@pytest.mark.parametrize("may_step_in", [True, False])
async def test_starsearch_says_that_it_always_checks(
    self_signed, browser, chromium, daemon_answering, mode, may_step_in  # noqa: F811
):
    daemon = daemon_answering(REFUSED)
    browser._backend_name, browser.allow_playwright_fallback = "starsearch", may_step_in

    refused = await _ask(self_signed, render_mode=mode, skip_tls_verification=True)

    assert (refused.error_code, daemon.sessions, chromium.opened) == ("ssl_error", 1, [])
    assert "StarSearch always checks certificates" in refused.error
    assert refused.error.endswith(WHAT_CAN)


@pytest.mark.parametrize("backend", ["playwright", "starsearch"])
async def test_light_reads_a_self_signed_site_only_when_asked_to(self_signed, browser, chromium, backend):
    browser._backend_name, browser.allow_playwright_fallback = backend, backend == "playwright"

    refused = await _ask(self_signed, render_mode="light")

    assert (refused.success, refused.error_code) == (False, "ssl_error")
    assert refused.error.endswith("Send skip_tls_verification: true to read it without the check")

    read = await _ask(self_signed, render_mode="light", skip_tls_verification=True)

    assert (read.success, read.data.markdown, chromium.opened) == (True, "Mine", []), read.error


@pytest.mark.parametrize("cookies", [None, {"a": "b"}])  # With a cookie it goes through the browser.
async def test_a_pdf_is_read_without_the_check_only_when_asked_to(self_signed, browser, chromium, cookies):
    paper = self_signed.partition("/page")[0] + "/paper.pdf"

    refused = await _ask(paper, cookies=cookies)
    read = await _ask(paper, cookies=cookies, skip_tls_verification=True)

    assert (refused.success, refused.error_code) == (False, "ssl_error")
    assert "Mine" in read.data.markdown and "## Page 1" in read.data.markdown
    assert chromium.opened == ([False, True] if cookies else [False])


async def test_a_request_without_the_check_does_not_turn_it_off_for_another(browser, chromium):
    scraper = Scraper(browser, CircuitBreaker(), DomainRateLimiter())

    async def the_other_one_runs_and_this_one_breaks():
        chromium.on_open = AsyncMock()
        await scraper.scrape("https://127.0.0.2/lax", render_mode="full", skip_tls_verification=True)
        raise RuntimeError("The browser closed the page")

    chromium.on_open = the_other_one_runs_and_this_one_breaks

    with pytest.raises(CertificateInvalidError):
        await scraper.scrape("https://127.0.0.1/strict", render_mode="full")

    assert chromium.opened == [False, True, False]  # The strict one's second try is strict too.


async def test_a_page_keeps_its_own_status_while_another_page_is_loaded(browser):
    scraper = Scraper(browser, CircuitBreaker(), DomainRateLimiter())

    async def another_page_answers_503(*_args, **_options):
        browser.last_status_code = 503

    browser.smart_wait = another_page_answers_503

    page = await scraper.scrape("https://127.0.0.1/", render_mode="full", wait_for=1, skip_tls_verification=True)

    assert page.metadata["status_code"] == 200
