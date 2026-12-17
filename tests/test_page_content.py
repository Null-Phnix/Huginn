"""What an agent reads must be followable, readable, and the page it asked for."""

import json
import threading
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from huginn import starsearch_scrape
from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.models import ErrorCode, OutputFormat, ScrapeData
from huginn.page_content import (
    _span,
    absolute_link,
    bot_wall,
    make_links_absolute,
    page_base_url,
    shows_nothing,
)
from huginn.scraper import Scraper
from huginn.security import hide_credentials
from huginn.starsearch_scrape import StarSearchEmptyPageError, _html_to_scrapedata
from huginn.state import get_state
from huginn.utils import failure_code, scrape_failure
from tests.test_fetch_redirects_and_selectors import _session, daemon  # noqa: F401

PAGE = "https://docs.example/guide/intro"


def convert(html, formats=(OutputFormat.MARKDOWN, OutputFormat.LINKS), **kwargs):
    return _html_to_scrapedata(html, PAGE, list(formats), True, **kwargs)


class TestLinks:
    def test_relative_links_and_images_become_full_addresses(self):
        data = convert('<main><a href="next">Next</a> <a href="/api">API</a> <img src="a.png" alt="A"></main>')
        assert data.links == ["https://docs.example/guide/next", "https://docs.example/api"]
        assert "[Next](https://docs.example/guide/next)" in data.markdown
        assert "![A](https://docs.example/guide/a.png)" in data.markdown

    def test_links_start_from_where_the_browser_landed(self):
        data = convert('<main><a href="b">B</a></main>', final_url="https://other.example/x/y")
        assert data.links == ["https://other.example/x/b"]

    def test_base_tag_wins(self):
        html = '<head><base href="https://cdn.example/v2/"></head><main><a href="b">B</a></main>'
        assert convert(html).links == ["https://cdn.example/v2/b"]

    @pytest.mark.parametrize("base", ["http://[broken", "javascript:void(0)", "data:text/html,x", "mailto:a@b.example", ""])
    def test_base_nobody_can_use_is_ignored(self, base):
        data = convert(f'<head><base href="{base}"></head><main><a href="b">B</a></main>')
        assert data.links == ["https://docs.example/guide/b"]

    @pytest.mark.parametrize("href", ["#part", "javascript:void(0)", "http://[broken"])
    def test_link_nothing_can_follow_keeps_its_text_only(self, href):
        data = convert(f'<main><a href="{href}">Part two</a></main>')
        assert data.links == []
        assert data.markdown == "Part two"

    def test_heading_permalink_mark_is_dropped(self):
        data = convert('<main><h2>Setup<a href="#setup">¶</a></h2><p>x</p></main>')
        assert data.markdown.startswith("## Setup\n")

    def test_each_link_is_listed_once(self):
        assert convert('<main><a href="/a">1</a><a href="/a">2</a></main>').links == ["https://docs.example/a"]


