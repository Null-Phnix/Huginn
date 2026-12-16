"""PDFs are read from the file itself, with the same network rules as a page."""

from unittest.mock import AsyncMock, MagicMock

import fitz
import pytest
from aiohttp import web

from huginn import documents
from huginn import scraper as scraper_module
from huginn.documents import DocumentError, fetch_file, fetch_pdf, read_pdf
from huginn.models import OutputFormat, ScrapeData
from huginn.scraper import Scraper
from huginn.starsearch_scrape import StarSearchEmptyPageError


def pdf_bytes(*pages, title="", password=None):
    document = fitz.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text)
    document.set_metadata({"title": title})
    lock = {"encryption": fitz.PDF_ENCRYPT_AES_256, "user_pw": password, "owner_pw": password}
    return document.tobytes(**(lock if password else {}))


class TestReadPdf:
    def test_each_page_has_its_own_heading(self):
        pdf = read_pdf(pdf_bytes("Alpha", "Beta", title="Report"), "https://x.example/r.pdf")
        assert pdf.markdown == "## Page 1\n\nAlpha\n\n## Page 2\n\nBeta"
        assert (pdf.title, pdf.page_count) == ("Report", 2)

    def test_untitled_file_is_named_after_its_address(self):
        assert read_pdf(pdf_bytes("A"), "https://x.example/my%20file.pdf").title == "my file.pdf"

    def test_page_without_text_is_reported(self):
        assert read_pdf(pdf_bytes("Alpha", ""), "https://x.example/r.pdf").pages_without_text == [2]

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            (pdf_bytes(""), "no text layer"),
            (pdf_bytes("secret", password="pw"), "locked"),
            (b"%PDF-1.7 nothing else", "damaged|no text"),
        ],
    )
    def test_unreadable_pdf_says_why(self, body, reason):
        with pytest.raises(DocumentError, match=reason):
            read_pdf(body, "https://x.example/r.pdf")


@pytest.fixture
async def site():
    """A loopback site: /go redirects to the PDF, /out redirects to a private address."""
    async def pdf(_):
        return web.Response(body=pdf_bytes("Alpha"), content_type="application/pdf")

    async def redirect(request):
        raise web.HTTPFound("/r.pdf")

    async def loop(request):
        raise web.HTTPFound("/loop")

    async def page(_):
        return web.Response(text="<p>hello</p>", content_type="text/html")

    app = web.Application()
    app.add_routes([web.get("/r.pdf", pdf), web.get("/go", redirect), web.get("/loop", loop), web.get("/page", page)])
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    yield f"http://127.0.0.1:{server._server.sockets[0].getsockname()[1]}"
    await runner.cleanup()


class TestFetch:
    async def test_redirect_is_followed_and_reported(self, site):
        fetched, pdf = await fetch_pdf(f"{site}/go", allow_private=True)
        assert fetched.url == f"{site}/r.pdf"
        assert "Alpha" in pdf.markdown

    async def test_other_content_is_not_a_pdf(self, site):
        assert await fetch_pdf(f"{site}/page", allow_private=True) is None

    async def test_endless_redirect_stops(self, site):
        with pytest.raises(DocumentError, match="redirects"):
            await fetch_file(f"{site}/loop", allow_private=True)

    async def test_large_file_stops(self, site):
        with pytest.raises(DocumentError, match="larger"):
            await fetch_file(f"{site}/r.pdf", allow_private=True, max_bytes=10)

    async def test_private_address_is_refused(self, site):
        with pytest.raises(ValueError, match="SSRF"):
            await fetch_file(f"{site}/r.pdf")

    async def test_redirect_to_a_private_address_is_refused(self, site, monkeypatch):
        """The first hop is allowed, so only the check on the second hop can refuse."""
        real = documents.resolve_public_url_target

        async def first_hop_allowed(url, *, allow_private):
            return await real(url, allow_private=url.endswith("/go"))

        monkeypatch.setattr(documents, "resolve_public_url_target", first_hop_allowed)
        with pytest.raises(ValueError, match="SSRF"):
            await fetch_file(f"{site}/go")


@pytest.fixture
def scrape(monkeypatch):
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    browser = MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=True)
    browser_fetch = AsyncMock(side_effect=lambda url, **_: (_ for _ in ()).throw(StarSearchEmptyPageError(url, None, 200)))
    monkeypatch.setattr("huginn.starsearch_scrape.scrape", browser_fetch)

    async def run(url, **kwargs):
        return await Scraper(browser).scrape(url, formats=[OutputFormat.MARKDOWN], max_retries=0, **kwargs)

    run.browser_fetch = browser_fetch
    return run


class TestScraper:
    async def test_pdf_address_skips_the_browser(self, scrape, site):
        data = await scrape(f"{site}/r.pdf")
        assert "Alpha" in data.markdown
        assert data.metadata["render_mode"] == "document"
        scrape.browser_fetch.assert_not_called()

    async def test_blank_page_that_is_a_pdf_is_read(self, scrape, site):
        data = await scrape(f"{site}/go")
        assert "Alpha" in data.markdown
        assert data.metadata["source_url"] == f"{site}/go"

    async def test_blank_page_that_is_no_pdf_stays_an_error(self, scrape, site):
        with pytest.raises(StarSearchEmptyPageError):
            await scrape(f"{site}/page")

    async def test_blank_bot_wall_is_reported_as_one(self, scrape, site):
        wall = ScrapeData(markdown="", metadata={"blocked_by": "proof-of-work", "status_code": 403})
        scrape.browser_fetch.side_effect = None
        scrape.browser_fetch.return_value = wall
        assert (await scrape(f"{site}/page")).metadata["blocked_by"] == "proof-of-work"

    @pytest.mark.parametrize("option", [{"proxy": {"server": "http://p.example:1"}}, {"cookies": {"a": "b"}}])
    async def test_proxy_and_cookies_stay_on_the_browser_route(self, scrape, site, monkeypatch, option):
        direct = AsyncMock()
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        with pytest.raises(StarSearchEmptyPageError):
            await scrape(f"{site}/r.pdf", **option)
        direct.assert_not_called()
