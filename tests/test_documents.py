"""PDFs are read from the file itself, with the same network rules as a page."""

import asyncio
import os
import socket
import subprocess
import sys
import time
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import fitz
import pytest
from aiohttp import web
from httpx import ASGITransport, AsyncClient

from huginn import documents
from huginn import scraper as scraper_module
from huginn.api import create_app
from huginn.circuit_breaker import CircuitBreaker
from huginn.config import HuginnConfig
from huginn.documents import (
    DocumentError,
    DocumentFetchError,
    FetchedFile,
    UnsupportedDocumentFormatError,
    UnsupportedDocumentOptionError,
    fetch_file,
    fetch_pdf,
    read_pdf,
)
from huginn.errors import StarSearchError
from huginn.models import ErrorCode, OutputFormat, ScrapeData
from huginn.scraper import Scraper, UnsupportedStarSearchOptionError
from huginn.starsearch_scrape import FileDownloadError, StarSearchEmptyPageError
from huginn.state import get_state
from huginn.utils import _map_exception_to_error_code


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
    async def test_each_page_has_its_own_heading(self):
        pdf = await read_pdf(pdf_bytes("Alpha", "Beta", title="Report"), "https://x.example/r.pdf")
        assert pdf.markdown == "## Page 1\n\nAlpha\n\n## Page 2\n\nBeta"
        assert (pdf.title, pdf.page_count) == ("Report", 2)

    async def test_untitled_file_is_named_after_its_address(self):
        assert (await read_pdf(pdf_bytes("A"), "https://x.example/my%20file.pdf")).title == "my file.pdf"

    async def test_page_without_text_is_reported(self):
        pdf = await read_pdf(pdf_bytes("Alpha", "", "Gamma"), "https://x.example/r.pdf")
        assert pdf.pages_without_text == [2]
        assert pdf.markdown == "## Page 1\n\nAlpha\n\n## Page 2\n\n[No text on this page]\n\n## Page 3\n\nGamma"

    async def test_links_are_listed_once(self):
        document = fitz.open(stream=pdf_bytes("Alpha", "Beta"))
        for page in document:
            page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(0, 0, 9, 9), "uri": "https://a.example/"})
        assert (await read_pdf(document.tobytes(), "https://x.example/r.pdf")).links == ["https://a.example/"]

    async def test_link_with_a_password_is_left_out(self, reader):
        answer = {"title": "", "pages": ["x"], "links": ["https://alice:Secret@a.example/", "https://", "https://bad host.example/", "https://b.example/"]}
        reader(f"import json, sys; json.dump({answer!r}, sys.stdout)")
        assert (await read_pdf(b"", "u")).links == ["https://b.example/"]

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            (pdf_bytes(""), "no text layer"),
            (pdf_bytes("secret", password="pw"), "locked"),
            (b"%PDF-1.7 nothing else", "damaged|no text"),
        ],
    )
    async def test_unreadable_pdf_says_why(self, body, reason):
        with pytest.raises(DocumentError, match=reason):
            await read_pdf(body, "https://x.example/r.pdf")


class TestIsPdf:
    @pytest.mark.parametrize("prefix", [b"", b"\xef\xbb\xbf", b"\r\n\r\n", b"<b>Warning</b>: header sent\n"])
    def test_stray_bytes_before_the_header_are_allowed(self, prefix):
        assert FetchedFile("u", 200, prefix + pdf_bytes("Alpha")).is_pdf

    @pytest.mark.parametrize(
        "body",
        [
            b"<html><body>A file starts with <code>%PDF-1.7</code></body></html>",
            b"<pre>\n%PDF-1.7\nstartxref\n9\n%%EOF\n</pre></html>",
            b"The header is %PDF-1.7 and then the version.",
        ],
    )
    def test_page_about_the_header_is_not_a_pdf(self, body):
        assert not FetchedFile("u", 200, body).is_pdf


@pytest.fixture
def reader(monkeypatch, tmp_path):
    """Put another program in the place of the PDF reader."""
    def install(program):
        path = tmp_path / "reader.py"
        path.write_text(program)
        monkeypatch.setattr(documents, "_READER", path)

    return install


