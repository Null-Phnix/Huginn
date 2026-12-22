"""Addresses are taken apart in one place, and an error never repeats a secret in one."""

import ast
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from bs4 import BeautifulSoup

import huginn
from huginn import official, starsearch_scrape
from huginn.circuit_breaker import CircuitBreaker
from huginn.errors import HuginnRuntimeError, HuginnValueError, StarSearchError, text_of
from huginn.models import ScrapeData
from huginn.page_content import absolute_link, page_base_url
from huginn.scraper import Scraper, classify_error
from huginn.searcher import Searcher
from huginn.session_downloads import daemon_category
from huginn.starsearch_scrape import StarSearchEmptyPageError, StarSearchProtocolError
from huginn.web_address import (
    cut,
    has_default_port,
    origin,
    own_words,
    resolve,
    shown,
    web_parts,
    without_credentials,
)
from tests.test_fetch_redirects_and_selectors import REQUESTED, _session, daemon  # noqa: F401

SIGNED = "https://files.example/a//b@v2/report?token=Secret#Secret"


@pytest.mark.parametrize(("address", "parts"), [
    ("https://ann:pw@a.example/b//c?d=//e#f", ("https://ann:pw@a.example", "/b//c", "?d=//e", "#f")),
    ("//a.example/b", ("//a.example", "/b", "", "")),
    ("https://a.example?b", ("https://a.example", "", "?b", "")),
    ("items//detail?x=1", ("", "items//detail", "?x=1", "")),
    ("/in//b#c", ("", "/in//b", "", "#c")),
    ("1bad://detail?x=1", ("", "1bad://detail", "?x=1", "")),
    ("my_app://detail", ("", "my_app://detail", "", "")),
    (" http://[a.example:port/b", (" http://[a.example:port", "/b", "", "")),
    ("", ("", "", "", "")),
])
def test_address_is_cut_where_its_parts_begin(address, parts):
    assert cut(address) == parts and "".join(parts) == address


@pytest.mark.parametrize(
    "address",
    ["https://a.example", "http://a.example:8080/x y", "https://[::1]:8443/", "https://bücher.example/", "http://a_b.example/"],
)
def test_usable_addresses(address):
    assert web_parts(address)


@pytest.mark.parametrize(
    "address",
    [
        None, 7, {}, "", "/x", "a.example", "//a.example/", "https://", "https:///x", "ftp://a.example/",
        "javascript:alert(1)", "mailto:a@a.example", "https://bad host.example/", "https://bad%20host.example/",
        "https://bad\u00a0host.example/", "https://a.example:port/", "https://a.example:99999/", "https://[::1",
        "https://[a.example]/", "https://a<b.example/", "https://a.example\\x/",
    ],
)
def test_unusable_addresses(address):
    assert web_parts(address) is None
    assert origin(address) is None
    assert shown(address) == "an address that is not a usable web address"


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        ("next", "https://a.example/files//v2/next"),
        ("./next", "https://a.example/files//v2/next"),
        ("../next", "https://a.example/files//next"),
        ("../../next", "https://a.example/files/next"),
        ("../../../../../next", "https://a.example/next"),
        ("%2e%2e/next", "https://a.example/files//next"),
        ("x//y/../z", "https://a.example/files//v2/x//z"),
        ("..", "https://a.example/files//"),
        (".", "https://a.example/files//v2/"),
        ("/api//x", "https://a.example/api//x"),
        ("?", "https://a.example/files//v2/report"),
        ("?#part", "https://a.example/files//v2/report#part"),
        ("?b=2", "https://a.example/files//v2/report?b=2"),
        ("#part", "https://a.example/files//v2/report?a=1#part"),
        ("//b.example//x", "https://b.example//x"),
        ("http://b.example//x", "http://b.example//x"),
        ("https:next", "https://a.example/files//v2/next"),
    ],
)
def test_link_is_resolved_as_a_browser_does(link, expected):
    assert resolve(link, "https://a.example/files//v2/report?a=1#top") == expected
    assert absolute_link(link, "https://a.example/files//v2/report?a=1#top") == (expected if link != "#part" else None)