class TestTables:
    def test_nested_layout_table_reads_as_text(self):
        html = (
            "<main><table><tr><td><table>"
            '<tr><td>1.</td><td>up</td><td><a href="/s">Story</a></td></tr>'
            "<tr><td colspan=2></td><td>10 points</td></tr>"
            "</table></td></tr></table></main>"
        )
        markdown = convert(html).markdown
        assert "|" not in markdown
        assert "[Story](https://docs.example/s)" in markdown
        assert "10 points" in markdown

    def test_single_row_is_layout(self):
        assert "|" not in convert("<main><table><tr><td>Home</td><td>About</td></tr></table></main>").markdown

    @pytest.mark.parametrize(
        "table",
        [
            "<table><tr><th>Name</th><th>Age</th></tr><tr><td>Ada</td><td>36</td></tr></table>",
            "<table><tr><td>Ada</td><td>36</td></tr><tr><td>Bob</td><td>41</td></tr></table>",
        ],
    )
    def test_data_table_stays_a_table(self, table):
        assert "| Ada | 36 |" in convert(f"<main>{table}</main>").markdown

    @pytest.mark.parametrize(
        ("table", "row"),
        [
            ('<table role="table"><tr><td>Ada</td></tr><tr><td>Bob</td></tr></table>', "| Ada |"),
            ('<table role="grid"><tr><td>Ada</td><td>1</td></tr><tr><td>Bob</td></tr></table>', "| Ada | 1 |"),
            ("<table><tr><td rowspan=2>Ada</td><td>1</td></tr><tr><td>2</td></tr></table>", "| Ada | 1 |"),
            ("<table><tr><td colspan=2>Team</td></tr><tr><td>Ada</td><td>1</td></tr></table>", "| Ada | 1 |"),
        ],
    )
    def test_named_or_spanned_data_table_stays_a_table(self, table, row):
        assert row in convert(f"<main>{table}</main>").markdown

    def test_bad_span_does_not_stop_the_page(self):
        table = '<table><tr><td colspan="all">Ada</td><td rowspan="999999999">1</td></tr><tr><td>Bob</td></tr></table>'
        assert "| Ada |" in convert(f"<main>{table}</main>").markdown

    @pytest.mark.parametrize(("span", "columns"), [("9" * 5_000, 1000), ("0" * 5_000 + "2", 2), ("0", 1)])
    def test_span_of_any_length_is_read(self, span, columns):
        cell = BeautifulSoup(f'<td colspan="{span}">x</td>', "html.parser").td
        assert _span(cell, "colspan") == columns

    def test_html_output_keeps_the_original_table(self):
        html = "<main><table><tr><td>only</td></tr></table></main>"
        assert "<table>" in convert(html, [OutputFormat.MARKDOWN, OutputFormat.HTML]).html


WALLS = {
    "cloudflare": '<title>Just a moment...</title><body><noscript>Enable JavaScript and cookies to continue</noscript><script src="https://challenges.cloudflare.com/x"></script></body>',
    "proof-of-work": "<body><p hidden>Cookies are required</p><script>fetch('/_pow/solve')</script></body>",
    "datadome": '<body><iframe src="https://geo.captcha-delivery.com/captcha"></iframe></body>',
    "duckduckgo": "<body><form>Any Time Past Day</form><div>Unfortunately, bots use DuckDuckGo too. Please complete the following challenge to confirm this search was made by a human.</div></body>",
    "akamai": "<h1>Access Denied</h1><p>Reference https://errors.edgesuite.net/18.1</p>",
}


class TestBotWall:
    @pytest.mark.parametrize("vendor", WALLS)
    def test_wall_is_named_and_is_not_a_success(self, vendor):
        data = convert(WALLS[vendor], status_code=200)
        assert data.metadata["blocked_by"] == vendor
        assert vendor in data.metadata["error"]
        assert scrape_failure(data) == (403, data.metadata["error"])

    @pytest.mark.parametrize("status", [200, 401, 403, 503])
    def test_wall_keeps_the_status_the_site_sent(self, status):
        metadata = convert(WALLS["akamai"], status_code=status).metadata
        assert (metadata["status_code"], metadata["status_code_reported"]) == (status, True)

    def test_article_about_bot_walls_is_a_page(self):
        text = "Verify you are human, says challenges.cloudflare.com. " * 60
        html = f"<main><p>{text}</p></main>"
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) is None

    def test_login_form_with_a_widget_is_a_page(self):
        html = '<body><form>Sign in <script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script></form></body>'
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) is None

    @pytest.mark.parametrize("label", ["Verify you are human", "Are you a robot?"])
    def test_form_that_asks_for_a_check_is_a_page(self, label):
        html = (
            f'<form>Contact us <input name="email"><textarea name="message"></textarea> {label}</form>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
        )
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) is None

    @pytest.mark.parametrize(
        "field",
        [
            '<input type="hidden" name="md">',
            '<textarea name="g-recaptcha-response"></textarea>',
            '<input type="text" hidden>',
            '<input type="text" disabled>',
            '<textarea style="Display: none"></textarea>',
            '<div style="visibility:hidden"><input></div>',
            "<fieldset disabled><input></fieldset>",
            '</form><input type="text"><form>',
        ],
    )
    def test_challenge_with_fields_nobody_can_use_is_a_wall(self, field):
        html = f"<body><form>Verify you are human {field}</form></body>"
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) == "unknown"

    def test_short_page_that_loads_a_widget_script_is_a_page(self):
        html = '<body><p>Hello</p><script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></body>'
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) is None

    async def test_blank_wall_is_not_waited_on(self, daemon):  # noqa: F811
        blank_wall = "<body><script>fetch('/_pow/solve')</script></body>"
        holder = daemon(_session({"url": PAGE, "status": 203}, {"html": blank_wall}))
        await starsearch_scrape.scrape(PAGE, retries=1)
        commands = [payload.get("cmd") for payload in holder["writer"].payloads]
        assert commands.count("get_content") == 1


