"""Tests for Huginn's StarSearch JSON-lines bridge."""

import hashlib
import json

import pytest

from huginn import starsearch_scrape
from huginn.models import Action, ActionType, OutputFormat, ScrapeOptions
from huginn.utils import scrape_options_kwargs


class FakeReader:
    def __init__(self, responses):
        self.responses = [json.dumps(response).encode() + b"\n" for response in responses]

    async def readline(self):
        return self.responses.pop(0)


class FakeWriter:
    def __init__(self):
        self.payloads = []
        self.closed = False

    def write(self, data):
        self.payloads.append(json.loads(data.decode()))

    async def drain(self):
        return None

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def egress(*, proxied=False, server="http://proxy.local:8080", username=""):
    return {
        "gateway_enforced": True,
        "mode": "upstream" if proxied else "direct",
        "upstream_scheme": "http" if proxied else None,
        "upstream_identity": (
            hashlib.sha256(f"{server}\0{username}".encode()).hexdigest()
            if proxied
            else None
        ),
        "resolution": "local_frozen",
    }


def test_handshake_reads_tcp_token_file(monkeypatch, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("a" * 64)
    token_file.chmod(0o600)
    monkeypatch.setenv("HUGINN_STARSEARCH_TOKEN_FILE", str(token_file))

    payload = starsearch_scrape._handshake("test-client")

    assert payload == {
        "starsearch": "1.0",
        "client_version": "test-client",
        "auth_token": "a" * 64,
    }


def test_handshake_rejects_broad_tcp_token_permissions(monkeypatch, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("a" * 64)
    token_file.chmod(0o644)
    monkeypatch.setenv("HUGINN_STARSEARCH_TOKEN_FILE", str(token_file))

    with pytest.raises(RuntimeError, match="0600 or stricter"):
        starsearch_scrape._handshake("test-client")


@pytest.mark.asyncio
async def test_daemon_status_reports_live_capacity(monkeypatch):
    reader = FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {
            "ok": True,
            "sid": "",
            "result": {
                "daemon_version": "0.3.0",
                "active_sessions": 2,
                "capacity": 5,
                "available": 3,
            },
        },
    ])
    writer = FakeWriter()

    async def fake_open_connection(*args, **kwargs):
        return reader, writer

    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:7676")
    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)
    status = await starsearch_scrape.daemon_status()

    assert status["reachable"] is True
    assert status["capacity"] == 5
    assert status["available"] == 3
    assert writer.payloads[-1]["cmd"] == "status"


@pytest.mark.asyncio
async def test_fetch_page_honors_session_options_cookies_actions_and_screenshot(monkeypatch):
    reader = FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": egress(proxied=True)}},
        {"ok": True, "sid": "sid-1", "result": {}},  # cookies
        {"ok": True, "sid": "sid-1", "result": {"status": 200}},  # navigate
        {"ok": True, "sid": "sid-1", "result": {}},  # click
        {"ok": True, "sid": "sid-1", "result": {}},  # type
        {"ok": True, "sid": "sid-1", "result": {"data": "cG5n"}},
        {"ok": True, "sid": "sid-1", "result": {"html": "<main>ok</main>"}},
        {"ok": True, "sid": "sid-1", "result": {}},  # document state
        {"ok": True, "sid": "sid-1", "result": {}},  # close
    ])
    writer = FakeWriter()

    async def fake_open_connection(*args, **kwargs):
        return reader, writer

    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)

    html, screenshot, descriptor = await starsearch_scrape._fetch_page(
        "127.0.0.1:7676",
        "https://example.com/private",
        timeout=2,
        cookies={"session": "secret"},
        proxy={"server": "http://proxy.local:8080"},
        locale="fr-CA",
        actions=[
            {"type": "click", "selector": "#open"},
            {"type": "type", "selector": "#query", "text": "hello"},
            {"type": "screenshot"},
        ],
        screenshot=True,
    )

    assert html == "<main>ok</main>"
    assert screenshot == "cG5n"
    assert descriptor == egress(proxied=True)
    commands = [payload.get("cmd") for payload in writer.payloads]
    assert commands == [
        None,
        "new_session",
        "set_cookies",
        "navigate",
        "click",
        "type",
        "screenshot",
        "get_content",
        "evaluate",
        "close_session",
    ]
    opts = writer.payloads[1]["opts"]
    assert opts["proxy"] == {"server": "http://proxy.local:8080"}
    assert opts["locale"] == "fr-CA"
    assert writer.payloads[2]["cookies"][0]["domain"] == "example.com"
    assert writer.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("features", "action", "sent"), [
    (["document_id", "press_key"], {"key": "Enter", "selector": "#q"}, {"cmd": "press_key", "key": "Enter", "selector": "#q"}),
    (["document_id", "press_key"], {}, {"cmd": "press_key", "key": "Enter"}),
    # No real key press for this key, or none at all: the page is told of one, as before.
    (["document_id", "press_key"], {"key": "a"}, {"cmd": "evaluate"}),
    (["document_id"], {"key": "Enter"}, {"cmd": "evaluate"}),
    (None, {"key": "Enter"}, {"cmd": "evaluate"}),
])
async def test_a_press_is_a_real_key_where_the_daemon_has_one(monkeypatch, features, action, sent):
    class Reader:
        async def readline(self):
            cmd = writer.payloads[-1].get("cmd")
            result = {
                "new_session": {"sid": "sid-1", "egress": egress()},
                "status": {} if features is None else {"features": features},
                "get_content": {"html": "<main>ok</main>"},
            }.get(cmd, {})
            return json.dumps({"compatible": True, "ok": True, "sid": "sid-1", "result": result}).encode()

    writer = FakeWriter()

    async def connect(*args, **kwargs):
        return Reader(), writer

    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", connect)

    await starsearch_scrape._fetch_page("127.0.0.1:7676", "https://example.com", actions=[{"type": "press", **action}])

    after_visit = writer.payloads[[p.get("cmd") for p in writer.payloads].index("navigate") + 1:]
    pressed = [p for p in after_visit if p["cmd"] == "press_key" or "KeyboardEvent" in p.get("script", "")]
    assert [{k: v for k, v in p.items() if k != "script"} for p in pressed] == [{"v": 1, "sid": "sid-1", **sent}]