def test_base_without_a_path():
    assert resolve("next", "https://a.example") == "https://a.example/next"


def test_port_belongs_to_the_scheme():
    assert origin("https://A.example/x") == origin("https://a.example:443/y") == ("https", "a.example", 443)
    assert origin("http://a.example:443/") != origin("https://a.example/")
    assert has_default_port("http://a.example:80/") and not has_default_port("https://a.example:0/")


@pytest.mark.parametrize("url", ["http://stackoverflow.com:443/questions/42", "https://pubmed.ncbi.nlm.nih.gov:80/123/",
                                 "ftp://pubmed.ncbi.nlm.nih.gov/123/", "https://stackoverflow.com:x/questions/42"])
def test_other_port_or_scheme_is_not_read_through_an_api(url):
    assert official.reader_for(url) is None


@pytest.mark.parametrize("url", ["https://stackoverflow.com:443/questions/42", "http://pubmed.ncbi.nlm.nih.gov:80/123/"])
def test_default_port_may_be_written_out(url):
    assert official.reader_for(url)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("https://alice:Secret@a.example/x@y?b=@", "https://a.example/x@y?b=@"),
        ("//alice:Secret@a.example/report", "//a.example/report"),
        ("https://a.example/files/a://release@v2/report", "https://a.example/files/a://release@v2/report"),
        ("https://a.example/files/tag://release@v2/report", "https://a.example/files/tag://release@v2/report"),
        ("https://alice:Secret@a.example/files/a://release@v2/r", "https://a.example/files/a://release@v2/r"),
        ("https://a.example//alice@x", "https://a.example//alice@x"),
        ("https://ali\nce:Secret@a.example/r", "https://a.example/r"),
        ("https://al\nice:Secret@a.example/x//alice:Secret@a.example?b=1", "https://a.example/x//alice:Secret@a.example?b=1"),
        ("/\n/alice:Secret@a.example/r", "an address that is not a usable web address"),
    ],
)
def test_only_the_user_name_and_password_are_taken_out(address, expected):
    assert without_credentials(address) == expected


def test_shown_address_has_no_secret():
    assert shown(SIGNED) == "https://files.example/a//b@v2/report"
    assert shown("https://alice:Secret@a.example:8443/x") == "https://a.example:8443/x"


def test_text_of_a_library_is_not_repeated():
    class LibraryError(Exception):
        __module__ = "library.errors"

    assert own_words(LibraryError(SIGNED)) == "library raised LibraryError"
    assert own_words(OSError(SIGNED)) == "OSError"
    refused = httpx.HTTPStatusError(SIGNED, request=httpx.Request("GET", SIGNED), response=httpx.Response(401))
    assert own_words(refused) == "httpx raised HTTPStatusError (HTTP 401)"
    for library_raises_these in (ValueError(SIGNED), RuntimeError(SIGNED)):
        assert own_words(library_raises_these) == type(library_raises_these).__name__
    assert own_words(HuginnRuntimeError("too busy"), SIGNED) == "too busy"
    assert own_words(HuginnValueError()) == "HuginnValueError"
    assert own_words(OSError(SIGNED), SIGNED) == "OSError at files.example"
    gone = LibraryError(f"Page.goto: net::ERR_NAME_NOT_RESOLVED at {SIGNED}")
    assert own_words(gone, SIGNED) == "library raised LibraryError (net::ERR_NAME_NOT_RESOLVED) at files.example"