class TestDocumentState:
    async def test_status_comes_from_the_page_when_navigate_has_none(self, daemon):  # noqa: F811
        state = {"value": json.dumps({"type": "text/html", "status": 404})}
        daemon(_session({}, {"html": "<main>Not found</main>"}, state))
        data = await starsearch_scrape.scrape(PAGE, retries=1)
        assert data.metadata["status_code"] == 404
        assert data.metadata["status_code_reported"] is True

    async def test_page_drawn_late_is_read_when_it_is_there(self, daemon):  # noqa: F811
        blank = "<body><div id='root'></div></body>"
        daemon(_session({"status": 200}, {"html": blank}, {}, {"html": "<main>Drawn</main>"}))
        data = await starsearch_scrape.scrape(PAGE, retries=1)
        assert data.markdown == "Drawn"

    async def test_pdf_viewer_is_an_empty_page_at_once(self, daemon):  # noqa: F811
        state = {"value": json.dumps({"type": "application/pdf", "status": 200})}
        holder = daemon(_session({"status": 200}, {"html": "<body></body>"}, state))
        with pytest.raises(StarSearchEmptyPageError):
            await starsearch_scrape.scrape(PAGE, retries=1)
        commands = [payload.get("cmd") for payload in holder["writer"].payloads]
        assert commands.count("get_content") == 1


class TestPageWithNothingToSee:
    """Blank to a visitor is not blank to a caller who asked for links or source."""

    async def _scrape(self, daemon, html, formats, state=None):  # noqa: F811
        read = ({"html": html}, {"value": json.dumps(state)} if state else {})
        daemon(_session({"status": 200}, *read, *read, *read, {"data": "cG5n"}))
        return await starsearch_scrape.scrape(PAGE, formats=formats, retries=1)

    @pytest.mark.parametrize(
        ("html", "wanted", "field"),
        [
            ('<body><a href="/next"></a></body>', OutputFormat.LINKS, "links"),
            ('<body><a href="/next"></a></body>', OutputFormat.HTML, "html"),
            ("<body><script>start()</script></body>", OutputFormat.RAW_HTML, "raw_html"),
            ("<body></body>", OutputFormat.SCREENSHOT, "screenshot"),
            ("", OutputFormat.SCREENSHOT, "screenshot"),
        ],
    )
    async def test_what_was_asked_for_is_returned(self, daemon, html, wanted, field):  # noqa: F811
        assert getattr(await self._scrape(daemon, html, [wanted]), field)

    @pytest.mark.parametrize(
        ("html", "wanted"),
        [
            ('<body><a href="/next"></a></body>', OutputFormat.MARKDOWN),
            ("<body><script>start()</script></body>", OutputFormat.LINKS),
            ("<html><head></head><body></body></html>", OutputFormat.RAW_HTML),
        ],
    )
    async def test_what_is_not_there_is_an_error(self, daemon, html, wanted):  # noqa: F811
        with pytest.raises(StarSearchEmptyPageError):
            await self._scrape(daemon, html, [wanted])

    async def test_pdf_viewer_supplies_nothing(self, daemon):  # noqa: F811
        viewer = '<head><link rel="stylesheet" href="pdf_embedder.css"></head><body></body>'
        with pytest.raises(StarSearchEmptyPageError):
            await self._scrape(
                daemon, viewer, [OutputFormat.RAW_HTML, OutputFormat.SCREENSHOT], {"type": "application/pdf"}
            )