def small_file_with_much_text(megabytes):
    """A PDF of one page whose text packs very well."""
    pack = zlib.compressobj(9)
    line = b"BT /F 8 Tf 40 700 Td (some words to read here again and again) Tj ET\n"
    text = b"".join(pack.compress(line * 14_000) for _ in range(megabytes)) + pack.flush()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents 4 0 R/Resources<</Font<</F 5 0 R>>>>>>",
        b"<</Length %d/Filter/FlateDecode>>stream\n%b\nendstream" % (len(text), text),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    body = b"".join(b"%d 0 obj\n%b\nendobj\n" % numbered for numbered in enumerate(objects, 1))
    return b"%PDF-1.4\n" + body + b"trailer<</Size 6/Root 1 0 R>>\n%%EOF"


@pytest.mark.skipif(sys.platform != "linux", reason="Only Linux can limit the memory of a process this way")
class TestReaderMemory:
    async def test_small_file_that_takes_much_memory_is_refused_and_says_so(self, monkeypatch):
        monkeypatch.setattr(documents, "READER_MEMORY_MB", 300)
        file = small_file_with_much_text(100)
        assert len(file) < 1_000_000
        with pytest.raises(DocumentError, match="needs more memory than the 300 MB that Huginn gives a PDF"):
            await read_pdf(file, "u", timeout=100)

    @pytest.mark.parametrize(("before", "says"), [
        ("def refuse(*_): raise OSError('no'); resource.setrlimit = refuse", "the system did not limit the memory"),
        ("resource.setrlimit(resource.RLIMIT_AS, (700 << 20, 700 << 20))", "Bread"),  # Less than was asked for, and nobody can raise it.
    ])
    def test_reader_works_only_with_a_limit_on_its_memory(self, before, says):
        program = f"import resource, sys\n{before.replace('; ', chr(10), 1)}\nfrom huginn import pdf_reader\npdf_reader.main(768)"
        done = subprocess.run([sys.executable, "-c", program], input=pdf_bytes("Bread"), capture_output=True, timeout=30)
        assert says in done.stdout.decode()

    async def test_long_document_is_read_with_a_third_of_the_limit(self, monkeypatch):
        monkeypatch.setattr(documents, "READER_MEMORY_MB", 256)
        pdf = await read_pdf(pdf_bytes(*(f"Page {n} " + "\nwords in a line" * 60 for n in range(400))), "u", timeout=100)
        assert pdf.page_count == 400 and "Page 399" in pdf.markdown