def test_daemon_error_tells_a_caller_only_its_kind():
    error = StarSearchError("navigate", f"NavigationFailed: net::ERR_ABORTED at {SIGNED}", "page said Secret")
    assert "Secret" in str(error)  # Decisions inside Huginn still see all of it.
    assert own_words(error, SIGNED) == "StarSearch navigate failed: NavigationFailed (net::ERR_ABORTED) at files.example"
    assert own_words(StarSearchError("click", "the page https://a.example/?Secret")) == "StarSearch click failed: no known kind of error"
    for unknown in (None, "Secret", "Secret: the page is gone", "", "navigationfailed"):
        assert own_words(StarSearchError("click", unknown)) == "StarSearch click failed: no known kind of error"


def test_only_known_browser_codes_are_passed_on():
    assert own_words(OSError("net::ERR_HTTP2_PROTOCOL_ERROR at x")) == "OSError (net::ERR_HTTP2_PROTOCOL_ERROR)"
    for made_up in ("?token=net::ERR_PRIVATE_SECRET", "net::ERR_ABORTED_SECRET", "net::ERR_"):
        assert own_words(OSError(made_up)) == "OSError"


def test_text_of_an_error_is_a_plain_string():
    """A library may make a string of a class of its own, and that can fail in an f-string."""
    class BrokenText(str):
        def __format__(self, spec):
            raise RuntimeError("no format")

        lower = __eq__ = __format__
        __hash__ = str.__hash__

    class OddError(Exception):
        def __str__(self):
            return BrokenText("too busy")

    text = text_of(OddError())
    assert type(text) is str
    assert (f"{text}", text.lower(), text == "too busy") == ("too busy", "too busy", True)


def test_only_a_real_http_status_is_passed_on():
    class LibraryFaultError(Exception):
        @property
        def response(self):
            raise RuntimeError("closed")

    assert own_words(LibraryFaultError()).endswith("LibraryFaultError")
    for status in (7, 1000, -1, 10**5000, True, "401"):
        error = RuntimeError("x")
        error.response = MagicMock(status_code=status)
        assert own_words(error) == "RuntimeError"


def test_error_of_a_library_cannot_bring_its_own_public_words():
    for public in (SIGNED, 7, {"a": 1}):
        error = RuntimeError("x")
        error.public = public
        assert own_words(error) == "RuntimeError"


def test_error_that_cannot_be_printed_is_still_named():
    class UnprintableError(Exception):
        def __str__(self):
            raise ValueError("no text")

    assert own_words(UnprintableError(), SIGNED).endswith("UnprintableError at files.example")
    assert text_of(UnprintableError()) == ""
    assert Searcher._classify_engine_error(UnprintableError()).code == "upstream_error"
    assert daemon_category(UnprintableError()) is None
    assert classify_error(UnprintableError()) == ("unknown", 500)


# These two keep ValueError, because pydantic turns it into the answer itself.
_VALIDATORS = {"models.py", "health.py"}


def test_huginn_raises_its_words_in_classes_of_its_own():
    """A plain ValueError or RuntimeError would reach the caller as its name alone."""
    root = Path(huginn.__file__).parent
    plain = [
        f"{path.relative_to(root)}:{node.lineno}"
        for path in root.rglob("*.py")
        if path.name not in _VALIDATORS and "tests" not in path.relative_to(root).parts
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and getattr(node.exc.func, "id", "") in {"ValueError", "RuntimeError", "ConnectionError"}
    ]
    assert plain == []
    assert len(list(root.rglob("*.py"))) > 40  # It did look at the code.
    assert own_words(official.OfficialSourceError("no text")) == "no text"


def test_base_with_an_impossible_host_is_ignored():
    soup = BeautifulSoup('<base href="https://bad host.example/"><a href="x">X</a>', "html.parser")
    assert page_base_url(soup, "https://a.example/") == "https://a.example/"
    assert absolute_link("https://bad host.example/", "https://a.example/") is None


def test_error_about_an_empty_page_has_no_secret():
    for error in (StarSearchEmptyPageError(SIGNED, None, 200), StarSearchEmptyPageError("https://a.example/", SIGNED, 200)):
        assert "files.example/a//b@v2/report" in str(error)
        assert "Secret" not in str(error)
    assert error.final_url == SIGNED  # The caller still gets the exact address.