async def test_page_is_not_parsed_on_the_event_loop(daemon, monkeypatch):  # noqa: F811
    ran_on = []
    for name in ("_needs_another_look", "_html_to_scrapedata"):
        real = getattr(starsearch_scrape, name)

        def spy(*args, _real=real, **kwargs):
            ran_on.append(threading.current_thread())
            return _real(*args, **kwargs)

        monkeypatch.setattr(starsearch_scrape, name, spy)
    daemon(_session({"status": 200}, {"html": "<main>x</main>"}, {}))
    await starsearch_scrape.scrape(PAGE, retries=1)
    assert len(ran_on) == 2
    assert threading.main_thread() not in ran_on


@pytest.mark.parametrize(("html", "blank"), [("<body> </body>", True), ("<body><img src=a></body>", False)])
def test_picture_counts_as_something_to_see(html, blank):
    assert shows_nothing(BeautifulSoup(html, "html.parser")) is blank


@pytest.mark.parametrize(
    ("html", "blank"),
    [
        ("<html><head><title>Loading</title></head></html>", True),
        ("<title>Loading</title>", True),
        ('<head><noscript><img src="/pixel.gif"></noscript></head>', True),
        ("<title>Cats</title><p>They purr.</p>", False),
        ('<title>Cats</title><img src="/cat.png">', False),
    ],
)
def test_title_without_a_body_is_a_blank_page(html, blank):
    assert shows_nothing(BeautifulSoup(html, "html.parser")) is blank


@pytest.mark.parametrize("href", ["https://example.org:bad/", "https://example.org:99999/", "https://:80/x"])
def test_address_without_a_usable_host_is_ignored(href):
    landed = "https://landed.example/a/"
    assert absolute_link(href, landed) is None
    assert page_base_url(BeautifulSoup(f'<base href="{href}">', "html.parser"), landed) == landed


def test_link_inside_a_permalink_does_not_stop_the_page():
    soup = BeautifulSoup('<a href="#outer"><a href="#inner">#</a></a><a href="/b">B</a>', "html.parser")
    make_links_absolute(soup, "https://a.example/")
    assert str(soup) == '<a href="https://a.example/b">B</a>'