class TestReaderProcess:
    async def test_only_so_many_run_at_once(self, reader, tmp_path):
        log, go = tmp_path / "log", tmp_path / "go"
        log.touch()
        reader(
            "import json, os, sys, time\n"
            f"log = open({str(log)!r}, 'a', buffering=1)\n"
            "print('start', file=log)\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.01)\n"
            "print('end', file=log)\n"
            "json.dump({'title': '', 'pages': ['x'], 'links': []}, sys.stdout)\n"
        )

        async def first_ones_started():
            while len(log.read_text().split()) < documents.MAX_READERS:
                await asyncio.sleep(0.01)

        reads = asyncio.gather(*(read_pdf(b"", "u") for _ in range(6)))
        await asyncio.wait_for(first_ones_started(), 30)
        go.touch()  # The first readers wait for this, so they did run together.
        await reads
        running = peak = 0
        for line in log.read_text().split():
            running += 1 if line == "start" else -1
            peak = max(peak, running)
        assert (peak, running) == (documents.MAX_READERS, 0)

    async def test_real_pdfs_are_read_together(self, site):
        results = await asyncio.gather(*(fetch_pdf(f"{site}/r.pdf", allow_private=True) for _ in range(6)))
        assert [pdf.markdown for _, pdf in results] == ["## Page 1\n\nAlpha"] * 6

    @pytest.mark.parametrize("program", ["", "print('[]')", "print('[\"error\"]')", "print('{\"title\": \"\", \"links\": [1], \"pages\": [\"x\"]}')", "print('{}')", "print('{\"pages\": [\"x\"]}')", "print('{\"error\": {\"detail\": \"private\"}, \"title\": \"\", \"links\": [], \"pages\": [\"x\"]}')", "print('{\"error\": \"\", \"title\": \"\", \"links\": [], \"pages\": [\"x\"]}')"])
    async def test_broken_answer_of_the_reader_is_named(self, reader, program):
        reader(program)
        with pytest.raises(DocumentError, match="another shape"):
            await read_pdf(b"", "u")

    @pytest.mark.parametrize("pages", [[], "text", [1], ["", " "], None])
    async def test_answer_without_pages_is_no_document(self, reader, pages):
        answer = {"title": "", "links": [], "pages": pages}
        reader(f"import json, sys; json.dump({answer!r}, sys.stdout)")
        with pytest.raises(DocumentError, match="another shape|no text"):
            await read_pdf(b"", "u")

    async def test_waiting_for_a_reader_counts_toward_the_time_limit(self, reader, monkeypatch):
        monkeypatch.setattr(documents, "MAX_READERS", 1)
        reader("import time; time.sleep(60)")
        busy = asyncio.create_task(read_pdf(b"", "u", timeout=60))
        while not documents._readers().borrowed_tokens:
            await asyncio.sleep(0.01)
        with pytest.raises(DocumentError, match="No PDF reader was free"):
            await asyncio.wait_for(read_pdf(b"", "u", timeout=0.2), 20)
        busy.cancel()
        await asyncio.gather(busy, return_exceptions=True)
        assert documents._readers().borrowed_tokens == 0

    async def test_file_that_stops_the_reader_is_reported(self, reader):
        reader("import os; os.abort()")
        with pytest.raises(DocumentError, match="stopped"):
            await read_pdf(b"x" * 1_000_000, "u")

    async def test_file_that_takes_too_long_is_stopped(self, reader, tmp_path):
        reader(f"import os, time; open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid())); time.sleep(60)")
        began = time.monotonic()
        with pytest.raises(DocumentError, match="could not be read in"):
            await read_pdf(b"", "u", timeout=2)
        assert time.monotonic() - began < 20
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "pid").read_text()), 0)

    @pytest.mark.parametrize("stopped_by", ["its time limit", "the caller"])
    async def test_reader_stopped_while_it_writes_frees_its_place(self, reader, monkeypatch, stopped_by):
        """Nobody reads the pipe any more, and a killed process ends only when its pipe does."""
        monkeypatch.setattr(documents, "MAX_READERS", 1)
        reader("import sys, time\nwhile True: sys.stdout.write('x' * 1_000_000); time.sleep(0.02)")
        reading = asyncio.create_task(read_pdf(b"", "u", timeout=1 if stopped_by == "its time limit" else 60))
        await asyncio.sleep(1)
        if stopped_by == "the caller":
            reading.cancel()
        with pytest.raises((DocumentError, asyncio.CancelledError)):
            await asyncio.wait_for(asyncio.shield(reading), 60)
        reader("import json, sys; json.dump({'title': '', 'pages': ['x'], 'links': []}, sys.stdout)")
        assert (await asyncio.wait_for(read_pdf(b"", "u"), 60)).page_count == 1

    def test_using_huginn_loads_no_pdf_library_and_runs_the_script_once(self, tmp_path):
        """A worker that loads the caller's script again would do its work twice."""
        (tmp_path / "a.pdf").write_bytes(pdf_bytes("Alpha"))
        script = tmp_path / "script.py"
        script.write_text(
            "import asyncio, sys\n"
            "import huginn\n"
            "from huginn.documents import read_pdf\n"
            "open(sys.argv[2], 'a').write('ran ')\n"
            "pdf = asyncio.run(read_pdf(open(sys.argv[1], 'rb').read(), 'u', timeout=60))\n"
            "print(pdf.page_count, {'fitz', 'pymupdf'} & set(sys.modules))\n"
        )
        done = subprocess.run(
            [sys.executable, str(script), str(tmp_path / "a.pdf"), str(tmp_path / "runs")],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)},
        )
        assert done.stdout.split("\n")[-2] == "1 set()", done.stderr
        assert (tmp_path / "runs").read_text() == "ran "