async def test_error_about_a_moving_page_has_no_secret(daemon):  # noqa: F811
    def at(n):
        return {"value": f'{{"url": "https://a.example/{n}", "status": 200}}'}

    daemon(_session({}, *(reply for n in range(4) for reply in ({"html": "<p>x</p>"}, at(n)))))
    with pytest.raises(RuntimeError, match="kept moving") as info:
        await starsearch_scrape.scrape(SIGNED, retries=1)
    assert "Secret" not in str(info.value)


async def test_error_about_a_picture_has_no_secret(daemon):  # noqa: F811
    def at(n):
        return {"value": f'{{"url": "https://a.example/{n}", "status": 200}}'}

    def page(n):
        return {"html": "<p>x</p>", "url": f"https://a.example/{n}"}

    daemon(_session({}, page(0), at(0), {"data": "UA=="}, at(1), page(1), at(1), {"data": "UA=="}, at(2), page(2), at(2)))
    with pytest.raises(RuntimeError, match="no picture") as info:
        await starsearch_scrape.scrape(SIGNED, formats=[starsearch_scrape.OutputFormat.SCREENSHOT], retries=1)
    assert "Secret" not in str(info.value)


async def test_malformed_status_is_not_repeated(daemon, caplog):  # noqa: F811
    with pytest.raises(StarSearchProtocolError) as info:
        starsearch_scrape._http_status(SIGNED)
    assert "Secret" not in str(info.value)
    daemon(_session({}, {"html": "<p>x</p>"}, {"value": f'{{"status": "{SIGNED}"}}'}))
    with caplog.at_level(logging.WARNING):
        await starsearch_scrape.scrape(REQUESTED, retries=1)
    assert "HTTP status" in caplog.text and "Secret" not in caplog.text


@pytest.mark.parametrize("ask", [lambda: official._get("https://a.example/", {"q": "Secret"}), None])
async def test_log_of_a_request_has_no_query(monkeypatch, caplog, ask):
    """httpx writes every address at INFO, and the server logs at INFO."""
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: real(**{**options, "transport": transport}))
    with caplog.at_level(logging.INFO, logger="httpx"):
        if ask:
            await ask()
        else:
            async with httpx.AsyncClient() as client:
                await client.head(SIGNED)
    assert "HTTP Request" in caplog.text and "Secret" not in caplog.text


@pytest.mark.parametrize("outcome", [OSError(SIGNED), ScrapeData(markdown="", metadata={"blocked_by": "cloudflare", "status_code": 403})])
async def test_log_of_a_scrape_has_no_secret(monkeypatch, caplog, outcome):
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    answer = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    monkeypatch.setattr("huginn.starsearch_scrape.scrape", AsyncMock(**answer))
    browser = MagicMock(backend="playwright", last_status_code=None, allow_playwright_fallback=True, allow_private_network=True)
    browser.new_context = AsyncMock(side_effect=OSError(SIGNED))
    with caplog.at_level(logging.DEBUG, logger="huginn"):
        await Scraper(browser, CircuitBreaker()).scrape(SIGNED, max_retries=0, render_mode="full")
    assert "https://files.example/a//b@v2/report" in caplog.text
    assert "Secret" not in caplog.text


@pytest.mark.parametrize("start", ["import huginn", "import huginn.cli", "import huginn.api", "import huginn.mapper"])
def test_every_entry_point_hides_queries_from_its_first_request_on(start):
    """In a new interpreter, because this file has loaded most of Huginn already."""
    program = (
        f"{start}\nimport httpx, logging\nlogging.basicConfig(level='INFO')\n"
        "client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))\n"
        "client.get('https://a.example/x?token=Secret')\n"
    )
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=60)
    assert "GET https://a.example/x " in done.stderr, done.stderr
    assert "Secret" not in done.stderr