class TestPictureBelongsToThePage:
    NEXT = "https://next.example/"

    def _read(self, url, picture=None):
        read = [{"html": f"<main>{url}</main>", "url": url}, {"value": json.dumps({"url": url})}]
        return [*read, {"data": picture}] if picture else read

    async def test_picture_of_the_next_page_is_taken_again_with_its_text(self, daemon):  # noqa: F811
        moved = {"value": json.dumps({"url": self.NEXT})}
        daemon(_session(
            {"status": 200}, *self._read(PAGE, "first"), moved, *self._read(self.NEXT, "second"), moved
        ))
        formats = [OutputFormat.MARKDOWN, OutputFormat.SCREENSHOT]
        data = await starsearch_scrape.scrape(PAGE, formats=formats, retries=1)
        assert (data.markdown, data.screenshot, data.metadata["url"]) == (self.NEXT, "second", self.NEXT)

    async def test_page_that_never_rests_is_an_error(self, daemon):  # noqa: F811
        moved = {"value": json.dumps({"url": "https://third.example/"})}
        daemon(_session(
            {"status": 200}, *self._read(PAGE, "a"), moved, *self._read(self.NEXT, "b"), moved, *self._read(self.NEXT)
        ))
        with pytest.raises(RuntimeError, match="kept moving"):
            await starsearch_scrape.scrape(PAGE, formats=[OutputFormat.SCREENSHOT], retries=1)

    async def test_move_seen_before_the_picture_is_not_forgotten(self, daemon):  # noqa: F811
        """The text is from one page and the browser on another. No answer later does not make them one."""
        moved = {"value": json.dumps({"url": self.NEXT})}
        daemon(_session(
            {"status": 200}, {"html": "<main>old</main>", "url": PAGE}, moved, {"data": "of the next"}, {},
            *self._read(self.NEXT, "second"), {},
        ))
        data = await starsearch_scrape.scrape(
            PAGE, formats=[OutputFormat.MARKDOWN, OutputFormat.SCREENSHOT], retries=1
        )
        assert (data.markdown, data.screenshot) == (self.NEXT, "second")

    async def test_move_and_return_does_not_make_the_picture_right(self, daemon):  # noqa: F811
        away, back = ({"value": json.dumps({"url": url})} for url in (self.NEXT, PAGE))
        daemon(_session(
            {"status": 200}, {"html": "<main>here</main>", "url": PAGE}, away, {"data": "of the next"}, back,
            *self._read(PAGE, "right"), back,
        ))
        data = await starsearch_scrape.scrape(PAGE, formats=[OutputFormat.SCREENSHOT], retries=1)
        assert data.screenshot == "right"

    async def test_address_from_navigate_shows_a_move_too(self, daemon):  # noqa: F811
        moved = {"value": json.dumps({"url": self.NEXT})}
        daemon(_session(
            {"status": 200, "url": PAGE}, {"html": "<main>here</main>"}, {}, {"data": "of the next"}, moved,
            *self._read(self.NEXT, "right"), moved,
        ))
        data = await starsearch_scrape.scrape(PAGE, formats=[OutputFormat.SCREENSHOT], retries=1)
        assert (data.screenshot, data.metadata["url"]) == ("right", self.NEXT)

    async def test_view_named_after_the_hash_is_another_page(self, daemon):  # noqa: F811
        inbox, settings = "https://app.example/#/inbox", "https://app.example/#/settings"
        moved = {"value": json.dumps({"url": settings})}
        daemon(_session({"status": 200}, *self._read(inbox, "a"), moved, *self._read(settings, "b"), moved))
        data = await starsearch_scrape.scrape(inbox, formats=[OutputFormat.SCREENSHOT], retries=1)
        assert (data.screenshot, data.metadata["url"]) == ("b", settings)

    @pytest.mark.parametrize("reply", [{}, None, {"data": ""}, {"data": None}])
    async def test_reply_without_a_picture_is_an_error(self, daemon, reply):  # noqa: F811
        daemon(_session({"status": 200}, *self._read(PAGE), reply))
        with pytest.raises(starsearch_scrape.StarSearchProtocolError, match="no picture"):
            await starsearch_scrape.scrape(PAGE, formats=[OutputFormat.SCREENSHOT], retries=1)


@pytest.mark.parametrize(
    ("html", "vendor"),
    [
        ("<p>Configure the px-captcha container here.</p>", None),
        ('<p>Our shop is open.</p><script src="/_Incapsula_Resource?SWJIYLWA=1"></script>', None),
        ('<script src="/_Incapsula_Resource?SWJIYLWA=1"></script>', "imperva"),
        ('<iframe src="/_Incapsula_Resource?x=1">Request unsuccessful. Incapsula incident ID: 7</iframe>', "imperva"),
        ("<p>The service answers at /_pow/solve and the shop is open.</p>", None),
        ("<p>Cookies must be enabled</p><p>Reload to continue.</p><script>fetch('/_pow/solve')</script>", "proof-of-work"),
        ("<p>Are you a robotics engineer?</p>", None),
        ("<p>Are you a robot? Please confirm.</p>", "unknown"),
        ('<div id="px-captcha"></div><p>Press &amp; Hold to confirm you are a human</p>', "perimeterx"),
        ("<p>Please enable JS and disable any ad blocker</p><script>'geo.captcha-delivery.com'</script>", "datadome"),
    ],
)
def test_script_of_a_bot_service_alone_is_no_wall(html, vendor):
    assert bot_wall(html, BeautifulSoup(html, "html.parser")) == vendor


def test_empty_picture_address_is_not_the_page():
    soup = BeautifulSoup('<img src=" " alt="Cat">', "html.parser")
    make_links_absolute(soup, "https://a.example/")
    assert str(soup) == '<img alt="Cat"/>'


def test_rowspan_zero_reaches_the_last_row():
    cell = BeautifulSoup('<td rowspan="0">x</td>', "html.parser").td
    assert _span(cell, "rowspan") == 1000


