"""
Regression tests for fetch redirects and get_content selectors.

- The fetch plane reported every StarSearch page as the requested URL with
  HTTP 200, so a delisted product that 302'd to a category page looked like a
  broken product page.
- An empty page surfaced as a bare "StarSearch returned no usable content".
- The browser-session get_content command dropped its selector and returned
  the whole page (2 MB on shop pages).
- The noise filter matched "ad" as a substring, so classes like "header",
  "lead" or "page-loaded" got deleted along with real content.
"""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import starsearch_scrape
from huginn.models import OutputFormat
from huginn.starsearch_scrape import (
    StarSearchEmptyPageError,
    StarSearchProtocolError,
    is_noise_class,
)
from tests.test_starsearch_scrape import FakeReader, FakeWriter, egress

REQUESTED = "https://shop.example/en/desktop-memory/170858/ripjaws.html"
LANDED = "https://shop.example/en/1022/desktop-memory"


def _session(*command_results):
    return FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": egress()}},
        *({"ok": True, "sid": "sid-1", "result": result} for result in command_results),
        {"ok": True, "sid": "sid-1", "result": {}},  # close
    ])


@pytest.fixture
def daemon(monkeypatch):
    holder = {}

    def install(reader):
        writer = FakeWriter()
        holder["writer"] = writer

        async def fake_open_connection(*args, **kwargs):
            return reader, writer

        monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)
        monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:7676")
        monkeypatch.setattr(starsearch_scrape, "EMPTY_CONTENT_RETRY_DELAY_S", 0)
        return holder

    return install


class TestNavigationMetadata:
    async def test_redirect_reports_final_url_and_status(self, daemon):
        daemon(_session(
            {"url": LANDED, "status": 200},
            {"html": "<html><title>Desktop Memory</title><main>RAM</main></html>", "url": LANDED},
        ))

        data = await starsearch_scrape.scrape(REQUESTED, formats=[OutputFormat.MARKDOWN], retries=1)

        assert data.metadata["url"] == LANDED
        assert data.metadata["source_url"] == REQUESTED
        assert data.metadata["redirected"] is True
        assert data.metadata["status_code"] == 200
        assert data.metadata["status_code_reported"] is True

    async def test_real_error_status_is_passed_through(self, daemon):
        daemon(_session(
            {"url": REQUESTED, "status": 404},
            {"html": "<main>Not found</main>"},
        ))

        data = await starsearch_scrape.scrape(REQUESTED, retries=1)

        assert data.metadata["status_code"] == 404
        assert data.metadata["redirected"] is False

    async def test_old_daemon_without_navigation_info_keeps_old_shape(self, daemon):
        daemon(_session({}, {"html": "<main>ok</main>"}))

        data = await starsearch_scrape.scrape(REQUESTED, retries=1)

        assert data.metadata["url"] == REQUESTED
        assert data.metadata["status_code"] == 200
        assert data.metadata["status_code_reported"] is False

    async def test_get_content_url_wins_over_navigate_url(self, daemon):
        """A client-side redirect after load shows up in get_content's url."""
        daemon(_session({"url": REQUESTED, "status": 200}, {"html": "<main>x</main>", "url": LANDED}))

        data = await starsearch_scrape.scrape(REQUESTED, retries=1)

        assert data.metadata["url"] == LANDED