@pytest.fixture
async def site():
    """A loopback site: /go redirects to the PDF, /out redirects to a private address."""
    async def pdf(_):
        return web.Response(body=pdf_bytes("Alpha"), content_type="application/pdf")

    async def scan(_):
        return web.Response(body=pdf_bytes(""), content_type="application/pdf")

    async def redirect(request):
        raise web.HTTPFound("/r.pdf")

    async def loop(request):
        raise web.HTTPFound("/loop")

    async def page(_):
        return web.Response(text="<p>hello</p>", content_type="text/html")

    async def down(_):
        return web.Response(status=503, body=b"%PDF-" + b"x" * 5_000)

    async def part(_):
        return web.Response(status=206, body=pdf_bytes("Old"), headers={"Content-Range": "bytes 0-9/99"})

    async def to_login(request):
        raise web.HTTPFound(f"http://alice:Secret@{request.host}/r.pdf")

    async def to_next(_):
        raise web.HTTPFound("next.pdf")

    async def to_signed(_):
        raise web.HTTPFound("/r.pdf?token=Secret")

    async def unchanged(_):
        return web.Response(status=304)

    async def to_down(_):
        raise web.HTTPFound("/down")

    async def to_nowhere(_):
        return web.Response(status=302)

    app = web.Application()
    app.add_routes([web.get("/scan.pdf", scan)])
    app.add_routes([web.get("/r.pdf", pdf), web.get("/go", redirect), web.get("/loop", loop), web.get("/page", page)])
    app.add_routes([web.get("/down", down), web.get("/304", unchanged)])
    app.add_routes([web.get("/to-down", to_down), web.get("/to-nowhere", to_nowhere)])
    app.add_routes([web.get("/part", part), web.get("/to-login", to_login)])
    app.add_routes([web.get("/files//v2/old.pdf", to_next), web.get("/files//v2/next.pdf", pdf)])
    app.add_routes([web.get("/signed", to_signed)])
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    yield f"http://127.0.0.1:{server._server.sockets[0].getsockname()[1]}"
    await runner.cleanup()


@pytest.mark.parametrize("charset", ["idna", "none-such", "undefined"])
def test_text_with_an_encoding_that_is_none_is_read_as_utf_8(charset):
    assert documents.FetchedFile("https://a.example/", 200, "Köln".encode(), f"text/html; charset={charset}").text == "Köln"