@pytest.mark.parametrize("status", [200, 403, 429, 503])
def test_bot_check_has_one_code_whatever_its_status(status):
    wall = ScrapeData(metadata={"status_code": status, "blocked_by": "cloudflare"})
    assert failure_code(wall, scrape_failure(wall)[0]) == ErrorCode.CAPTCHA_DETECTED
    assert failure_code(ScrapeData(metadata={"status_code": 429}), 429) == ErrorCode.RATE_LIMITED


async def test_scrape_answer_names_a_bot_check(monkeypatch):
    wall = ScrapeData(metadata={"status_code": 429, "blocked_by": "cloudflare"})
    monkeypatch.setattr(Scraper, "scrape", AsyncMock(return_value=wall))
    monkeypatch.setattr(get_state(), "browser", object())
    async with AsyncClient(transport=ASGITransport(app=create_app(HuginnConfig())), base_url="http://test") as client:
        one = (await client.post("/v1/probe", json={"url": "https://x.example/wall"})).json()
        many = (await client.post("/v1/flock", json={"urls": ["https://x.example/wall"]})).json()
    assert one["error_code"] == "captcha_detected"
    assert many["data"][0]["error_code"] == "captcha_detected"


@pytest.mark.parametrize("base", ["https://a.example/", "https://alice:Secret@a.example/"])
def test_password_in_an_address_on_the_page_is_not_passed_on(base):
    html = '<base href="https://alice:Secret@b.example/"><a href="https://alice:Secret@c.example/">C</a><a href="/d">D</a>'
    soup = BeautifulSoup(html + '<img src="https://alice:Secret@c.example/i.png" alt="I">', "html.parser")
    make_links_absolute(soup, page_base_url(soup, "https://a.example/"))
    assert "https://a.example/d" in str(soup)
    assert "Secret" not in str(soup.find_all(["a", "img"]))
    assert absolute_link("/x", base) == ("https://a.example/x" if "@" not in base else None)


def test_picture_from_a_password_base_has_no_address():
    soup = BeautifulSoup('<img src="/i.png" alt="I">', "html.parser")
    make_links_absolute(soup, "https://alice:Secret@a.example/")
    assert str(soup) == '<img alt="I"/>'


def test_at_sign_in_a_path_is_no_password():
    address = "https://a.example/files//release@v2/report"
    assert hide_credentials(address) == starsearch_scrape._web_address(address) == address
    assert hide_credentials("no https://alice:Secret@a.example/x@y here") == "no https://a.example/x@y here"


def test_mail_address_is_a_link_and_mail_with_a_password_is_not():
    assert absolute_link("mailto:alice@a.example", "https://a.example/") == "mailto:alice@a.example"
    assert absolute_link("mailto://alice:Secret@a.example", "https://a.example/") is None


class TestPageWithoutText:
    SPLASH = "<body><main><svg></svg></main></body>"

    async def _scrape(self, daemon, formats=(OutputFormat.MARKDOWN,), status=200, html=SPLASH, **options):  # noqa: F811
        state = {"value": json.dumps({"status": status, "url": PAGE})}
        daemon(_session({"status": status, "url": PAGE}, {"html": html, "url": PAGE}, state))
        return await starsearch_scrape.scrape(PAGE, formats=list(formats), retries=1, **options)

    async def test_splash_page_is_no_success(self, daemon):  # noqa: F811
        with pytest.raises(StarSearchEmptyPageError):
            await self._scrape(daemon)

    async def test_other_answers_without_text_stay_as_they_are(self, daemon):  # noqa: F811
        assert (await self._scrape(daemon, status=404)).metadata["status_code"] == 404
        assert (await self._scrape(daemon, include_tags=["p"])).markdown == ""
        assert (await self._scrape(daemon, [OutputFormat.MARKDOWN, OutputFormat.HTML])).html

    async def test_refusal_is_kept_when_the_page_is_blank(self, daemon):  # noqa: F811
        calm = {"value": json.dumps({"status": 200, "url": PAGE})}
        blank = [{"html": "<body></body>", "url": PAGE}, calm] * 3
        daemon(_session({"status": 429, "url": PAGE}, *blank))
        with pytest.raises(StarSearchEmptyPageError) as info:
            await starsearch_scrape.scrape(PAGE, retries=1)
        assert info.value.status == 429