class TestStatusBelongsToTheDocument:
    @staticmethod
    def _state(url, status):
        return {"value": json.dumps({"type": "text/html", "url": url, "status": status})}

    async def _metadata(self, daemon, *results):
        daemon(_session(*results))
        return (await starsearch_scrape.scrape(REQUESTED, retries=1)).metadata

    async def test_status_of_the_page_a_script_moved_to(self, daemon):
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 200}, {"html": "<main>gone</main>", "url": LANDED}, self._state(LANDED, 404)
        )
        assert (metadata["url"], metadata["status_code"], metadata["status_code_reported"]) == (LANDED, 404, True)

    async def test_status_after_a_reload_at_the_same_address(self, daemon):
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 503}, {"html": "<main>x</main>", "url": REQUESTED}, self._state(REQUESTED, 200)
        )
        assert metadata["status_code"] == 200

    async def test_move_between_two_reads(self, daemon):
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 200},
            {"html": "", "url": REQUESTED}, self._state(REQUESTED, 200),
            {"html": "<main>down</main>", "url": LANDED}, self._state(LANDED, 503),
        )
        assert metadata["status_code"] == 503

    @pytest.mark.parametrize("state", [{}, {"value": json.dumps({"url": "https://third.example/", "status": 404})}])
    async def test_status_of_another_page_is_not_reported(self, daemon, state):
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 500}, {"html": "<main>x</main>", "url": LANDED}, state
        )
        assert metadata["status_code_reported"] is False

    @pytest.mark.parametrize("shape", [lambda html: {"html": html}, lambda html: html])
    async def test_reply_without_an_address_is_read_again_after_a_move(self, daemon, shape):
        """The HTML of one page must not get the address and status of the next."""
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 200},
            shape("<main><h1>old</h1></main>"), self._state(LANDED, 404),
            shape("<title>new</title><main>gone</main>"), self._state(LANDED, 404),
        )
        assert (metadata["title"], metadata["url"], metadata["status_code"]) == ("new", LANDED, 404)

    @pytest.mark.parametrize("shape", [lambda html: {"html": html}, lambda html: html])
    async def test_page_that_moves_twice_is_read_where_it_rests(self, daemon, shape):
        third = "https://third.example/"
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 200},
            shape("<main>a</main>"), self._state(LANDED, 200),
            shape("<main>b</main>"), self._state(third, 404),
            shape("<main>c</main>"), self._state(third, 404),
        )
        assert (metadata["url"], metadata["status_code"]) == (third, 404)

    async def test_unknown_address_after_a_move_is_not_the_first_one(self, daemon):
        """The HTML may be from anywhere by now, so the first address and status do not belong to it."""
        with pytest.raises(RuntimeError, match="kept moving"):
            await self._metadata(
                daemon, {"url": REQUESTED, "status": 200},
                {"html": "<main>a</main>"}, self._state(LANDED, 200),
                {"html": "<main>b</main>"}, {}, {"html": "<main>b</main>"}, {},
            )

    async def test_move_is_remembered_while_waiting_for_a_blank_page(self, daemon):
        with pytest.raises(RuntimeError, match="kept moving"):
            await self._metadata(
                daemon, {"url": REQUESTED, "status": 200},
                {"html": ""}, self._state(LANDED, 200), {"html": ""}, self._state(LANDED, 200),
                *[{"html": "<main>where?</main>"}, {}] * 3,
            )

    @pytest.mark.parametrize("address", ["about:blank", "  ", "not an address"])
    async def test_address_that_is_not_of_the_web_is_unknown(self, daemon, address):
        metadata = await self._metadata(daemon, {"status": 200}, {"html": "<main>x</main>", "url": address}, {})
        assert (metadata["url"], metadata["url_reported"]) == (REQUESTED, False)

    async def test_password_of_a_landing_address_is_taken_out(self, daemon):
        landed = LANDED.replace("//", "//alice:Secret@")
        metadata = await self._metadata(
            daemon, {"url": landed, "status": 200}, {"html": "<main>x</main>", "url": landed}, self._state(landed, 200)
        )
        assert metadata["url"] == LANDED

    async def test_unknown_landing_address_is_said_to_be_unknown(self, daemon):
        metadata = await self._metadata(daemon, {"status": 404}, {"html": "<main>x</main>"}, {})
        assert (metadata["url"], metadata["url_reported"], metadata["redirected"]) == (REQUESTED, False, None)
        assert "did not say where" in str(StarSearchEmptyPageError(REQUESTED, None, 200))

    async def test_page_that_never_rests_is_an_error(self, daemon):
        moves = [x for n in range(3) for x in ({"html": "<main>a</main>"}, self._state(f"https://m{n}.example/", 200))]
        with pytest.raises(RuntimeError, match="kept moving"):
            await self._metadata(daemon, {"url": REQUESTED}, *moves)

    async def test_page_is_kept_when_the_browser_moves_on_to_a_pdf(self, daemon):
        moved = {"value": json.dumps({"type": "application/pdf", "url": LANDED, "status": 404})}
        metadata = await self._metadata(
            daemon, {"url": REQUESTED, "status": 200}, {"html": "<main>here</main>", "url": REQUESTED}, moved
        )
        assert (metadata["url"], metadata["status_code"]) == (REQUESTED, 200)

    async def test_status_past_599_is_a_status(self, daemon):
        metadata = await self._metadata(daemon, {"url": REQUESTED, "status": 999}, {"html": "<main>x</main>"}, {})
        assert metadata["status_code"] == 999