@pytest.mark.asyncio
async def test_fetch_page_accepts_pydantic_action_enum(monkeypatch):
    reader = FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": egress()}},
        {"ok": True, "sid": "sid-1", "result": {}},  # navigate
        {"ok": True, "sid": "sid-1", "result": {"value": True}},  # the selector is valid
        {"ok": True, "sid": "sid-1", "result": {}},  # wait_for
        {"ok": True, "sid": "sid-1", "result": {"html": "<main>ok</main>"}},
        {"ok": True, "sid": "sid-1", "result": {}},  # close
    ])
    writer = FakeWriter()

    async def fake_open_connection(*args, **kwargs):
        return reader, writer

    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)
    action = Action(type=ActionType.WAIT_FOR_SELECTOR, selector="h1", timeout=5000)

    html, _, descriptor = await starsearch_scrape._fetch_page(
        "127.0.0.1:7676",
        "https://example.com",
        actions=[action.model_dump()],
    )

    assert html == "<main>ok</main>"
    assert descriptor["gateway_enforced"] is True
    wait_command = writer.payloads[4]
    assert wait_command["cmd"] == "wait_for"
    assert wait_command["selector"] == "h1"
    assert wait_command["timeout_s"] == 5


def test_scrape_options_kwargs_serializes_action_enum_to_json_value():
    options = ScrapeOptions(
        actions=[Action(type=ActionType.WAIT_FOR_SELECTOR, selector="main")]
    )

    payload = scrape_options_kwargs(options)

    assert payload["actions"][0]["type"] == "wait_for_selector"


@pytest.mark.asyncio
async def test_fetch_page_does_not_ignore_navigation_error(monkeypatch):
    reader = FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": egress()}},
        {"ok": False, "sid": "sid-1", "error": "SSRFBlocked"},
        {"ok": True, "sid": "sid-1", "result": {}},
    ])
    writer = FakeWriter()

    async def fake_open_connection(*args, **kwargs):
        return reader, writer

    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)

    with pytest.raises(RuntimeError, match="navigate failed: SSRFBlocked"):
        await starsearch_scrape._fetch_page(
            "127.0.0.1:7676", "http://127.0.0.1/admin", timeout=1
        )
    assert writer.payloads[-1]["cmd"] == "close_session"


@pytest.mark.asyncio
async def test_fetch_page_rejects_daemon_without_socket_egress_contract(monkeypatch):
    reader = FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1"}},
        {"ok": True, "sid": "sid-1", "result": {}},
    ])
    writer = FakeWriter()

    async def fake_open_connection(*args, **kwargs):
        return reader, writer

    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)

    with pytest.raises(ValueError, match="missing its egress descriptor"):
        await starsearch_scrape._fetch_page("127.0.0.1:7676", "https://example.com")
    assert [payload.get("cmd") for payload in writer.payloads] == [
        None,
        "new_session",
        "close_session",
    ]


