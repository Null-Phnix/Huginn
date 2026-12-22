"""The name Huginn gives itself to a site, on each way it asks one."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock

import httpx
import pytest

from huginn import __version__, official
from huginn.browser import BrowserManager
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import HuginnConfig
from huginn.documents import fetch_file
from huginn.domain_rate_limiter import DomainRateLimiter
from huginn.scraper import Scraper

NAME = f"Huginn/{__version__}"


@pytest.fixture
def visitors():
    """A site on this machine, and the User-Agent of each request it got."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.answer()

        def do_HEAD(self):
            self.answer()

        def answer(self):
            seen.append(self.headers["User-Agent"])
            body = b"<main><p>" + b"Cats purr. " * 50 + b"</p></main>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", seen
    server.shutdown()
    server.server_close()


@pytest.fixture(params=[None, "ops@example.org", "https://ops.example/bot"])
def contact(request, monkeypatch):
    for setting in ("CONTACT", "API_CONTACT", "USER_AGENT"):
        monkeypatch.delenv(f"HUGINN_{setting}", raising=False)
    if request.param:
        monkeypatch.setenv("HUGINN_CONTACT", request.param)
    return request.param


async def test_every_direct_request_gives_the_name_and_only_the_contact_that_was_set(visitors, contact):
    address, seen = visitors
    browser = MagicMock(backend="playwright", allow_private_network=True)
    scraper = Scraper(browser, CircuitBreaker(), DomainRateLimiter())

    await scraper.scrape(address, render_mode="light")
    await scraper.close()
    await fetch_file(address, allow_private=True)

    assert len(seen) == 3  # The two of a light scrape, and a download.
    assert set(seen) == {f"{NAME} ({contact})" if contact else NAME}
    assert BrowserManager(config=HuginnConfig().browser).user_agent == seen[0]


async def test_a_contact_cannot_add_a_header(visitors, monkeypatch):
    address, seen = visitors
    monkeypatch.setenv("HUGINN_CONTACT", "a\r\nX-Key: (b)é")

    await fetch_file(address, allow_private=True)

    assert seen == [f"{NAME} (aX-Key: b)"]


@pytest.mark.parametrize(("for_apis", "told"), [("", "ops@example.org"), ("api@example.org", "api@example.org")])
async def test_an_official_api_gets_its_own_contact_or_the_general_one(monkeypatch, for_apis, told):
    seen = []
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: seen.append(request.headers["User-Agent"]) or httpx.Response(200))
    monkeypatch.setattr(official.httpx, "AsyncClient", lambda **options: real(**{**options, "transport": transport}))
    monkeypatch.setenv("HUGINN_CONTACT", "ops@example.org")
    monkeypatch.setenv("HUGINN_API_CONTACT", for_apis)

    await official._get("https://api.example/")

    assert seen[0].startswith(NAME) and seen[0].endswith(f"; {told})")
