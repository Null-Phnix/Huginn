"""What a caller of the HTTP API gets for pages of many shapes. Only the browser is replaced."""

import asyncio
import base64
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from httpx import ASGITransport, AsyncClient

from huginn import cache, circuit_breaker, searcher, starsearch_scrape
from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.proxy import ProxyEndpoint, StaticProxyProvider
from huginn.state import get_state, reset_state

PAGE = "https://pages.example/a"


@pytest.fixture
async def service(monkeypatch):
    """The API with a browser that shows ``service.html`` and notes each visit."""
    reset_state()
    monkeypatch.setattr(circuit_breaker, "_cb_registry", {})
    monkeypatch.setattr(searcher, "SEARCH_ENGINE_HEALTH", searcher.SearchEngineHealthRegistry())
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    await cache.invalidate_cache()
    config = HuginnConfig()
    get_state().config = config
    get_state().browser = SimpleNamespace(
        backend="starsearch", allow_playwright_fallback=False, allow_private_network=True
    )
    visits = []

    async def fetch_page(addr, url, *, navigation, **_):
        visits.append(url)
        navigation.update(asked=True, final_url=url, status=200, blank=False)
        if isinstance(run.html, Exception):
            raise run.html
        return run.html, None, {}

    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch_page)
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://127.0.0.1") as client:

        async def run(path="/v1/scrape", **body):
            response = await client.post(path, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        run.html, run.visits, run.client = "", visits, client
        yield run
    reset_state()


FUJI = (
    "<title>富士山</title><main><h1>富士山</h1><p>日本の象徴として広く知られています。多くの芸術作品の題材とされてきた山です。</p>"
    "<h2>噴火</h2><p>江戸時代に大きく噴火しました。</p><h2>地形</h2><p>標高は3776メートルで、国内の最高地点です。</p></main>"
)
EVEREST = (
    "<title>珠穆朗玛峰</title><main><h1>珠穆朗玛峰</h1><p>位于中国与尼泊尔的边界。</p>"
    "<h2>历史</h2><p>1953年首次登顶。</p><h2>高度</h2><p>海拔8848米，是世界最高峰。</p></main>"
)


class TestPagesWithoutSpacesBetweenWords:
    @pytest.mark.parametrize(
        ("html", "question", "best"),
        [
            (FUJI, "富士山の標高は何メートルですか", "地形"),
            (EVEREST, "珠穆朗玛峰海拔多少米", "高度"),
            (FUJI, "山", "富士山"),
        ],
        ids=["japanese", "chinese", "one character"],
    )
    async def test_evidence_is_found(self, service, html, question, best):
        service.html = html
        answer = await service("/v1/evidence", query=question, urls=[PAGE])
        assert answer["success"], answer
        assert best in [passage["heading"] for passage in answer["sources"][0]["passages"]]

    async def test_query_leaves_out_what_does_not_fit(self, service):
        service.html = FUJI.replace("</main>", "<h2>交通</h2><p>" + "バスで行けます。" * 200 + "</p></main>")
        data = (await service(url=PAGE, query="標高は何メートル", max_chars=500))["data"]
        assert "3776" in data["markdown"]
        assert "バス" not in data["markdown"]

    async def test_question_about_something_else_finds_nothing(self, service):
        service.html = EVEREST
        answer = await service("/v1/evidence", query="猫喜欢吃鱼", urls=[PAGE])
        assert answer["error_code"] == "no_evidence"


SITE_HEADER = '<header><a href="/">Logo</a> <span>Free delivery</span><nav><a href="/shop">Shop</a></nav></header>'
RELATED = '<aside><h3>Related</h3><ul><li><a href="/x">First story</a><li><a href="/y">Second story</a></ul></aside>'
WARNING = "<aside><p>Warning: this deletes your data. See <a href='/help'>help</a>.</p></aside>"
BYLINE = "<header><h1>The title</h1><p>By <a href='/ann'>Ann</a>, 3 May</p></header>"
FOOT = "<footer>All rights reserved</footer>"
SHAPES = {
    "article in main": f"{SITE_HEADER}<main><article>{BYLINE}<p>Body.</p>{WARNING}</article>{RELATED}</main>{FOOT}",
    "main without article": f"{SITE_HEADER}{RELATED}<main>{BYLINE}<p>Body.</p><div>{WARNING}</div></main>{FOOT}",
    "article without main": f"{SITE_HEADER}<article>{BYLINE}<p>Body.</p>{WARNING}{RELATED}</article>{FOOT}",
    "main by its role": f"{SITE_HEADER}<div role=main>{BYLINE}<p>Body.</p>{WARNING}</div>{RELATED}{FOOT}",
    "site header inside main": f"<main>{SITE_HEADER}<article>{BYLINE}<p>Body.</p>{WARNING}</article>{RELATED}</main>",
    "box in a box": f"<main>{BYLINE}<p>Body.</p>{WARNING}<aside><ul><li><a href=/x>First story</a>{RELATED}</ul></aside></main>",
}
CHROME = ("Logo", "Free delivery", "Shop", "Related", "First story", "Second story", "All rights reserved")


class TestHeadersAndSideBoxes:
    @pytest.mark.parametrize("shape", SHAPES)
    async def test_warning_title_and_author_stay_and_menus_go(self, service, shape):
        service.html = f"<body>{SHAPES[shape]}</body>"
        text = (await service(url=PAGE))["data"]["markdown"]
        assert [part for part in ("The title", "Ann", "3 May", "Body.", "Warning: this") if part not in text] == []
        assert [part for part in CHROME if part in text] == []

    async def test_author_line_that_is_all_links_stays(self, service):
        service.html = "<article><header><a href=/a>Ann</a><a href=/b>Bob</a></header><p>Body.</p></article>"
        assert "Bob" in (await service(url=PAGE))["data"]["markdown"]

    async def test_title_stays_beside_links_and_buttons(self, service):
        service.html = "<main><header><h1>The title</h1><a href=/a>Ann</a><a href=/b>Bob</a><button>Share</button></header><p>Body.</p></main>"
        text = (await service(url=PAGE))["data"]["markdown"]
        assert "The title" in text and "Bob" in text

    @pytest.mark.parametrize(
        ("box", "stays"),
        [
            ("<header><a href=/>Shop</a> Free delivery over 50 euro <button>Cart (0)</button></header>", False),
            ("<aside><h3>Newsletter</h3><form><input><button>Subscribe</button></form></aside>", False),
            ("<aside><p>Warning: this deletes your data.</p><button>Close</button></aside>", True),
            ("<aside><a href=/x>all your files</a>, <a href=/y>the backups</a> are gone after this step</aside>", True),
            ("<aside>At first, <a href=/x>back up all your files</a> and <a href=/y>your settings</a>.</aside>", True),
            ("<aside><a href=/x>Ten ways to cook an egg</a> | <a href=/y>Mayor resigns</a> | more</aside>", False),
        ],
        ids=["cart", "sign-up", "warning with a button", "note with links", "note that is 7 parts of 10 links", "links with a little text"],
    )
    async def test_box_in_the_main_part_stays_when_it_has_text_to_read(self, service, box, stays):
        service.html = f"<main><h1>The title</h1><p>Body.</p>{box}</main>"
        text = (await service(url=PAGE))["data"]["markdown"]
        assert (text.replace("#", "").split() != ["The", "title", "Body."]) is stays

    async def test_page_that_marks_no_main_part_loses_its_header_and_side_box(self, service):
        service.html = f"<body>{SITE_HEADER}{RELATED}<div>Body.</div></body>"
        assert (await service(url=PAGE))["data"]["markdown"] == "Body."

    async def test_whole_page_keeps_them_all(self, service):
        service.html = f"<body>{SHAPES['article in main']}</body>"
        text = (await service(url=PAGE, only_main_content=False))["data"]["markdown"]
        assert [part for part in ("Free delivery", "The title", "Warning: this", "First story") if part not in text] == []

    @pytest.mark.parametrize(("picked", "text"), [("aside", "First story"), ("header", "Free delivery")])
    async def test_picked_element_is_given(self, service, picked, text):
        service.html = f"<body>{SITE_HEADER}{RELATED}<div>Body.</div></body>"
        assert text in (await service(url=PAGE, include_tags=[picked]))["data"]["markdown"]


@pytest.fixture
async def site():
    """A small site on this machine: its address, and the paths it was asked for."""
    asked, end = [], asyncio.Event()

    async def answer(request):
        asked.append(f"{request.method} {request.path}")
        if request.path == "/slow":
            await end.wait()
        pages = {
            "/": "<title>Small</title><main><h1>Hello</h1><p>Read <a href='next?a=1#top'>on</a>.</p></main>",
            "/blank": "<body><div id=root></div></body>",
        }
        text = pages.get(request.path, "<p>Nothing here</p>")
        return web.Response(text=text, status=200 if request.path in pages else 404, content_type="text/html")

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", answer)
    runner = web.AppRunner(app)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{runner.addresses[0][1]}", asked=asked)
    end.set()
    await runner.cleanup()


@pytest.fixture
async def proxy():
    """A proxy on this machine that answers each request itself, and keeps what it was sent."""
    requests = []

    async def serve(reader, writer):
        requests.append((await reader.readuntil(b"\r\n\r\n")).decode())
        body = b"<main>Through the proxy</main>"
        head = f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        writer.write(head.encode() + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    yield SimpleNamespace(port=server.sockets[0].getsockname()[1], requests=requests)
    server.close()


class TestLightMode:
    async def test_short_page_is_read_without_the_browser(self, service, site):
        answer = await service(url=f"{site.url}/", render_mode="light", formats=["markdown", "links"])
        assert answer["success"], answer
        assert answer["data"]["markdown"] == f"# Hello\n\nRead [on]({site.url}/next?a=1#top)."
        assert answer["data"]["links"] == [f"{site.url}/next?a=1#top"]
        assert site.asked == ["GET /"]
        assert service.visits == []

    async def test_only_the_picked_elements_are_given(self, service, site):
        picked = await service(url=f"{site.url}/", render_mode="light", include_tags=["h1"])
        left_out = await service(url=f"{site.url}/", render_mode="light", exclude_tags=["h1"])
        assert picked["data"]["markdown"] == "# Hello"
        assert "Hello" not in left_out["data"]["markdown"]

    @pytest.mark.parametrize(
        ("path", "code"), [("/blank", "empty_content"), ("/missing", "not_found"), ("/slow", "timeout")]
    )
    async def test_page_that_gives_nothing_says_why(self, service, site, path, code):
        answer = await service(url=site.url + path, render_mode="light", timeout=1000)
        assert (answer["success"], answer["error_code"]) == (False, code)
        assert service.visits == []

    @pytest.mark.parametrize(
        "option", [{"cookies": {"a": "b"}}, {"wait_for": "h1"}, {"actions": [{"type": "scroll"}]}, {"formats": ["screenshot"]}]
    )
    async def test_what_needs_a_browser_is_refused_before_the_request(self, service, site, option):
        answer = await service(url=f"{site.url}/", render_mode="light", **option)
        assert answer["error_code"] == "unsupported_option"
        assert next(iter(option)).replace("formats", "screenshot") in answer["error"]
        assert site.asked == []

    async def test_proxy_that_is_set_is_used(self, service, proxy):
        endpoint = ProxyEndpoint.parse(f"http://ann:word@127.0.0.1:{proxy.port}")
        get_state().proxy_provider = StaticProxyProvider([endpoint])
        # No name server knows this host, so only the proxy can answer.
        answer = await service(url="http://site.invalid/page", render_mode="light")
        assert answer["data"]["markdown"] == "Through the proxy"
        assert answer["data"]["metadata"]["egress"]["provider"]["proxied"] is True
        [sent] = proxy.requests
        assert sent.startswith("GET http://site.invalid/page ")
        assert base64.b64encode(b"ann:word").decode() in sent

    async def test_proxy_that_cannot_be_used_is_not_passed_by(self, service, site):
        get_state().proxy_provider = StaticProxyProvider([ProxyEndpoint.parse("socks5://127.0.0.1:9")])
        answer = await service(url=f"{site.url}/", render_mode="light")
        assert answer["error_code"] == "unsupported_option"
        assert site.asked == []


class TestSearchResultWhosePageCannotBeRead:
    @pytest.mark.parametrize(
        ("page", "code", "more"),
        [
            ("<body><p>Please verify you are human</p></body>", "captcha_detected", {"blocked_by", "status_code"}),
            (starsearch_scrape.StarSearchError("navigate", "NavigationFailed: x"), "navigation_failed", set()),
        ],
        ids=["bot check", "failed visit"],
    )
    async def test_item_says_why(self, service, monkeypatch, page, code, more):
        async def one_result(*_, **__):
            return [{"title": "A page", "link": PAGE, "snippet": "About fish"}]

        monkeypatch.setattr(starsearch_scrape, "search_web", one_result)
        service.html = page
        answer = await service("/v1/search", query="page fish", limit=1)
        [item] = answer["data"]
        said = item["metadata"]
        assert (said["title"], said["url"], said["snippet"]) == ("A page", PAGE, "About fish")
        assert item["markdown"] is None
        assert said["error_code"] == code
        assert said["error"]
        assert more <= said.keys()

    async def test_item_that_was_read_has_no_error(self, service, monkeypatch):
        async def one_result(*_, **__):
            return [{"title": "A page", "link": PAGE, "snippet": "About fish"}]

        monkeypatch.setattr(starsearch_scrape, "search_web", one_result)
        service.html = "<main><h1>Fish</h1><p>Fish swim in the sea.</p></main>"
        [item] = (await service("/v1/search", query="page fish", limit=1))["data"]
        assert "Fish swim" in item["markdown"]
        assert "error" not in item["metadata"]


def _long_section(heading, sentence):
    return f"<h2>{heading}</h2>" + "".join(f"<p>{sentence} This is note {number} of many.</p>" for number in range(40))


# Five paragraphs hold each word of the question, and no answer.
PRIZES = (
    "<title>Laureates</title><main><h1>Laureates</h1><p>It is given each year.</p>"
    + "<h2>History</h2>"
    + "<p>Until 2025 the harbour prize was won for building quays, and the prize for quays was won by building a harbour.</p>" * 5
    + _long_section("Customs", "Guests wear a hat and walk to the hall behind a band.")
)
PRIZE_QUESTION = "Who won the 2025 harbour prize for building quays?"


class TestRowThatBeginsWithTheNumberOfTheQuestion:
    @pytest.mark.parametrize(
        ("listed", "whole"),
        [
            (
                "<table><tr><th>Year</th><th>Name</th><th>Country</th></tr>"
                "<tr><td>2024</td><td>Ann Early</td><td>Chad</td></tr>"
                "<tr><td rowspan=2>2025</td><td>Bo Second</td><td>Peru</td></tr><tr><td>Cy Third</td><td>Fiji</td></tr>"
                "<tr><td>2026</td><td>Di Last</td><td>Cuba</td></tr></table>",
                ["Bo Second | Peru", "Cy Third | Fiji"],
            ),
            (
                "<ul>" + "".join(f"<li>{year}: Someone from a far country</li>" for year in range(1960, 2025)) + "<li>2025: shared<ul><li>Bo Second</li><li>Cy Third</li></ul></li>"
                "<li>2026: Di Last</li></ul>",
                ["Bo Second", "Cy Third"],
            ),
        ],
        ids=["table", "list"],
    )
    async def test_row_comes_back_whole(self, service, listed, whole):
        service.html = f"{PRIZES}<h2>By year</h2>{listed}</main>"
        answer = await service(url=PAGE, query=PRIZE_QUESTION, max_chars=700)
        text = answer["data"]["markdown"]
        assert all(part in text for part in whole), text

    async def test_number_that_begins_many_rows_favours_none(self, service):
        rows = "".join(f"<tr><td>2025</td><td>Entry {number}</td></tr>" for number in range(30))
        service.html = f"{PRIZES}<h2>All</h2><table><tr><th>Year</th><th>Name</th></tr>{rows}</table></main>"
        answer = await service(url=PAGE, query=PRIZE_QUESTION, max_chars=700)
        assert "the harbour prize was won" in answer["data"]["markdown"]

    async def test_score_is_found_where_the_page_says_scored(self, service):
        told = "<p>Torres scored late in extra time, for a 1-0 win.</p>"
        other = _long_section("Teams", "Both teams came by train, slept in the city and met the press.")
        service.html = f"<title>The final</title><main><h1>The final</h1><p>A match.</p>{other}{told}{other}</main>"
        answer = await service(url=PAGE, query="What was the score of the final?", max_chars=800)
        assert "1-0" in answer["data"]["markdown"]


class TestWordsSentToTheSearchEngine:
    @pytest.mark.parametrize(
        ("question", "sent"),
        [
            ("How many bones does an adult human have?", "bones adult human"),
            ("Who won the 2026 Nobel Prize in Physics and for what?", "won 2026 Nobel Prize in Physics"),
            ("How do I get rid of \"blue screen of death\" on a laptop?", "get rid \"blue screen of death\" laptop"),
            ("what is the best c++ library for json site:example.org -java", "best c++ library for json site:example.org -java"),
            ("Which foods are not safe for dogs or cats?", "foods not safe for dogs or cats"),
            ("Who wrote The Lord of the Rings and when?", "wrote The Lord of the Rings"),
            ("How do I write a will in Ohio?", "write a will Ohio"),
            ("What is the capital of Australia?", "capital Australia"),
            ("How do I undo a commit in git?", "undo commit git"),
        ],
    )
    async def test_bing_gets_the_words_that_carry_the_question(self, service, question, sent):
        await service("/v1/search", query=question, search_options={"engine": "bing"}, scrape_results=False)
        assert parse_qs(urlsplit(service.visits[0]).query)["q"] == [sent]

    @pytest.mark.parametrize(
        "question",
        [
            "how tall is Everest",
            "What is it like to be a bat?",
            "What is it that makes us who we are?",
            "What is the difference between who and whom?",
            "Where do we come from and where are we going?",
            "How I Met Your Mother Schauspieler und Rollen in der letzten Staffel",
            "Was ist der höchste Berg in den Alpen und wie hoch ist er?",
            "Quel est le plus haut sommet de France et qui y est monté ?",
            "富士山の高さは何メートルですか",
        ],
    )
    async def test_query_goes_unchanged_when_short_or_foreign_or_made_of_small_words(self, service, question):
        await service("/v1/search", query=question, search_options={"engine": "bing"}, scrape_results=False)
        assert parse_qs(urlsplit(service.visits[0]).query)["q"] == [question]

    async def test_duckduckgo_gets_the_whole_question(self, service):
        await service("/v1/search", query=PRIZE_QUESTION, search_options={"engine": "duckduckgo"}, scrape_results=False)
        assert parse_qs(urlsplit(service.visits[0]).query)["q"] == [PRIZE_QUESTION]


@pytest.mark.parametrize("option", ["include_tags", "exclude_tags"])
async def test_selector_that_is_not_valid_is_refused_before_the_visit(service, option):
    for _ in range(6):  # More than the breaker takes.
        answer = await service(url=PAGE, **{option: ["main", "div[["]})
        assert (answer["error_code"], answer["error"]) == ("bad_request", f"An entry of {option} is not a valid CSS selector")
    assert service.visits == []
    service.html = "<main><p>Still read</p></main>"
    assert (await service(url=PAGE, include_tags=["p"]))["data"]["markdown"] == "Still read"


async def test_invalid_selector_is_not_tried_in_a_second_browser(service):
    get_state().browser.allow_playwright_fallback = True
    service.html = starsearch_scrape.InvalidSelectorError("wait_for")
    answer = await service(url=PAGE, wait_for="div[[")
    assert answer["error_code"] == "bad_request"
    assert service.visits == [PAGE]


async def test_command_comes_with_the_text_that_introduces_it(service):
    near = "To remove a branch from a remote repository on the command line, the branch must be merged in the remote repository."
    service.html = (
        "<title>Branches</title><main><h1>Branches</h1><p>All about them.</p><h2>In short</h2>"
        "<p>You can remove a branch from the remote repository on the command line like this:</p>"
        "<h3>Usage</h3><pre><code>tool push -d origin NAME</code></pre>"
        + "".join(f"<h2>Note {number}</h2><p>{near} {'It is so. ' * 15}</p>" for number in range(12)) + "</main>"
    )
    answer = await service(url=PAGE, query="How do I remove a remote branch on the command line?", max_chars=1200)
    assert "tool push -d origin NAME" in answer["data"]["markdown"]