class TestMalformedDaemonReplies:
    @pytest.mark.parametrize("status", [False, True, "503", 0, 1000, 200.0])
    async def test_invalid_status_is_no_success(self, daemon, status):
        daemon(_session({"url": REQUESTED, "status": status}, {"html": "<main>x</main>"}, {}))
        with pytest.raises(StarSearchProtocolError, match="invalid HTTP status"):
            await starsearch_scrape.scrape(REQUESTED, retries=1)

    async def test_invalid_address_is_no_page_address(self, daemon):
        daemon(_session({"url": 42, "status": 200}, {"html": "<main>x</main>"}, {}))
        with pytest.raises(StarSearchProtocolError, match="address"):
            await starsearch_scrape.scrape(REQUESTED, retries=1)

    def test_invalid_status_does_not_reach_the_metadata(self):
        with pytest.raises(StarSearchProtocolError):
            starsearch_scrape._html_to_scrapedata("<p>x</p>", REQUESTED, [OutputFormat.MARKDOWN], True, status_code="503")

    @pytest.mark.parametrize("content", [None, {}, {"html": None}, {"html": 5}, []])
    async def test_reply_without_html_is_not_a_blank_page(self, daemon, content):
        daemon(_session({"status": 200}, content, {}))
        with pytest.raises(StarSearchProtocolError, match="no HTML"):
            await starsearch_scrape.scrape(REQUESTED, retries=1)

    @pytest.mark.parametrize(
        "state",
        ["text", None, [], {"value": "{broken"}, {"value": "null"}, {"value": "[1]"}, {"value": 7},
         {"value": '{"type": 5}'}, {"value": '{"status": "404"}'}],
    )
    async def test_malformed_document_state_leaves_the_page_readable(self, daemon, state):
        blank = {"html": "<body></body>"}
        daemon(_session({"status": 200}, blank, state, {"html": "<main>here</main>"}, state))
        data = await starsearch_scrape.scrape(REQUESTED, retries=1)
        assert data.markdown == "here"
        assert data.metadata["status_code"] == 200


