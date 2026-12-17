"""What an agent reads must be followable, readable, and the page it asked for."""

import json

import pytest
from bs4 import BeautifulSoup

from huginn import starsearch_scrape
from huginn.models import OutputFormat
from huginn.page_content import bot_wall, shows_nothing
from huginn.starsearch_scrape import StarSearchEmptyPageError, _html_to_scrapedata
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

    def test_html_output_keeps_the_original_table(self):
        html = "<main><table><tr><td>only</td></tr></table></main>"
        assert "<table>" in convert(html, [OutputFormat.MARKDOWN, OutputFormat.HTML]).html


WALLS = {
    "cloudflare": '<title>Just a moment...</title><body><noscript>Enable JavaScript and cookies to continue</noscript><script src="https://challenges.cloudflare.com/x"></script></body>',
    "proof-of-work": "<body><p hidden>Cookies are required</p><script>fetch('/_pow/solve')</script></body>",
    "datadome": '<body><iframe src="https://geo.captcha-delivery.com/captcha"></iframe></body>',
    "akamai": "<h1>Access Denied</h1><p>Reference https://errors.edgesuite.net/18.1</p>",
}


class TestBotWall:
    @pytest.mark.parametrize("vendor", WALLS)
    def test_wall_is_named_and_is_not_a_success(self, vendor):
        data = convert(WALLS[vendor], status_code=200)
        assert data.metadata["blocked_by"] == vendor
        assert data.metadata["status_code"] == 403
        assert vendor in data.metadata["error"]

    def test_article_about_bot_walls_is_a_page(self):
        text = "Verify you are human, says challenges.cloudflare.com. " * 60
        html = f"<main><p>{text}</p></main>"
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) is None

    def test_login_form_with_a_widget_is_a_page(self):
        html = '<body><form>Sign in <script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script></form></body>'
        assert bot_wall(html, BeautifulSoup(html, "html.parser")) is None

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


@pytest.mark.parametrize(("html", "blank"), [("<body> </body>", True), ("<body><img src=a></body>", False)])
def test_picture_counts_as_something_to_see(html, blank):
    assert shows_nothing(BeautifulSoup(html, "html.parser")) is blank