class TestFetch:
    async def test_redirect_is_followed_and_reported(self, site):
        fetched, pdf = await fetch_pdf(f"{site}/go", allow_private=True)
        assert fetched.url == f"{site}/r.pdf"
        assert "Alpha" in pdf.markdown

    async def test_redirect_keeps_the_empty_part_of_a_path(self, site):
        """The site has no page without it, so the second request shows which one was asked for."""
        fetched, _ = await fetch_pdf(f"{site}/files//v2/old.pdf", allow_private=True)
        assert fetched.url == f"{site}/files//v2/next.pdf"

    async def test_failed_download_repeats_neither_the_query_nor_the_library(self, monkeypatch):
        failed = AsyncMock(side_effect=OSError("https://a.example/?token=Secret"))
        monkeypatch.setattr(documents, "_follow", failed)
        with pytest.raises(DocumentFetchError, match="https://a.example/r.pdf: OSError") as info:
            await fetch_file("https://a.example/r.pdf?token=Secret")
        assert "Secret" not in str(info.value)

    async def test_other_content_is_not_a_pdf(self, site):
        assert await fetch_pdf(f"{site}/page", allow_private=True) is None

    @pytest.mark.parametrize(
        ("page", "said"),
        [("down", "/down: HTTP 503"), ("to-down", "/down: HTTP 503"), ("304", "HTTP 304"), ("to-nowhere", "HTTP 302"),
         ("part", "HTTP 206")],
    )
    async def test_answer_without_a_file_is_a_failed_download(self, site, monkeypatch, page, said):
        """The size limit must not hide the status, so the body of an error is not read."""
        monkeypatch.setattr(documents.fetch_file, "__kwdefaults__", {**fetch_file.__kwdefaults__, "max_bytes": 10})
        with pytest.raises(DocumentFetchError, match=said) as info:
            await fetch_pdf(f"{site}/{page}", allow_private=True)
        assert info.value.status == int(said[-3:])

    async def test_password_in_an_address_is_refused_and_not_repeated(self, site):
        for url in (site.replace("//", "//alice:Secret@") + "/r.pdf", f"{site}/to-login"):
            with pytest.raises(ValueError, match="user name or password") as info:
                await fetch_file(url, allow_private=True)
            assert "Secret" not in str(info.value)

    async def test_endless_redirect_stops(self, site):
        with pytest.raises(DocumentFetchError, match="redirects"):
            await fetch_file(f"{site}/loop", allow_private=True)

    async def test_large_file_stops(self, site):
        with pytest.raises(DocumentError, match="larger") as large_pdf:
            await fetch_file(f"{site}/r.pdf", allow_private=True, max_bytes=10)
        assert not isinstance(large_pdf.value, DocumentFetchError)
        with pytest.raises(DocumentFetchError, match="larger"):
            await fetch_file(f"{site}/page", allow_private=True, max_bytes=3)

    async def test_name_without_an_address_is_a_failed_download(self, monkeypatch):
        def no_address(*_):
            raise socket.gaierror("unknown")

        monkeypatch.setattr(socket, "getaddrinfo", no_address)
        with pytest.raises(DocumentFetchError, match="could not be resolved"):
            await fetch_file("https://gone.example/r.pdf")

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
    browser = MagicMock(backend="starsearch", last_status_code=None, allow_playwright_fallback=False, allow_private_network=True)
    browser_fetch = AsyncMock(side_effect=lambda url, **_: (_ for _ in ()).throw(StarSearchEmptyPageError(url, None, 200)))
    monkeypatch.setattr("huginn.starsearch_scrape.scrape", browser_fetch)

    async def run(url, formats=(OutputFormat.MARKDOWN,), **kwargs):
        # A breaker of its own, so one test cannot close the loopback host to the next.
        scraper = Scraper(browser, circuit_breaker=CircuitBreaker())
        return await scraper.scrape(url, formats=list(formats), max_retries=0, **kwargs)

    run.browser = browser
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

    @pytest.mark.parametrize("page", ["r.pdf", "go"])
    @pytest.mark.parametrize(
        ("option", "answer"),
        [
            ({"proxy": {"server": "http://p.example:1"}}, StarSearchEmptyPageError),
            ({"cookies": {"a": "b"}}, StarSearchEmptyPageError),
            ({"headers": {"X-Key": "v"}}, UnsupportedStarSearchOptionError),
        ],
    )
    async def test_proxy_cookies_and_headers_stay_off_the_direct_route(
        self, scrape, site, monkeypatch, page, option, answer
    ):
        direct = AsyncMock()
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        with pytest.raises(answer):
            await scrape(f"{site}/{page}", **option)
        direct.assert_not_called()

    async def test_headers_stay_off_the_direct_route_with_a_fallback_too(self, scrape, site, monkeypatch):
        direct = AsyncMock()
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        scrape.browser.allow_playwright_fallback = True
        await scrape(f"{site}/r.pdf", headers={"X-Key": "v"})
        direct.assert_not_called()
        scrape.browser.new_context.assert_called_once()

    @pytest.mark.parametrize("page", ["r.pdf", "go"])
    async def test_format_a_pdf_cannot_give_is_an_error(self, scrape, site, page):
        with pytest.raises(UnsupportedDocumentFormatError, match="not as screenshot, html") as info:
            await scrape(f"{site}/{page}", [OutputFormat.SCREENSHOT, OutputFormat.HTML])
        assert _map_exception_to_error_code(info.value) == ErrorCode.UNSUPPORTED_FORMAT

    @pytest.mark.parametrize("page", ["r.pdf", "go"])
    async def test_mixed_request_names_what_is_missing(self, scrape, site, page):
        data = await scrape(f"{site}/{page}", [OutputFormat.MARKDOWN, OutputFormat.SCREENSHOT])
        assert "Alpha" in data.markdown
        assert data.metadata["unsupported_formats"] == ["screenshot"]
        assert data.links is None

    async def test_other_formats_of_a_pdf(self, scrape, site):
        data = await scrape(f"{site}/r.pdf", [OutputFormat.PDF, OutputFormat.LINKS])
        assert "Alpha" in data.pdf_text
        assert (data.markdown, data.links) == (None, [])
        assert "unsupported_formats" not in data.metadata

    @pytest.mark.parametrize("page", ["r.pdf", "page"])
    async def test_failed_download_and_blank_page_are_both_told(self, scrape, site, monkeypatch, page):
        direct = AsyncMock(side_effect=DocumentFetchError("TLS failed", 403))
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        with pytest.raises(DocumentFetchError, match="no content to read. TLS failed") as info:
            await scrape(f"{site}/{page}")
        assert info.value.status == 403
        direct.assert_awaited_once()

    async def test_host_that_wants_rest_is_not_asked_through_the_browser(self, scrape, site, monkeypatch):
        monkeypatch.setattr(scraper_module, "fetch_pdf", AsyncMock(side_effect=DocumentFetchError("HTTP 429", 429)))
        with pytest.raises(DocumentFetchError, match="429"):
            await scrape(f"{site}/r.pdf")
        scrape.browser_fetch.assert_not_called()

    async def test_failed_download_does_not_hide_a_page_the_browser_read(self, scrape, site, monkeypatch):
        monkeypatch.setattr(scraper_module, "fetch_pdf", AsyncMock(side_effect=DocumentFetchError("TLS failed")))
        scrape.browser_fetch.side_effect = None
        scrape.browser_fetch.return_value = ScrapeData(markdown="page", metadata={"status_code": 200})
        assert (await scrape(f"{site}/r.pdf")).markdown == "page"

    @pytest.mark.parametrize("status", [404, 429, 503])
    async def test_empty_error_page_is_not_asked_for_again(self, scrape, site, monkeypatch, status):
        direct = AsyncMock()
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        scrape.browser_fetch.side_effect = StarSearchEmptyPageError(f"{site}/page", None, status)
        with pytest.raises(StarSearchEmptyPageError):
            await scrape(f"{site}/page")
        direct.assert_not_called()

    async def test_empty_refusal_is_final_with_a_fallback_too(self, scrape, site):
        scrape.browser.allow_playwright_fallback = True
        scrape.browser_fetch.side_effect = StarSearchEmptyPageError(f"{site}/page", None, 429)
        with pytest.raises(StarSearchEmptyPageError):
            await scrape(f"{site}/page")
        scrape.browser.new_context.assert_not_called()

    @pytest.mark.parametrize("page", ["r.pdf", "go"])
    @pytest.mark.parametrize("option", [{"actions": [{"type": "click", "selector": "a"}]}, {"include_tags": ["main"]}])
    async def test_pdf_has_nothing_to_click_or_select(self, scrape, site, page, option):
        with pytest.raises(UnsupportedDocumentOptionError, match="need a web page") as info:
            await scrape(f"{site}/{page}", **option)
        assert _map_exception_to_error_code(info.value) == ErrorCode.UNSUPPORTED_OPTION

    async def test_pdf_is_read_when_elements_are_only_left_out(self, scrape, site):
        assert "Alpha" in (await scrape(f"{site}/r.pdf", exclude_tags=["nav"])).markdown

    async def test_failed_direct_download_still_falls_back(self, scrape, site, monkeypatch):
        direct = AsyncMock(side_effect=DocumentFetchError("timed out"))
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        browser = scrape.browser
        browser.allow_playwright_fallback = True
        for name in ("new_context", "new_page", "extract_content", "to_markdown"):
            setattr(browser, name, AsyncMock())
        browser.extract_content.return_value = {"url": f"{site}/page"}
        browser.to_markdown.return_value = "read by the other browser"
        browser.last_status_code = 0
        browser.navigate = AsyncMock(return_value=True)
        assert (await scrape(f"{site}/page")).markdown == "read by the other browser"
        direct.assert_awaited_once()

        browser.navigate.return_value = False
        failed = (await scrape(f"{site}/page")).metadata
        assert "timed out" in failed["error"]
        assert failed["status_code"] == 500
        direct.side_effect = DocumentFetchError("HTTP 404", 404)
        assert (await scrape(f"{site}/page")).metadata["status_code"] == 404

    @pytest.mark.parametrize(("path", "text"), [("/r.pdf", "## Page 1\n\nAlpha"), ("/scan.pdf", None)])
    async def test_pdf_with_cookies_is_read_as_every_pdf_and_a_scan_gives_no_text(self, scrape, site, path, text):
        browser = scrape.browser
        browser.backend = "playwright"
        for name in ("new_context", "new_page", "extract_content", "to_markdown"):
            setattr(browser, name, AsyncMock())
        browser.new_page.return_value.evaluate.return_value = "application/pdf"
        browser.extract_content.return_value = {"url": f"{site}{path}"}
        browser.to_markdown.return_value = ""
        browser.navigate, browser.last_status_code = AsyncMock(return_value=True), 200
        page = await scrape(f"{site}{path}", cookies={"a": "b"})
        assert (page.markdown or None) == text

    async def test_empty_error_page_keeps_its_status_when_the_fallback_fails(self, scrape, site):
        browser = scrape.browser
        browser.allow_playwright_fallback = True
        scrape.browser_fetch.side_effect = StarSearchEmptyPageError(f"{site}/page", None, 404)
        browser.new_context, browser.new_page = AsyncMock(), AsyncMock()
        browser.navigate, browser.last_status_code = AsyncMock(return_value=False), 0
        assert (await scrape(f"{site}/page")).metadata["status_code"] == 404

    async def test_fault_after_a_refusal_opens_no_other_browser(self, scrape, site, monkeypatch):
        scrape.browser.allow_playwright_fallback = True
        scrape.browser_fetch.side_effect = None
        scrape.browser_fetch.return_value = ScrapeData(markdown="slow down", metadata={"status_code": 429})
        monkeypatch.setattr(Scraper, "_postprocess_result", AsyncMock(side_effect=RuntimeError("broken")))
        with pytest.raises(RuntimeError, match="broken"):
            await scrape(f"{site}/page")
        scrape.browser.new_context.assert_not_called()

    @pytest.mark.parametrize("options", [{"include_tags": ["main"]}, {"formats": [OutputFormat.HTML]}])
    async def test_secret_of_a_redirect_is_not_in_the_error(self, scrape, site, monkeypatch, options):
        monkeypatch.setattr(scraper_module, "looks_like_pdf_url", lambda url: True)
        with pytest.raises(DocumentError, match="/r.pdf is a PDF") as info:
            await scrape(f"{site}/signed", **options)
        assert "Secret" not in str(info.value)

    async def test_log_of_a_failed_download_names_only_the_host(self, scrape, site, monkeypatch, caplog):
        url = f"{site}/r.pdf?token=Secret"
        monkeypatch.setattr(scraper_module, "fetch_pdf", AsyncMock(side_effect=DocumentFetchError(f"no {url}")))
        with caplog.at_level("INFO"), pytest.raises(DocumentFetchError):
            await scrape(url)
        assert "No direct download from 127.0.0.1" in caplog.text
        assert "Secret" not in caplog.text

    @pytest.mark.parametrize("status", [429, 503])
    async def test_host_that_refuses_the_file_behind_a_viewer_is_left_alone(self, scrape, site, monkeypatch, status):
        monkeypatch.setattr(scraper_module, "fetch_pdf", AsyncMock(side_effect=DocumentFetchError("no", status)))
        scrape.browser.allow_playwright_fallback = True
        with pytest.raises(DocumentFetchError):
            await scrape(f"{site}/page")
        scrape.browser.new_context.assert_not_called()

    async def test_password_in_an_address_never_reaches_a_host_or_an_error(self, scrape, site):
        with pytest.raises(ValueError, match="user name or password") as info:
            await scrape(site.replace("//", "//alice:Secret@"))
        assert "Secret" not in str(info.value)
        scrape.browser_fetch.assert_not_called()

    @pytest.mark.parametrize("fallback", [False, True])
    @pytest.mark.parametrize("error", [DocumentError("no text layer"), ValueError("SSRF")])
    async def test_unreadable_pdf_and_refused_address_are_final(self, scrape, site, monkeypatch, fallback, error):
        monkeypatch.setattr(scraper_module, "fetch_pdf", AsyncMock(side_effect=error))
        scrape.browser.allow_playwright_fallback = fallback
        with pytest.raises(type(error), match=str(error)):
            await scrape(f"{site}/page")


