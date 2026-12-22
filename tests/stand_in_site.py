"""A stand-in for the web, at the two edges where Huginn reaches it.

One is the StarSearch daemon that loads a page, the other a direct download.
Everything above them is the real code: formats, selectors, bot checks,
statuses, the circuit breaker and the Markdown.
"""

import functools
import inspect
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import aiohttp
import pytest

from huginn import (
    circuit_breaker,
    documents,
    domain_rate_limiter,
    security,
    selector_memory,
    starsearch_scrape,
)

EGRESS = {
    "gateway_enforced": True, "mode": "direct", "upstream_scheme": None, "upstream_identity": None, "resolution": "local_frozen",
}
# A wall that answers 200, as many do.
BOT_CHECK = (200, "<html><head><title>One moment</title></head><body><p>Verify you are human</p></body></html>")


def article(title: str, *paragraphs: str) -> str:
    body = "".join(f"<p>{text}</p>" for text in paragraphs)
    return f"<html><head><title>{title}</title></head><body><main><h1>{title}</h1>{body}</main></body></html>"


class Site:
    """The pages by address: HTML, or a status with HTML. Any other address is a 404.

    *files* holds what a direct download gives, and *moved* where an address leads.
    """

    def __init__(self):
        self.pages: dict[str, str | tuple[int, str] | Exception] = {}
        self.files: dict[str, bytes | tuple[int, bytes] | Exception] = {}
        self.moved: dict[str, str] = {}
        self.visits: list[str] = []
        self.downloads: list[str] = []

    async def load(self, url, navigation):
        self.visits.append(url)
        url = self.moved.get(url, url)
        page = self.pages.get(url, (404, article("Not found", "This page does not exist.")))
        if isinstance(page, Exception):
            raise page
        status, html = page if isinstance(page, tuple) else (200, page)
        navigation.update(final_url=url, status=status)
        return html, None, EGRESS

    def download(self, url):
        """The status, the headers and the body that a server gives."""
        self.downloads.append(url)
        if url in self.moved:
            return 301, {"Location": self.moved[url]}, b""
        answer = self.files.get(url) or self.pages.get(url) or (404, b"")
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return status, {}, body.encode() if isinstance(body, str) else body


def like(real, fake):
    """*fake* behind the signature of *real*, of whose arguments it gets the ones that it names.

    So a call that the real function would refuse is refused here too.
    """
    signature, wanted = inspect.signature(real), inspect.signature(fake).parameters

    @functools.wraps(real)
    async def call(*args, **more):
        given = signature.bind(*args, **more)
        given.apply_defaults()
        return await fake(**{name: given.arguments[name] for name in wanted})

    return call


def _client_of(site):
    """aiohttp.ClientSession, as documents.py uses it, with *site* in the place of the network."""

    class Client:
        def __init__(self, *, connector, trust_env):
            self._connector = connector

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            await self._connector.close()

        @asynccontextmanager
        async def get(self, url, *, headers, allow_redirects):
            assert not allow_redirects, "a redirect that nobody checks"
            status, answered, body = site.download(url)

            async def iter_chunked(size):
                yield body

            yield SimpleNamespace(status=status, headers=answered, content=SimpleNamespace(iter_chunked=iter_chunked))

    return Client


def _public_name(host, port, family, kind):
    """socket.getaddrinfo, for which each name is a public server."""
    return [(socket.AF_INET, kind, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]


@pytest.fixture
def site(monkeypatch):
    found = Site()
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", like(starsearch_scrape._fetch_page, found.load))
    # Only for these two modules. Redirects and the check of each address stay the real ones.
    monkeypatch.setattr(documents, "aiohttp", SimpleNamespace(**{**vars(aiohttp), "ClientSession": _client_of(found)}))
    monkeypatch.setattr(security, "socket", SimpleNamespace(**{**vars(socket), "getaddrinfo": _public_name}))
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    monkeypatch.setattr(domain_rate_limiter, "_limiter", None)
    monkeypatch.setattr(selector_memory, "_selector_memory", None)
    return found


def links(*addresses: str, title: str = "Page") -> str:
    return f"<html><head><title>{title}</title></head><body><nav>{''.join(f'<a href={a!r}>x</a>' for a in addresses)}</nav><p>Text</p></body></html>"


def browser(allow_private_network: bool = True) -> MagicMock:
    """A browser manager that sends every page to the daemon."""
    return MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=allow_private_network)
