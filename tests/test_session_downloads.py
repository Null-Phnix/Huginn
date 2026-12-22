"""Files a browser session downloaded, through Huginn's session routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import urllib.parse
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.routers import browser_sessions
from huginn.session_downloads import (
    PIECE_BYTES,
    PieceError,
    checked_began,
    checked_piece,
    content_disposition,
    is_download_id,
)
from huginn.starsearch_scrape import _response_error
from huginn.state import get_state, reset_state

KEY = "key-a"
AUTH = {"Authorization": f"Bearer {KEY}"}
SID = "sid-dl"
# Ids as Chromium makes them for downloads.
F = "0f000000-0000-4000-8000-000000000001"
G = "0f000000-0000-4000-8000-000000000002"
DOC = "9A549576D794090277ED49DB4F62AF4C"


def _egress() -> dict:
    return {
        "gateway_enforced": True,
        "mode": "direct",
        "upstream_scheme": None,
        "upstream_identity": None,
        "resolution": "local_frozen",
    }


class FakeDaemon:
    """A StarSearch daemon with a session's download folder, as main answers for it.

    `files` maps a download's id to its bytes and whether it is complete.
    `piece_bytes` is the daemon's piece size. `tamper(offset, piece)` may
    change a piece before it is sent. `began` is what a visit to a `.pdf`
    lists as begun.
    """

    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, bool]] = {}
        self.piece_bytes = PIECE_BYTES
        self.knows_downloads = True
        self.tamper = None
        self.began: object = [{"id": F, "suggested_filename": "report.pdf"}]
        self.calls: list[dict] = []
        # A command name mapped to (error, detail) the daemon answers it with.
        self.errors: dict[str, tuple[str, str | None]] = {}
        self.listing = None
        self.list_gate: asyncio.Event | None = None
        self.list_entered = asyncio.Event()
        self.close_gate: asyncio.Event | None = None
        self.close_entered = asyncio.Event()
        self.closed = 0

    def fail(self, payload: dict, error: str, detail: str | None = None):
        raise _response_error({"ok": False, "error": error, "detail": detail}, payload["cmd"])

    async def __call__(self, payload: dict, timeout: float = 30.0) -> dict:
        self.calls.append(payload)
        cmd = payload["cmd"]
        if cmd in {"list_downloads", "get_download"} and not self.knows_downloads:
            self.fail(payload, f"ParseError: unknown variant `{cmd}`, expected one of `status`")
        if cmd in self.errors:
            self.fail(payload, *self.errors[cmd])
        if cmd == "new_session":
            result = {"sid": SID, "daemon_instance_id": "a" * 32, "egress": _egress()}
            return {"ok": True, "sid": SID, "result": result}
        if cmd == "list_downloads" and self.list_gate:
            self.list_entered.set()
            await self.list_gate.wait()
        if cmd == "list_downloads" and self.listing is not None:
            return {"ok": True, "sid": SID, "result": {"downloads": self.listing}}
        if cmd == "list_downloads":
            downloads = [
                {"id": download_id, "size": len(body), "complete": complete}
                for download_id, (body, complete) in sorted(self.files.items())
            ]
            return {"ok": True, "sid": SID, "result": {"downloads": downloads}}
        if cmd == "get_download":
            return {"ok": True, "sid": SID, "result": self.piece(payload)}
        if cmd == "navigate" and payload["url"].endswith(".pdf"):
            # A visit that became a download: what began, and the page the tab still shows.
            result = {"download": {"began": self.began}, "document_id": DOC}
            return {"ok": True, "sid": SID, "result": result}
        if cmd == "navigate" and payload["url"].endswith(".zip"):
            self.fail(
                payload,
                "DownloadRefused",
                f"{payload['url']} is a download and this session may not download",
            )
        if cmd == "close_session":
            self.close_entered.set()
            if self.close_gate:
                await self.close_gate.wait()
            self.closed += 1
            return {"ok": True, "sid": SID, "result": {"closed": True, "warnings": []}}
        return {"ok": True, "sid": SID, "result": {"url": payload.get("url")}}

    def piece(self, payload: dict) -> dict:
        download_id, offset = payload["id"], payload["offset"]
        if download_id not in self.files:
            self.fail(payload, "DownloadNotFound", f"download {download_id}, offset {offset}")
        body, complete = self.files[download_id]
        if not complete:
            self.fail(payload, "DownloadNotComplete", f"download {download_id}, offset {offset}")
        data = body[offset : offset + self.piece_bytes]
        piece = {
            "id": download_id,
            "offset": offset,
            "size": len(body),
            "data": base64.b64encode(data).decode(),
            "last": offset + len(data) >= len(body),
        }
        if self.tamper:
            piece = self.tamper(offset, piece)
        return piece


@pytest.fixture(autouse=True)
def clean_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def daemon(monkeypatch) -> FakeDaemon:
    fake = FakeDaemon()
    monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", fake)
    monkeypatch.setattr(
        "huginn.routers.browser_sessions.daemon_status",
        AsyncMock(return_value={"configured": True, "reachable": True, "instance_id": "a" * 32}),
    )
    return fake


@pytest.fixture
def config() -> HuginnConfig:
    config = HuginnConfig()
    config.server.api_key = KEY
    return config


def _client(config: HuginnConfig) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://127.0.0.1")


async def _open(client: AsyncClient, **options) -> dict:
    response = await client.post("/v1/browser/sessions", json=options, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _file_url(download_id: str) -> str:
    query = urllib.parse.urlencode({"download_id": download_id})
    return f"/v1/browser/sessions/{SID}/downloads/file?{query}"


async def _navigate(client: AsyncClient, url: str):
    return await client.post(
        f"/v1/browser/sessions/{SID}/commands",
        json={"command": "navigate", "url": url},
        headers=AUTH,
    )


@pytest.mark.asyncio
async def test_downloads_are_off_unless_the_session_asks(daemon, config):
    async with _client(config) as client:
        session = await _open(client)
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert daemon.calls[0]["opts"]["capabilities"]["download"] is False
    assert session["allow_downloads"] is False
    assert listed.status_code == 403
    assert listed.json()["detail"]["code"] == "downloads_disabled"
    assert "allow_downloads=true" in listed.json()["detail"]["message"]
    assert [call["cmd"] for call in daemon.calls] == ["new_session"]


@pytest.mark.asyncio
async def test_downloads_need_a_configured_api_key(daemon):
    async with _client(HuginnConfig()) as client:
        response = await client.post("/v1/browser/sessions", json={"allow_downloads": True})

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "downloads_auth_required"
    assert daemon.calls == []


@pytest.mark.asyncio
async def test_a_session_with_downloads_lists_them_by_id(daemon, config):
    daemon.files = {G: (b"12345", True), F: (b"12", False)}
    async with _client(config) as client:
        session = await _open(client, allow_downloads=True)
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert daemon.calls[0]["opts"]["capabilities"]["download"] is True
    assert session["allow_downloads"] is True
    # As the daemon gives them: no file name, which comes only with `began`.
    assert listed.json()["downloads"] == [
        {"id": F, "size": 2, "complete": False},
        {"id": G, "size": 5, "complete": True},
    ]
    assert "files" not in listed.json()


@pytest.mark.asyncio
async def test_another_key_cannot_read_a_sessions_files(daemon, config):
    daemon.files = {F: (b"secret", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        # Huginn has one key at a time: a caller with the next key is another caller.
        config.server.api_key = "key-b"
        other = {"Authorization": "Bearer key-b"}
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=other)
        fetched = await client.get(_file_url(F), headers=other)

    assert listed.status_code == 404
    assert fetched.status_code == 404
    assert listed.json()["detail"]["code"] == "session_not_found"
    assert [call["cmd"] for call in daemon.calls] == ["new_session", "list_downloads"]


@pytest.mark.asyncio
async def test_a_session_huginn_did_not_open_has_no_files_here(daemon, config):
    async with _client(config) as client:
        response = await client.get("/v1/browser/sessions/someone-else/downloads", headers=AUTH)

    assert response.status_code == 404
    assert daemon.calls == []


@pytest.mark.asyncio
async def test_a_file_larger_than_one_piece_arrives_whole(daemon, config):
    body = bytes(range(256)) * (PIECE_BYTES // 256) + b"tail of the file"
    daemon.files = {F: (body, True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-length"] == str(len(body))
    assert response.headers["content-type"] == "application/octet-stream"
    assert hashlib.sha256(response.content).hexdigest() == hashlib.sha256(body).hexdigest()
    pieces = [call for call in daemon.calls if call["cmd"] == "get_download"]
    assert [call["offset"] for call in pieces] == [0, PIECE_BYTES]
    # The daemon is asked by id, and for nothing by name.
    assert all(call["id"] == F and "name" not in call for call in pieces)


@pytest.mark.asyncio
async def test_a_first_piece_at_the_wrong_offset_is_refused(daemon, config):
    daemon.files = {F: (b"0123456789", True)}
    daemon.tamper = lambda offset, piece: {**piece, "offset": offset + 1}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"offset": 0},  # the first piece again, in place of the second
        {"size": 11},  # the file grew between pieces
    ],
)
async def test_a_later_piece_that_does_not_fit_ends_the_body_early(daemon, config, change):
    daemon.files = {F: (b"0123456789", True)}
    daemon.piece_bytes = 4
    daemon.tamper = lambda offset, piece: {**piece, **change} if offset == 4 else piece
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        with pytest.raises(RuntimeError, match="response already started") as raised:
            await client.get(_file_url(F), headers=AUTH)

    # The headers were sent, so the server can only end the body early.
    assert raised.value.__cause__.detail["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
async def test_a_download_that_is_not_complete_is_not_sent(daemon, config):
    daemon.files = {F: (b"0123", False)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    detail = response.json()["detail"]
    assert response.status_code == 409
    assert detail["code"] == "download_incomplete"
    assert detail["retryable"] is True
    assert "complete is true" in detail["message"]


@pytest.mark.asyncio
async def test_the_file_is_named_by_its_id_in_the_header(daemon, config):
    daemon.files = {F: (b"%PDF-1.7", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-disposition"] == f'attachment; filename="{F}"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == b"%PDF-1.7"


@pytest.mark.asyncio
async def test_a_name_from_a_page_is_passed_on_as_data_and_reaches_no_header(daemon, config):
    name = 'a"b\r\nSet-Cookie: x=1; \\ é.pdf'
    daemon.began = [{"id": F, "suggested_filename": name}]
    daemon.files = {F: (b"%PDF-1.7", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        visit = await _navigate(client, "https://example.com/report.pdf")
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)
        fetched = await client.get(_file_url(F), headers=AUTH)

    # The visit's answer has the name, as JSON.
    assert visit.json()["result"]["download"]["began"] == [{"id": F, "suggested_filename": name}]
    # Nothing else has it: not the list, and no header of any of the three answers.
    assert listed.json()["downloads"] == [{"id": F, "size": 8, "complete": True}]
    for response in (visit, listed, fetched):
        assert "set-cookie" not in response.headers
        values = " ".join(response.headers.values())
        assert "Set-Cookie" not in values and "é" not in values and ".pdf" not in values
    assert fetched.headers["content-disposition"] == f'attachment; filename="{F}"'


def test_only_a_download_id_names_a_file_in_the_header():
    assert content_disposition(F) == f'attachment; filename="{F}"'
    for other in ['x"; filename="evil', "report.pdf", F + "\r\nSet-Cookie: x=1"]:
        with pytest.raises(ValueError):
            content_disposition(other)


NOT_IDS = ["../etc/passwd", "..", "a/b", "report.pdf", F.upper(), F + "0", F[:-1], "x" * 36, F + "\n"]


@pytest.mark.parametrize("value", NOT_IDS + ["", None, 7])
def test_what_is_not_a_download_id(value):
    assert is_download_id(F)
    assert not is_download_id(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("download_id", NOT_IDS)
async def test_what_is_not_a_download_id_is_never_asked_of_the_daemon(daemon, config, download_id):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(download_id), headers=AUTH)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_download_id"
    assert "get_download" not in [call["cmd"] for call in daemon.calls]


@pytest.mark.asyncio
async def test_an_old_starsearch_is_refused_when_the_session_opens(daemon, config):
    daemon.knows_downloads = False
    async with _client(config) as client:
        response = await client.post(
            "/v1/browser/sessions", json={"allow_downloads": True}, headers=AUTH
        )

    detail = response.json()["detail"]
    assert response.status_code == 502
    assert detail["code"] == "starsearch_downloads_unsupported"
    assert "Update StarSearch" in detail["message"]
    assert [call["cmd"] for call in daemon.calls] == [
        "new_session",
        "list_downloads",
        "close_session",
    ]
    assert SID not in get_state().browser_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "began",
    [
        [{"id": F, "suggested_filename": "report.pdf"}],
        # None began, and two: the list says what began, not whose it is.
        [],
        [{"id": F, "suggested_filename": "report.pdf"}, {"id": G, "suggested_filename": "ad.exe"}],
    ],
)
async def test_a_visit_that_becomes_a_download_passes_on_what_began(daemon, config, began):
    daemon.began = began
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await _navigate(client, "https://example.com/report.pdf")

    assert response.status_code == 200
    assert response.json()["result"] == {"download": {"began": began}, "document_id": DOC}


BAD_BEGAN = [
    None,
    {},
    F,
    [F],
    [{"id": F}],
    [{"suggested_filename": "report.pdf"}],
    [{"id": "report.pdf", "suggested_filename": "report.pdf"}],
    [{"id": F.upper(), "suggested_filename": "report.pdf"}],
    [{"id": F, "suggested_filename": 7}],
    [{"id": F, "suggested_filename": "a" * 256}],
    # 128 letters of two bytes each: 256 bytes.
    [{"id": F, "suggested_filename": "é" * 128}],
    # Half of a surrogate pair is not text that can be sent on.
    [{"id": F, "suggested_filename": "report\ud800.pdf"}],
    # Not an entry at all, beside one that is.
    [{"id": F, "suggested_filename": "report.pdf"}, None],
    # One that is wrong beside one that is right.
    [{"id": F, "suggested_filename": "report.pdf"}, {"id": G}],
]


@pytest.mark.asyncio
@pytest.mark.parametrize("began", BAD_BEGAN)
async def test_a_list_of_begun_downloads_that_is_not_one_is_not_passed_on(daemon, config, began):
    daemon.began = began
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await _navigate(client, "https://example.com/report.pdf")

    detail = response.json()["detail"]
    assert response.status_code == 502
    assert detail["code"] == "invalid_daemon_response"
    # The visit went through, so asking again could begin the download a second time.
    assert detail["retryable"] is False
    assert "do not repeat it" in detail["message"]
    assert "List the session's downloads" in detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["a" * 255, "é" * 127, "é" * 127 + "a", "報告.pdf", ""])
async def test_a_suggested_name_of_at_most_255_bytes_is_passed_on(daemon, config, name):
    daemon.began = [{"id": F, "suggested_filename": name}]
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await _navigate(client, "https://example.com/report.pdf")

    assert response.status_code == 200
    assert response.json()["result"]["download"]["began"] == [{"id": F, "suggested_filename": name}]


def test_a_download_with_no_list_at_all_is_not_one():
    for result in [{"download": None}, {"download": []}, {"download": {}}, {"download": "x"}]:
        with pytest.raises(ValueError):
            checked_began(result)
    # A page's answer has no download, and a name of 255 letters is the longest.
    checked_began({"url": "https://example.com/", "status": 200})
    checked_began(None)
    checked_began({"download": {"began": [{"id": F, "suggested_filename": "a" * 255}]}})


@pytest.mark.asyncio
async def test_a_page_s_answer_is_passed_on_as_before(daemon, config):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await _navigate(client, "https://example.com/")

    assert response.status_code == 200
    assert response.json()["result"] == {"url": "https://example.com/"}


@pytest.mark.asyncio
async def test_a_refused_download_says_how_to_allow_it(daemon, config):
    async with _client(config) as client:
        await _open(client)
        response = await _navigate(client, "https://example.com/file.zip")

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "downloads_disabled"
    assert "allow_downloads=true" in response.json()["detail"]["message"]


@pytest.mark.asyncio
async def test_a_visit_whose_downloads_could_not_be_read_has_its_own_code(daemon, config):
    daemon.errors["navigate"] = ("AmbiguousDownload", "https://example.com/report.pdf?token=Secret")
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await _navigate(client, "https://example.com/report.pdf?token=Secret")
        daemon.errors.clear()
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    detail = response.json()["detail"]
    assert response.status_code == 409
    assert detail["code"] == "ambiguous_download"
    assert detail["retryable"] is False
    assert "List the session's downloads" in detail["message"]
    assert "Secret" not in detail["message"]
    # The session is kept, so its downloads can be listed.
    assert listed.status_code == 200
    assert SID in get_state().browser_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["SessionNotFound", "SessionClosed"])
async def test_a_command_on_a_session_the_daemon_no_longer_has_forgets_it(daemon, config, category):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors["navigate"] = (category, "the visit ran out of time, and its stop was not confirmed")
        response = await _navigate(client, "https://example.com/")
        again = await _navigate(client, "https://example.com/")

    detail = response.json()["detail"]
    assert response.status_code == 502
    assert detail["code"] == "browser_command_failed"
    assert detail["retryable"] is False
    assert category in detail["message"]
    assert "Open a new one" in detail["message"]
    assert SID not in get_state().browser_sessions
    assert SID not in get_state().browser_session_locks
    # Huginn does not know the session any more, and does not ask the daemon again.
    assert again.status_code == 404
    assert [call["cmd"] for call in daemon.calls].count("navigate") == 1


@pytest.mark.asyncio
async def test_a_command_that_fails_for_another_reason_keeps_the_session(daemon, config):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors["navigate"] = ("NavigationTimeout", None)
        response = await _navigate(client, "https://example.com/")

    assert response.status_code == 502
    assert response.json()["detail"]["retryable"] is True
    assert "Open a new one" not in response.json()["detail"]["message"]
    assert SID in get_state().browser_sessions


INCOMPLETE = "at most 6 of 10 characters were typed: Secret lost. Read or clear the field before typing again"


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "error", "detail", "code", "retryable", "says"), [
    # A second try would put the text in twice.
    ("type", "TypeIncomplete", INCOMPLETE, "type_incomplete", False, "at most 6 of 10 characters"),
    ("type", "TypeIncomplete", "Secret", "type_incomplete", False, "Read or clear the field"),
    # Nobody knows whether these were done.
    ("type", "TypeFailed: Secret", None, "browser_command_failed", False, "Look at the page"),
    ("click", "ClickFailed: Secret", None, "browser_command_failed", False, "Look at the page"),
    ("scroll", "ScrollFailed: Secret", None, "browser_command_failed", False, "Look at the page"),
    ("evaluate", "EvaluateFailed: Secret", None, "browser_command_failed", False, "Look at the page"),
    ("go_back", "GoBackFailed: Secret", None, "browser_command_failed", False, "Look at the page"),
    ("go_forward", "GoForwardFailed: Secret", None, "browser_command_failed", False, "Look at the page"),
    # The page was not touched, and the element may still come.
    ("click", "ElementNotFound", None, "browser_command_failed", True, "ElementNotFound"),
    # The page was not touched, and the answer stays the same.
    ("click", "CapabilityDenied", None, "browser_command_failed", False, "CapabilityDenied"),
    ("get_cookies", "CapabilityDenied", None, "browser_command_failed", False, "CapabilityDenied"),
    # These change nothing.
    ("hover", "HoverFailed: Secret", None, "browser_command_failed", True, "HoverFailed"),
    ("wait_for", "WaitForTimeout", None, "browser_command_failed", True, "WaitForTimeout"),
    ("get_content", "GetContentFailed: Secret", None, "browser_command_failed", True, "GetContentFailed"),
    ("screenshot", "ScreenshotFailed: Secret", None, "browser_command_failed", True, "ScreenshotFailed"),
])
async def test_a_failed_command_may_be_repeated_only_when_that_does_nothing_twice(
    daemon, config, command, error, detail, code, retryable, says
):
    async with _client(config) as client:
        await _open(client, allow_evaluate=True)
        daemon.errors[command] = (error, detail)
        fields = {"selector": "#a", "text": "0123456789"}
        if command == "evaluate":
            fields = {"script": "1"}
        elif command in {"scroll", "go_back", "go_forward", "get_content", "get_cookies", "screenshot"}:
            fields = {}
        response = await client.post(
            f"/v1/browser/sessions/{SID}/commands", json={"command": command, **fields}, headers=AUTH
        )

    answer = response.json()["detail"]
    assert (response.status_code, answer["code"], answer["retryable"]) == (502, code, retryable)
    assert says in answer["message"] and "Secret" not in answer["message"]
    assert ("Look at the page" in answer["message"]) == (says == "Look at the page")
    assert SID in get_state().browser_sessions


@pytest.mark.asyncio
async def test_a_visit_to_a_site_with_an_invalid_certificate_says_so_and_keeps_the_session(daemon, config):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors["navigate"] = ("CertificateInvalid", "the site's certificate is not valid: net::ERR_CERT_DATE_INVALID")
        response = await _navigate(client, "https://expired.example/")

    detail = response.json()["detail"]
    assert (response.status_code, detail["code"], detail["retryable"]) == (502, "ssl_error", False)
    assert "certificate is not valid" in detail["message"] and "ERR_CERT_DATE_INVALID" in detail["message"]
    assert SID in get_state().browser_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["SessionNotFound", "SessionClosed"])
async def test_closing_a_session_the_daemon_no_longer_has_is_already_closed(daemon, config, category):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors["close_session"] = (category, None)
        tracked = await client.delete(f"/v1/browser/sessions/{SID}", headers=AUTH)
        unknown = await client.delete("/v1/browser/sessions/someone-else", headers=AUTH)

    assert tracked.status_code == 200
    assert tracked.json()["status"] == "already_closed"
    assert SID not in get_state().browser_sessions
    assert unknown.status_code == 200
    assert unknown.json()["status"] == "already_closed"


def _piece(**change) -> dict:
    piece = {
        "id": F,
        "offset": 0,
        "size": 4,
        "data": base64.b64encode(b"abcd").decode(),
        "last": True,
    }
    return {**piece, **change}


def _checked(piece, offset: int = 0, size: int | None = None):
    return checked_piece(piece, download_id=F, offset=offset, size=size)


def test_a_piece_that_fits_gives_its_bytes_its_size_and_whether_it_is_the_last():
    assert _checked(_piece()) == (b"abcd", 4, True)
    assert _checked(_piece(size=9, last=False)) == (b"abcd", 9, False)
    # The daemon sends no `complete` with a piece, and one that does is not refused for it.
    assert _checked(_piece(complete=True)) == (b"abcd", 4, True)


@pytest.mark.parametrize(
    "piece",
    [
        _piece(last=False),  # the bytes reach the end, the flag says more follow
        _piece(size=8, data="", last=False),  # empty before the end: would loop forever
        _piece(data="YWJj!ZA=="),  # "abcd" with a stray mark a loose decoder drops
        _piece(id=G),  # another download
        _piece(id=None),
        {key: value for key, value in _piece().items() if key != "id"},
    ],
)
def test_a_piece_that_contradicts_itself_is_refused(piece):
    with pytest.raises(PieceError):
        _checked(piece)


def test_a_piece_past_the_end_of_the_file_is_refused():
    with pytest.raises(PieceError, match="past the file"):
        _checked(_piece(size=2))


def test_a_piece_larger_than_starsearch_sends_is_refused():
    data = base64.b64encode(bytes(PIECE_BYTES + 1)).decode()
    piece = _piece(size=PIECE_BYTES + 2, data=data, last=False)
    with pytest.raises(PieceError, match="past the file"):
        _checked(piece)


@pytest.mark.parametrize(
    "piece",
    [
        _piece(offset=False),  # equal to 0, and not an offset
        _piece(offset=0.0),
        _piece(size=4.0),
        _piece(size=-4),
        _piece(data=7),
        _piece(data="é"),  # non-ASCII: base64 raises ValueError, not binascii.Error
        None,
        "piece",
    ],
)
def test_a_piece_field_of_the_wrong_type_is_refused(piece):
    with pytest.raises(PieceError):
        _checked(piece)


def test_a_file_that_changes_size_between_pieces_is_refused():
    with pytest.raises(PieceError, match="changed size"):
        _checked(_piece(offset=1, size=5), offset=1, size=6)


def test_a_later_piece_at_offset_true_is_refused():
    """Four bytes from byte 1 end a file of 5, so only the type of the offset is wrong."""
    assert _checked(_piece(offset=1, size=5), offset=1, size=5) == (b"abcd", 5, True)
    with pytest.raises(PieceError, match="another offset"):
        _checked(_piece(offset=True, size=5), offset=1, size=5)


@pytest.mark.asyncio
async def test_a_first_piece_of_non_ascii_data_is_a_json_error(daemon, config):
    daemon.files = {F: (b"abcd", True)}
    daemon.tamper = lambda offset, piece: {**piece, "data": "é"}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "invalid_daemon_response"


BAD_LISTS = [
    [{"id": "", "size": 1, "complete": True}],
    [{"id": "report.pdf", "size": 1, "complete": True}],
    [{"id": "../" + F, "size": 1, "complete": True}],
    [{"id": F.upper(), "size": 1, "complete": True}],
    [{"id": 7, "size": 1, "complete": True}],
    [{"size": 1, "complete": True}],
    [{"id": F, "size": -1, "complete": True}],
    [{"id": F, "size": 1.0, "complete": True}],
    [{"id": F, "size": True, "complete": True}],
    [{"id": F, "size": 1, "complete": "yes"}],
    [{"id": F, "size": 1}],
    [F],
    {},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", BAD_LISTS)
async def test_a_list_of_downloads_that_is_not_one_is_refused(daemon, config, listing):
    daemon.listing = listing
    async with _client(config) as client:
        opened = await client.post(
            "/v1/browser/sessions", json={"allow_downloads": True}, headers=AUTH
        )
        daemon.listing = None
        await _open(client, allow_downloads=True)
        daemon.listing = listing
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert opened.status_code == 502
    assert opened.json()["detail"]["code"] == "browser_session_create_failed"
    assert listed.status_code == 502
    assert listed.json()["detail"]["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
async def test_a_list_in_the_shape_from_before_ids_is_refused(daemon, config, monkeypatch):
    """`files` with names was an early shape. No released daemon gave it."""
    async with _client(config) as client:
        await _open(client, allow_downloads=True)

        async def by_name(payload: dict, timeout: float = 30.0) -> dict:
            files = [{"name": "a.pdf", "size": 1, "complete": True}]
            return {"ok": True, "sid": SID, "result": {"files": files}}

        monkeypatch.setattr("huginn.routers.browser_sessions.daemon_command", by_name)
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert listed.status_code == 502
    assert listed.json()["detail"]["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["SessionNotFound", "SessionClosed"])
async def test_a_refused_download_named_like_an_error_keeps_the_session(daemon, config, word):
    async with _client(config) as client:
        await _open(client)
        refused = await _navigate(client, f"https://example.com/{word}.zip")
        after = await _navigate(client, "https://example.com/")

    assert refused.status_code == 403
    assert after.status_code == 200
    assert SID in get_state().browser_sessions


# What the daemon can refuse a read with, and what Huginn makes of each.
DAEMON_REFUSALS = [
    ("DownloadNotFound", 404, "download_not_found", False),
    ("DownloadNotComplete", 409, "download_incomplete", True),
    ("InvalidDownloadId", 422, "invalid_download_id", False),
    ("CapabilityDenied", 403, "downloads_disabled", False),
    # Anything else is the daemon's trouble, and may pass.
    ("DownloadReadFailed", 502, "browser_download_failed", True),
    ("InvalidOffset", 502, "browser_download_failed", True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "status", "code", "retryable"), DAEMON_REFUSALS)
async def test_each_refusal_of_the_daemon_has_its_status_and_code(
    daemon, config, category, status, code, retryable
):
    daemon.errors["get_download"] = (category, f"download {F}, offset 0")
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    detail = response.json()["detail"]
    assert response.status_code == status
    assert (detail["code"], detail["retryable"], detail["layer"]) == (code, retryable, "starsearch")
    assert SID in get_state().browser_sessions


@pytest.mark.asyncio
async def test_a_list_the_daemon_could_not_make_may_be_asked_again(daemon, config):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors["list_downloads"] = ("DownloadListFailed", "Permission denied (os error 13)")
        response = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "browser_download_failed"
    assert response.json()["detail"]["retryable"] is True


@pytest.mark.asyncio
async def test_a_detail_that_reads_like_a_category_does_not_choose_the_error(daemon, config):
    daemon.errors["get_download"] = ("DownloadReadFailed", "CapabilityDenied: I/O error")
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(F), headers=AUTH)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "browser_download_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["list_downloads", "get_download"])
@pytest.mark.parametrize("category", ["SessionNotFound", "SessionClosed"])
async def test_a_session_the_daemon_lost_is_forgotten(daemon, config, command, category):
    daemon.files = {F: (b"abcd", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors[command] = (category, None)
        if command == "list_downloads":
            response = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)
        else:
            response = await client.get(_file_url(F), headers=AUTH)

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "session_not_found"
    assert response.json()["detail"]["retryable"] is False
    assert SID not in get_state().browser_sessions
    assert SID not in get_state().browser_session_locks


class _WatchedLock(asyncio.Lock):
    """Says when somebody asks for it while another holds it."""

    def __init__(self) -> None:
        super().__init__()
        self.wanted = asyncio.Event()

    async def acquire(self) -> bool:
        if self.locked():
            self.wanted.set()
        return await super().acquire()


@pytest.mark.asyncio
async def test_a_close_waits_for_a_download_list_in_flight(daemon, config):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        lock = get_state().browser_session_locks[SID] = _WatchedLock()
        daemon.list_entered = asyncio.Event()
        daemon.list_gate = asyncio.Event()
        listing = asyncio.create_task(
            client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)
        )
        closing = None
        try:
            await asyncio.wait_for(daemon.list_entered.wait(), timeout=5)
            closing = asyncio.create_task(
                client.delete(f"/v1/browser/sessions/{SID}", headers=AUTH)
            )
            # It reached the lock that the list holds, so from here it can only wait.
            await asyncio.wait_for(lock.wanted.wait(), timeout=5)
            for _ in range(10):
                await asyncio.sleep(0)
            assert not closing.done()
            closed_before_list_ended = any(call["cmd"] == "close_session" for call in daemon.calls)
        finally:
            daemon.list_gate.set()
        listed = await asyncio.wait_for(listing, timeout=5)
        closed = await asyncio.wait_for(closing, timeout=5)

    assert not closed_before_list_ended
    assert listed.status_code == 200
    assert closed.json()["status"] == "closed"


async def _stream(config: HuginnConfig, send) -> None:
    """Fetch the download F through the ASGI app."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/v1/browser/sessions/{SID}/downloads/file",
        "raw_path": f"/v1/browser/sessions/{SID}/downloads/file".encode(),
        "query_string": f"download_id={F}".encode(),
        "headers": [(b"authorization", f"Bearer {KEY}".encode()), (b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }

    async def receive():
        await asyncio.sleep(3600)

    await create_app(config)(scope, receive, send)


async def _stream_and_meddle(config: HuginnConfig, meddle) -> list[bytes]:
    """Fetch the download F, calling `meddle()` after the first piece is sent."""
    bodies: list[bytes] = []

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            bodies.append(message["body"])
            if len(bodies) == 1:
                await meddle()

    with pytest.raises(RuntimeError, match="response already started"):
        await _stream(config, send)
    return bodies


@pytest.mark.asyncio
async def test_a_session_that_expires_between_pieces_ends_the_body(daemon, config):
    daemon.files = {F: (b"0123456789", True)}
    daemon.piece_bytes = 4
    async with _client(config) as client:
        await _open(client, allow_downloads=True)

    async def expire():
        get_state().browser_sessions[SID]["expires_at"] = 0

    bodies = await _stream_and_meddle(config, expire)

    assert bodies == [b"0123"]
    offsets = [call["offset"] for call in daemon.calls if call["cmd"] == "get_download"]
    assert offsets == [0]
    assert daemon.calls[-1]["cmd"] == "close_session"


@pytest.mark.asyncio
async def test_a_session_closed_between_pieces_ends_the_body(daemon, config):
    daemon.files = {F: (b"0123456789", True)}
    daemon.piece_bytes = 4
    async with _client(config) as client:
        await _open(client, allow_downloads=True)

        async def close():
            await client.delete(f"/v1/browser/sessions/{SID}", headers=AUTH)

        bodies = await _stream_and_meddle(config, close)

    assert bodies == [b"0123"]
    offsets = [call["offset"] for call in daemon.calls if call["cmd"] == "get_download"]
    assert offsets == [0]


@pytest.mark.asyncio
async def test_a_session_reopened_under_the_same_id_is_not_read_mid_stream(daemon, config):
    daemon.files = {F: (b"0123456789", True)}
    daemon.piece_bytes = 4
    async with _client(config) as client:
        await _open(client, allow_downloads=True)

        async def reopen_with_other_bytes():
            # The fake daemon gives every session the same id.
            await client.delete(f"/v1/browser/sessions/{SID}", headers=AUTH)
            await _open(client, allow_downloads=True)
            daemon.files = {F: (b"abcdefghij", True)}

        bodies = await _stream_and_meddle(config, reopen_with_other_bytes)

    assert bodies == [b"0123"]
    offsets = [call["offset"] for call in daemon.calls if call["cmd"] == "get_download"]
    assert offsets == [0]


@pytest.mark.asyncio
async def test_the_first_piece_is_let_go_after_it_is_sent(daemon, config, monkeypatch):
    daemon.files = {F: (b"0123456789", True)}
    daemon.piece_bytes = 4
    freed: list[bytes] = []

    class Piece(bytes):
        def __del__(self):
            freed.append(bytes(self))

    def watched(*args, **kwargs):
        chunk, size, is_last = checked_piece(*args, **kwargs)
        return Piece(chunk), size, is_last

    monkeypatch.setattr("huginn.routers.browser_sessions.checked_piece", watched)
    freed_before_the_last: list[bytes] = []

    def note(offset, piece):
        if offset == 8:
            freed_before_the_last.extend(freed)
        return piece

    daemon.tamper = note
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
    sent = []

    async def send(message):
        sent.append(len(message.get("body", b"")))

    await _stream(config, send)
    assert sum(sent) == 10
    assert b"0123" in freed_before_the_last


@pytest.mark.asyncio
@pytest.mark.parametrize("times", [1, 2])
async def test_a_request_cancelled_while_it_opens_leaves_no_session(daemon, config, times):
    """The second cancel comes while StarSearch is still closing the session."""
    daemon.list_gate, daemon.close_gate = asyncio.Event(), asyncio.Event()
    async with _client(config) as client:
        opening = asyncio.create_task(
            client.post("/v1/browser/sessions", json={"allow_downloads": True}, headers=AUTH)
        )
        await asyncio.wait_for(daemon.list_entered.wait(), timeout=5)
        opening.cancel()
        await asyncio.wait_for(daemon.close_entered.wait(), timeout=5)
        if times == 2:
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(opening, timeout=5)
        daemon.close_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, timeout=5)
    await asyncio.wait_for(asyncio.gather(*browser_sessions._closing), timeout=5)

    assert daemon.closed == 1
    assert SID not in get_state().browser_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck", [False, True])
async def test_a_failed_clean_up_is_logged_without_an_address(daemon, config, caplog, monkeypatch, stuck):
    monkeypatch.setattr(browser_sessions, "_DISCARD_SECONDS", 0.05)
    daemon.knows_downloads = False
    if stuck:
        daemon.close_gate = asyncio.Event()
    else:
        daemon.errors["close_session"] = ("SessionCrashed", "at https://a.example/?token=Secret")
    async with _client(config) as client:
        response = await asyncio.wait_for(
            client.post("/v1/browser/sessions", json={"allow_downloads": True}, headers=AUTH), timeout=5
        )

    assert response.json()["detail"]["code"] == "starsearch_downloads_unsupported"
    lines = [r.getMessage() for r in caplog.records if r.name == "huginn.routers.browser_sessions"]
    assert len(lines) == 1
    assert ("TimeoutError" if stuck else "SessionCrashed") in lines[0]
    assert "Secret" not in lines[0] and "a.example" not in lines[0]