class TestFileDownload:
    """An address the browser would save as a file is no page, and no other browser is asked."""

    @pytest.mark.parametrize("fallback", [False, True])
    @pytest.mark.parametrize("mode", ["auto", "starsearch"])
    async def test_refused_download_is_final_and_opens_no_other_browser(self, scrape, site, monkeypatch, fallback, mode):
        direct = AsyncMock()
        monkeypatch.setattr(scraper_module, "fetch_pdf", direct)
        scrape.browser.allow_playwright_fallback = fallback
        scrape.browser_fetch.side_effect = FileDownloadError(f"{site}/file")
        with pytest.raises(FileDownloadError, match="is a file download, not a page") as refused:
            await scrape(f"{site}/file", render_mode=mode)
        assert _map_exception_to_error_code(refused.value) == ErrorCode.FILE_DOWNLOAD
        scrape.browser_fetch.assert_awaited_once()
        scrape.browser.new_context.assert_not_called()
        # The file is not fetched to see what it is: it can be large.
        direct.assert_not_called()

    async def test_another_daemon_error_still_falls_back(self, scrape, site):
        browser = scrape.browser
        browser.allow_playwright_fallback = True
        scrape.browser_fetch.side_effect = StarSearchError("navigate", "NavigationFailed", "net::ERR_CONNECTION_RESET")
        for name in ("new_context", "new_page", "extract_content", "to_markdown"):
            setattr(browser, name, AsyncMock())
        browser.extract_content.return_value = {"url": f"{site}/page"}
        browser.to_markdown.return_value = "read by the other browser"
        browser.last_status_code = 0
        browser.navigate = AsyncMock(return_value=True)
        assert (await scrape(f"{site}/page")).markdown == "read by the other browser"
        browser.new_context.assert_awaited_once()

    async def test_pdf_address_is_read_as_a_document_and_never_reaches_the_browser(self, scrape, site):
        scrape.browser_fetch.side_effect = FileDownloadError(f"{site}/r.pdf")
        data = await scrape(f"{site}/r.pdf")
        assert "Alpha" in data.markdown
        assert data.metadata["render_mode"] == "document"
        scrape.browser_fetch.assert_not_called()

    async def test_blank_page_that_is_a_pdf_is_still_read_as_a_document(self, scrape, site):
        # The fixture's browser shows the viewer's empty page for /go, as Chromium does for a PDF.
        data = await scrape(f"{site}/go")
        assert "Alpha" in data.markdown
        assert data.metadata["render_mode"] == "document"

    @pytest.mark.parametrize("fallback", [False, True])
    async def test_refused_download_names_the_direct_download_that_failed_first(self, scrape, site, monkeypatch, fallback):
        failed = DocumentFetchError(f"Could not download {site}/r.pdf: HTTP 403", 403)
        monkeypatch.setattr(scraper_module, "fetch_pdf", AsyncMock(side_effect=failed))
        scrape.browser.allow_playwright_fallback = fallback
        scrape.browser_fetch.side_effect = FileDownloadError(f"{site}/r.pdf")
        with pytest.raises(FileDownloadError) as refused:
            await scrape(f"{site}/r.pdf")
        assert str(refused.value).endswith(f"Huginn's own download of it failed: Could not download {site}/r.pdf: HTTP 403")
        scrape.browser.new_context.assert_not_called()

    def test_a_file_download_does_not_count_against_the_host(self):
        assert scraper_module._host_answered(FileDownloadError("https://files.example/a.zip")) is True

    async def test_the_caller_gets_its_own_code_and_what_to_do(self, monkeypatch):
        address = "https://files.example/unique-refused-download.zip"
        asked = address + "?token=Secret"
        # The error holds the address as it was asked, with its query, as the scraper raises it.
        monkeypatch.setattr(Scraper, "scrape", AsyncMock(side_effect=FileDownloadError(asked)))
        monkeypatch.setattr(get_state(), "browser", MagicMock())
        app = create_app(HuginnConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            reply = await client.post("/v1/scrape", json={"url": asked})
        answer = reply.json()
        assert "Secret" not in reply.text
        assert answer["success"] is False
        assert answer["error_code"] == "file_download"
        assert answer["data"] is None
        assert answer["error"] == (
            f"{address} is a file download, not a page, so a scrape has nothing to read. "
            "To get the file, open a browser session with allow_downloads=true and go to the address, "
            "or download it directly"
        )


async def test_response_warns_about_the_missing_formats(monkeypatch):
    partial = ScrapeData(markdown="text", metadata={"status_code": 200, "unsupported_formats": ["html"]})
    monkeypatch.setattr(Scraper, "scrape", AsyncMock(return_value=partial))
    monkeypatch.setattr(get_state(), "browser", MagicMock())
    app = create_app(HuginnConfig())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        body = {"url": "https://x.example/unique-missing-formats.pdf", "formats": ["markdown", "html"]}
        answers = [(await client.post("/v1/probe", json=body)).json() for _ in range(2)]
    assert [answer["cached"] for answer in answers] == [False, True]
    for answer in answers:
        assert answer["success"] is True
        assert "missing: html" in answer["warnings"][0]