@pytest.mark.asyncio
async def test_fetch_page_rejects_mismatched_upstream_identity(monkeypatch):
    wrong = egress(proxied=True)
    wrong["upstream_identity"] = "f" * 64
    reader = FakeReader([
        {"starsearch": "1.0", "compatible": True},
        {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": wrong}},
        {"ok": True, "sid": "sid-1", "result": {}},
    ])
    writer = FakeWriter()

    async def fake_open_connection(*args, **kwargs):
        return reader, writer

    monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", fake_open_connection)

    with pytest.raises(ValueError, match="does not match its proxy lease"):
        await starsearch_scrape._fetch_page(
            "127.0.0.1:7676",
            "https://example.com",
            proxy={"server": "http://proxy.local:8080"},
        )
    assert writer.payloads[-1]["cmd"] == "close_session"


def test_html_conversion_applies_include_and_exclude_selectors():
    data = starsearch_scrape._html_to_scrapedata(
        """
        <html><head><title>Selectors</title></head><body><main>
          <section class="keep"><h1>Wanted</h1><div class="ad">Noise</div></section>
          <section class="drop">Unwanted</section>
        </main></body></html>
        """,
        "https://example.com",
        [OutputFormat.MARKDOWN, OutputFormat.HTML],
        True,
        include_tags=[".keep"],
        exclude_tags=[".ad"],
    )

    assert "Wanted" in data.markdown
    assert "Noise" not in data.markdown
    assert "Unwanted" not in data.markdown
    assert "class=\"keep\"" in data.html


def test_links_include_nav_when_not_main_content_only():
    html = """
    <html><head><title>Nav Links</title></head><body>
      <nav><a href="https://site.test/menu">Menu</a></nav>
      <header><a href="https://site.test/home">Home</a></header>
      <main><a href="https://site.test/article">Article</a></main>
      <footer><a href="https://site.test/about">About</a></footer>
    </body></html>
    """
    # only_main_content=False (site mapping / crawl discovery): every link,
    # including the nav/header/footer that content extraction strips.
    full = starsearch_scrape._html_to_scrapedata(
        html, "https://site.test", [OutputFormat.LINKS], False,
    )
    assert set(full.links) == {
        "https://site.test/menu",
        "https://site.test/home",
        "https://site.test/article",
        "https://site.test/about",
    }
    # only_main_content=True (default content extraction): nav/header/footer
    # stripped, so only the main-content link remains — prior behavior unchanged.
    main_only = starsearch_scrape._html_to_scrapedata(
        html, "https://site.test", [OutputFormat.LINKS], True,
    )
    assert main_only.links == ["https://site.test/article"]


class FakeDaemon:
    """A daemon that gives every new session the same answer to its navigate."""

    def __init__(self, navigate_answer):
        self.navigate_answer = navigate_answer
        self.sessions = 0

    async def open_connection(self, *args, **kwargs):
        self.sessions += 1
        reader = FakeReader([
            {"starsearch": "1.0", "compatible": True},
            {"ok": True, "sid": "sid-1", "result": {"sid": "sid-1", "egress": egress()}},
            {"sid": "sid-1", **self.navigate_answer},
            {"ok": True, "sid": "sid-1", "result": {}},
        ])
        return reader, FakeWriter()


@pytest.fixture
def daemon_answering(monkeypatch):
    def start(navigate_answer):
        daemon = FakeDaemon(navigate_answer)
        monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:7676")
        monkeypatch.setattr(starsearch_scrape.asyncio, "open_connection", daemon.open_connection)
        return daemon

    return start


# What StarSearch answers to a visit that became a download, word for word.
REFUSED_DOWNLOAD = {
    "ok": False,
    "error": "DownloadRefused",
    "detail": "the address is a download, and this session's browser refuses downloads; the tab keeps its page",
}


# The same shape, for a session with downloads on whose visit cannot name its
# one download. Only the error field is read, so the words of the detail do not matter.
AMBIGUOUS_DOWNLOAD = {
    "ok": False,
    "error": "AmbiguousDownload",
    "detail": "the visit started a download and cannot say which one is its own",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [REFUSED_DOWNLOAD, AMBIGUOUS_DOWNLOAD, {"ok": False, "error": "DownloadRefused"}])
async def test_a_visit_that_became_a_download_is_a_file_download_and_no_new_session_asks_again(daemon_answering, answer):
    daemon = daemon_answering(answer)

    with pytest.raises(starsearch_scrape.FileDownloadError) as refused:
        await starsearch_scrape.scrape("https://alice:Secret@files.example/a.zip?token=Secret", retries=3)

    assert daemon.sessions == 1
    text = str(refused.value)
    assert text.startswith("https://files.example/a.zip is a file download, not a page")
    assert "a browser session with allow_downloads=true" in text and "download it directly" in text
    assert "Secret" not in text and "DownloadRefused" not in text and "AmbiguousDownload" not in text


@pytest.mark.parametrize("kind", ["DownloadRefused", "AmbiguousDownload"])
def test_both_download_answers_are_kinds_the_daemon_gives(kind):
    """So a caller of a browser session is told the kind, and not "no known kind of error"."""
    assert starsearch_scrape.StarSearchError("navigate", kind, "a detail").public == f"StarSearch navigate failed: {kind}"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    {"ok": False, "error": "NavigationFailed", "detail": "net::ERR_CONNECTION_RESET"},
    # The category has its own place. A detail that names another one is not read.
    {"ok": False, "error": "NavigationFailed", "detail": "net::ERR_ABORTED at https://x.example/DownloadRefused"},
    {"ok": False, "error": "NavigationFailed: DownloadRefused"},
])
async def test_another_daemon_error_is_still_asked_again_and_stays_what_it_was(daemon_answering, answer):
    daemon = daemon_answering(answer)

    with pytest.raises(starsearch_scrape.StarSearchError, match="navigate failed: NavigationFailed"):
        await starsearch_scrape.scrape("https://files.example/page", retries=2)

    assert daemon.sessions == 2

