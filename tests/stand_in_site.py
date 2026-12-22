"""A stand-in for the web, at the edge where Huginn asks the StarSearch daemon for a page.

Everything above that edge is the real code: formats, selectors, bot checks,
statuses, the circuit breaker and the Markdown.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from huginn import circuit_breaker, domain_rate_limiter, scraper, selector_memory, starsearch_scrape

EGRESS = {
    "gateway_enforced": True, "mode": "direct", "upstream_scheme": None, "upstream_identity": None, "resolution": "local_frozen",
}
# A wall that answers 200, as many do.
BOT_CHECK = (200, "<html><head><title>One moment</title></head><body><p>Verify you are human</p></body></html>")


def article(title: str, *paragraphs: str) -> str:
    body = "".join(f"<p>{text}</p>" for text in paragraphs)
    return f"<html><head><title>{title}</title></head><body><main><h1>{title}</h1>{body}</main></body></html>"


class Site:
    """The pages by address: HTML, or a status with HTML. Any other address is a 404."""

    def __init__(self):
        self.pages: dict[str, str | tuple[int, str]] = {}
        self.visits: list[str] = []

    async def load(self, addr, url, *, navigation, **_):
        self.visits.append(url)
        page = self.pages.get(url, (404, article("Not found", "This page does not exist.")))
        status, html = page if isinstance(page, tuple) else (200, page)
        navigation.update(final_url=url, status=status)
        return html, None, EGRESS


@pytest.fixture
def site(monkeypatch):
    found = Site()
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", found.load)
    # An empty page may be a PDF, and the file is then asked for directly.
    monkeypatch.setattr(scraper, "fetch_pdf", AsyncMock(return_value=None))
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    monkeypatch.setattr(domain_rate_limiter, "_limiter", None)
    monkeypatch.setattr(selector_memory, "_selector_memory", None)
    return found


def browser() -> MagicMock:
    """A browser manager that sends every page to the daemon."""
    return MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=True)