class TestEmptyPage:
    async def test_empty_page_is_read_again_before_giving_up(self, daemon):
        holder = daemon(_session(
            {"url": LANDED, "status": 200},
            {"html": ""},
            {},  # document state
            {"html": ""},
            {},
            {"html": "<main>settled</main>"},
        ))

        data = await starsearch_scrape.scrape(REQUESTED, retries=1)

        assert "settled" in data.markdown
        commands = [payload.get("cmd") for payload in holder["writer"].payloads]
        assert commands.count("get_content") == 3

    async def test_empty_page_error_says_where_the_browser_ended_up(self, daemon):
        daemon(_session({"url": LANDED, "status": 200}, {"html": ""}, {}, {"html": ""}, {}, {"html": ""}))

        with pytest.raises(StarSearchEmptyPageError) as info:
            await starsearch_scrape.scrape(REQUESTED, retries=3)

        message = str(info.value)
        assert LANDED in message
        assert f"redirected from {REQUESTED}" in message
        assert "HTTP 200" in message

    async def test_empty_page_is_not_retried_with_new_sessions(self, daemon):
        holder = daemon(_session({}, {"html": ""}, {}, {"html": ""}, {}, {"html": ""}, {}))

        with pytest.raises(StarSearchEmptyPageError):
            await starsearch_scrape.scrape(REQUESTED, retries=3)

        commands = [payload.get("cmd") for payload in holder["writer"].payloads]
        assert commands.count("new_session") == 1
        assert commands.count("get_content") == 3

    def test_maps_to_empty_content_error_code(self):
        from huginn.models import ErrorCode
        from huginn.utils import _map_exception_to_error_code

        err = StarSearchEmptyPageError(REQUESTED, LANDED, 200)
        assert _map_exception_to_error_code(err) == ErrorCode.EMPTY_CONTENT

    def test_circuit_open_error_maps_to_circuit_open(self):
        """The mapping key had a stray space and never matched."""
        from huginn.circuit_breaker import CircuitOpenError
        from huginn.models import ErrorCode
        from huginn.utils import _map_exception_to_error_code

        assert _map_exception_to_error_code(CircuitOpenError()) == ErrorCode.CIRCUIT_OPEN

    async def test_empty_page_does_not_count_against_the_host(self, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        from huginn.circuit_breaker import CircuitBreaker
        from huginn.domain_rate_limiter import DomainRateLimiter
        from huginn.scraper import Scraper

        cb = CircuitBreaker(failure_threshold=2)
        rl = MagicMock(spec=DomainRateLimiter)
        rl.acquire_or_wait = AsyncMock(return_value=0.0)
        rl.record_outcome = AsyncMock()
        scraper = Scraper(AsyncMock(), circuit_breaker=cb, rate_limiter=rl)
        monkeypatch.setattr(
            scraper, "_scrape_impl", AsyncMock(side_effect=StarSearchEmptyPageError(REQUESTED, LANDED, 200))
        )

        for _ in range(4):
            with pytest.raises(StarSearchEmptyPageError):
                await scraper.scrape(REQUESTED)
        assert not cb.is_open("shop.example")


class TestNoiseClass:
    @pytest.mark.parametrize(
        "css_class",
        ["header", "page-header", "lead", "shadow-sm", "p-padding", "download-link",
         "product-grid-loaded", "breadcrumb", "readonly", "thread"],
    )
    def test_content_classes_are_kept(self, css_class):
        assert not is_noise_class(css_class)

    @pytest.mark.parametrize(
        "css_class",
        ["ad", "ads", "ad-slot", "top_ad", "sidebar", "sidebar-left", "navbar", "main-nav",
         "sidenav", "cookie-banner", "popup", "modal-dialog", "Sponsored"],
    )
    def test_chrome_classes_are_dropped(self, css_class):
        assert is_noise_class(css_class)

    def test_lead_paragraph_survives_conversion(self):
        html = (
            "<html><body><main><p class='lead'>Ripjaws V 64GB kit</p>"
            "<div class='ad-slot'>Buy now</div></main></body></html>"
        )
        data = starsearch_scrape._html_to_scrapedata(html, REQUESTED, [OutputFormat.MARKDOWN], True)
        assert "Ripjaws V 64GB kit" in data.markdown
        assert "Buy now" not in data.markdown


class TestSessionGetContentSelector:
    PAGE = (
        "<html><head><script type='application/ld+json'>{\"name\": \"Ripjaws\"}</script></head>"
        "<body><div class='product'>A</div><div class='product'>B</div>" + "x" * 5000 + "</body></html>"
    )

    @pytest.fixture
    def session(self, monkeypatch):
        from huginn.state import get_state

        sent = []
        replies = []

        async def command(payload, timeout=30.0):
            sent.append(payload)
            return replies.pop(0)

        monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", command)
        state = get_state()
        state.browser_sessions.clear()
        state.browser_sessions["sid-1"] = {
            "created_at": 1_700_000_000.0,
            "last_active_at": 1_700_000_000.0,
            "expires_at": 4_700_000_000.0,
            "max_idle_s": 120,
            "locale": "en-US",
            "human_level": 1,
            "allowed_domains": [],
            "allow_internal_network": False,
            "proxy_configured": False,
            "egress": egress(),
        }
        yield sent, replies
        state.browser_sessions.clear()

    async def _get_content(self, json):
        from huginn.api import create_app
        from huginn.config import HuginnConfig

        app = create_app(HuginnConfig())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            return await client.post("/v1/browser/sessions/sid-1/commands", json=json)

    async def test_selector_is_forwarded(self, session):
        sent, replies = session
        replies.append({"ok": True, "result": {"html": "<div>A</div>", "text": "A", "matches": 1}})

        resp = await self._get_content({"command": "get_content", "selector": ".product"})

        assert resp.status_code == 200
        assert sent[-1]["selector"] == ".product"
        assert resp.json()["result"]["matches"] == 1

    async def test_old_daemon_full_page_is_narrowed_by_huginn(self, session):
        _, replies = session
        replies.append({"ok": True, "result": {"html": self.PAGE, "text": "..."}})

        resp = await self._get_content(
            {"command": "get_content", "selector": "script[type=\"application/ld+json\"]"}
        )

        result = resp.json()["result"]
        assert result["matches"] == 1
        assert result["filtered_by"] == "huginn"
        assert "Ripjaws" in result["html"]
        assert "xxxx" not in result["html"]

    @pytest.mark.parametrize(
        "result",
        [
            None,
            "  ",
            {"html": ""},
            {"html": " \n"},
            {},
            {"html": None},
            {"html": False},
            {"html": PAGE, "matches": None},
            {"html": PAGE, "matches": False},
            {"html": PAGE, "matches": True},
            {"html": PAGE, "matches": -1},
            {"html": PAGE, "matches": "2"},
            {"html": PAGE, "matches": 0},
            {"html": "", "matches": 1},
            {"html": "  ", "matches": 1},
            {"html": "", "matches": 0, "text": "the whole page"},
            {"matches": 1},
            {"html": PAGE, "matches": 1, "selector": "body"},
        ],
    )
    async def test_reply_that_may_not_be_filtered_is_an_error(self, session, result):
        _, replies = session
        replies.append({"ok": True, "result": result})

        resp = await self._get_content({"command": "get_content", "selector": ".product"})

        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "invalid_daemon_response"

    @pytest.mark.parametrize("result", [{"html": "", "matches": 0}, "<p>other</p>", {"html": "<p>other</p>"}])
    async def test_nothing_matched_is_a_success(self, session, result):
        _, replies = session
        replies.append({"ok": True, "result": result})

        resp = await self._get_content({"command": "get_content", "selector": ".product"})

        assert resp.status_code == 200
        assert (resp.json()["result"]["matches"], resp.json()["result"]["html"]) == (0, "")

    async def test_whole_page_is_not_parsed_on_the_event_loop(self, session, monkeypatch):
        import threading

        from huginn.routers import browser_sessions

        _, replies = session
        replies.append({"ok": True, "result": {"html": self.PAGE}})
        ran_on = []
        real = browser_sessions._select_content
        monkeypatch.setattr(
            browser_sessions, "_select_content", lambda *args: ran_on.append(threading.current_thread()) or real(*args)
        )
        await self._get_content({"command": "get_content", "selector": ".product"})
        assert ran_on and ran_on[0] is not threading.main_thread()

    async def test_no_selector_returns_whole_page(self, session):
        sent, replies = session
        replies.append({"ok": True, "result": {"html": self.PAGE, "text": "..."}})

        resp = await self._get_content({"command": "get_content"})

        assert "selector" not in sent[-1]
        assert resp.json()["result"]["html"] == self.PAGE

    @pytest.mark.parametrize("selector", ["", "   "])
    async def test_empty_selector_is_a_422_not_the_whole_page(self, session, selector):
        """An empty selector was falsy, skipped, and returned the whole page."""
        sent, replies = session
        replies.append({"ok": True, "result": {"html": self.PAGE, "text": "..."}})

        resp = await self._get_content({"command": "get_content", "selector": selector})

        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_selector"
        assert not any(p.get("cmd") == "get_content" for p in sent)

    async def test_invalid_selector_is_a_422(self, session):
        _, replies = session
        replies.append({"ok": True, "result": {"html": self.PAGE, "text": "..."}})

        resp = await self._get_content({"command": "get_content", "selector": "div[[["})

        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_selector"



async def test_rate_limited_engine_is_asked_once_even_when_its_page_cannot_be_read(daemon):
    holder = daemon(_session({"url": "https://www.bing.com/search", "status": 429}, {"nothing": "readable"}))
    with pytest.raises(starsearch_scrape.SearchBlockedError, match="429"):
        await starsearch_scrape.search_web("bing", "cats")
    assert [payload.get("cmd") for payload in holder["writer"].payloads].count("navigate") == 1


async def test_rate_limit_is_kept_when_a_script_moves_on(daemon):
    moved = {"value": json.dumps({"url": "https://www.bing.com/sorry", "status": 200})}
    results = {"html": '<li class="b_algo"><h2><a href="https://a.example/">A</a></h2></li>', "url": "https://www.bing.com/sorry"}
    holder = daemon(_session({"url": "https://www.bing.com/search", "status": 429}, results, moved))
    with pytest.raises(starsearch_scrape.SearchBlockedError, match="429"):
        await starsearch_scrape.search_web("bing", "cats")
    assert [payload.get("cmd") for payload in holder["writer"].payloads].count("navigate") == 1


async def test_rate_limited_page_that_cannot_be_read_is_not_asked_for_again(daemon):
    holder = daemon(_session({"url": REQUESTED, "status": 429}, {"nothing": "readable"}))
    with pytest.raises(StarSearchEmptyPageError) as info:
        await starsearch_scrape.scrape(REQUESTED, retries=3)
    assert info.value.status == 429
    assert [payload.get("cmd") for payload in holder["writer"].payloads].count("navigate") == 1


@pytest.mark.parametrize(
    "replies",
    [
        [{"url": {"not": "text"}, "status": 429}],
        [{}, {"html": "<main>slow down</main>", "url": LANDED}, {"value": json.dumps({"url": LANDED, "status": 429})}, {}],
    ],
)
async def test_rate_limit_seen_anywhere_is_kept_when_the_rest_fails(daemon, replies):
    holder = daemon(_session(*replies))
    with pytest.raises(StarSearchEmptyPageError) as info:
        await starsearch_scrape.scrape(REQUESTED, formats=[OutputFormat.SCREENSHOT], retries=3)
    assert info.value.status == 429
    assert [payload.get("cmd") for payload in holder["writer"].payloads].count("navigate") == 1


async def test_refusal_names_the_page_it_came_from(daemon):
    daemon(_session({"url": LANDED, "status": 429}, {"nothing": "readable"}))
    with pytest.raises(StarSearchEmptyPageError) as info:
        await starsearch_scrape.scrape(REQUESTED, retries=3)
    assert info.value.final_url == LANDED


def _state(**fields):
    return {"value": json.dumps({"type": "text/html", "url": REQUESTED, "status": 200, **fields})}


@pytest.mark.parametrize("wrong", [{"type": ["x"]}, {"url": {"not": "text"}}])
async def test_refusal_counts_when_the_fields_beside_it_are_malformed(daemon, wrong):
    daemon(_session({}, {"html": ""}, _state(status=429, **wrong), {"nothing": "readable"}))
    with pytest.raises(StarSearchEmptyPageError) as info:
        await starsearch_scrape.scrape(REQUESTED, retries=3)
    assert info.value.status == 429


async def test_address_counts_when_the_status_beside_it_is_malformed(daemon):
    daemon(_session({"url": REQUESTED}, *[{"html": "<main>x</main>"}, _state(url=LANDED, status="no")] * 2))
    data = await starsearch_scrape.scrape(REQUESTED, retries=1)
    assert (data.metadata["url"], data.metadata["status_code_reported"]) == (LANDED, False)


@pytest.mark.parametrize("address", [{}, [], 0, False])
async def test_address_of_the_html_that_is_not_text_is_an_error(daemon, address):
    daemon(_session({"url": REQUESTED, "status": 200}, {"html": "<main>x</main>", "url": address}, {}))
    with pytest.raises(StarSearchProtocolError, match="get_content returned an address"):
        await starsearch_scrape.scrape(REQUESTED, retries=1)


@pytest.mark.parametrize("now", [{"status": 429}, {"type": "application/pdf"}])
async def test_page_that_loads_again_before_the_picture_is_read_again(daemon, now):
    """The address is the same, so only the status or the type tells that it is another answer."""
    def read(html, **fields):
        return {"html": f"<main>{html}</main>", "url": REQUESTED}, _state(**fields)

    daemon(_session({}, *read("article"), {"data": "b2xk"}, _state(**now), *read("slow down", **now), {"data": "bmV3"}, _state(**now)))
    navigation = {}
    html, picture, _ = await starsearch_scrape._fetch_page("127.0.0.1:1", REQUESTED, screenshot=True, navigation=navigation)
    assert ("slow down" in html, picture) == (True, "bmV3")
    assert navigation["status"] == now.get("status", 200)
    assert navigation.get("refused", False) is ("status" in now)


@pytest.mark.parametrize("address", ["https://bad host.example/", "mailto:a@a.example", "ftp://a.example/"])
async def test_landing_address_must_be_one_of_the_web(daemon, address):
    daemon(_session({"url": address}, {"html": "<main>x</main>", "url": address}, _state(url=address)))
    data = await starsearch_scrape.scrape(REQUESTED, retries=1)
    assert (data.metadata["url"], data.metadata["url_reported"]) == (REQUESTED, False)


async def test_engine_whose_page_did_not_load_is_not_asked_twice_in_one_turn(daemon):
    session = [
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": egress()}},
        {"ok": False, "error": "NavigationTimeout"},
        {"ok": True, "sid": "sid-1", "result": {}},
    ]
    holder = daemon(FakeReader(session * 3))
    with pytest.raises(starsearch_scrape.StarSearchError, match="NavigationTimeout"):
        await starsearch_scrape.search_web("bing", "cats")
    assert [payload.get("cmd") for payload in holder["writer"].payloads].count("navigate") == 1
