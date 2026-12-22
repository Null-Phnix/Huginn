"""A stand-in for the web, at the two edges where Huginn reaches it.

One is the StarSearch daemon that loads a page, the other a direct download.
Everything above them is the real code: formats, selectors, bot checks,
statuses, the circuit breaker and the Markdown.
"""

from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest

from huginn import (
    circuit_breaker,
    documents,
    domain_rate_limiter,
    selector_memory,
    starsearch_scrape,
)
from huginn.documents import FetchedFile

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
        self.read: list[str] = []  # Where the downloads led to

    async def load(self, addr, url, *, navigation, **_):
        self.visits.append(url)
        url = self.moved.get(url, url)
        page = self.pages.get(url, (404, article("Not found", "This page does not exist.")))
        if isinstance(page, Exception):
            raise page
        status, html = page if isinstance(page, tuple) else (200, page)
        navigation.update(final_url=url, status=status)
        return html, None, EGRESS

    async def download(self, url, allow_private, max_bytes, *_):
        await self._refuse_private(url, allow_private)
        self.downloads.append(url)
        url = self.moved.get(url, url)
        await self._refuse_private(url, allow_private)
        self.read.append(url)
        answer = self.files.get(url) or self.pages.get(url) or (404, b"")
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return FetchedFile(url, status, body.encode() if isinstance(body, str) else body)

    @staticmethod
    async def _refuse_private(url, allow_private):
        """The real check, for an address that needs no name server."""
        if urlsplit(url).hostname.replace(".", "").isdigit():
            await documents.resolve_public_url_target(url, allow_private=allow_private)


@pytest.fixture
def site(monkeypatch):
    found = Site()
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", found.load)
    monkeypatch.setattr(documents, "_follow", found.download)
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    monkeypatch.setattr(domain_rate_limiter, "_limiter", None)
    monkeypatch.setattr(selector_memory, "_selector_memory", None)
    return found


def links(*addresses: str, title: str = "Page") -> str:
    return f"<html><head><title>{title}</title></head><body><nav>{''.join(f'<a href={a!r}>x</a>' for a in addresses)}</nav><p>Text</p></body></html>"


def browser(allow_private_network: bool = True) -> MagicMock:
    """A browser manager that sends every page to the daemon."""
    return MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=allow_private_network)
