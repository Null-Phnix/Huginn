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
from huginn.session_downloads import PIECE_BYTES, PieceError, checked_piece
from huginn.starsearch_scrape import _response_error
from huginn.state import get_state, reset_state

KEY = "key-a"
AUTH = {"Authorization": f"Bearer {KEY}"}
SID = "sid-dl"


def _egress() -> dict:
    return {
        "gateway_enforced": True,
        "mode": "direct",
        "upstream_scheme": None,
        "upstream_identity": None,
        "resolution": "local_frozen",
    }


class FakeDaemon:
    """A StarSearch daemon with a download folder, as `get_download` answers it.

    `files` maps a name to its bytes and whether it is complete. `piece_bytes`
    is the daemon's piece size. `tamper(offset, piece)` may change a piece
    before it is sent.
    """

    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, bool]] = {}
        self.piece_bytes = PIECE_BYTES
        self.knows_downloads = True
        self.tamper = None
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
            return {"ok": True, "sid": SID, "result": {"files": self.listing}}
        if cmd == "list_downloads":
            files = [
                {"name": name, "size": len(body), "complete": complete}
                for name, (body, complete) in sorted(self.files.items())
            ]
            return {"ok": True, "sid": SID, "result": {"files": files}}
        if cmd == "get_download":
            return {"ok": True, "sid": SID, "result": self.piece(payload)}
        if cmd == "navigate" and payload["url"].endswith(".pdf"):
            return {
                "ok": True,
                "sid": SID,
                "result": {
                    "url": payload["url"],
                    "status": None,
                    "download": {"url": payload["url"], "suggested_filename": "report.pdf"},
                },
            }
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
        name, offset = payload["name"], payload["offset"]
        if name not in self.files:
            self.fail(payload, "DownloadNotFound", "no such file")
        body, complete = self.files[name]
        data = body[offset : offset + self.piece_bytes]
        piece = {
            "name": name,
            "offset": offset,
            "size": len(body),
            "data": base64.b64encode(data).decode(),
            "last": offset + len(data) >= len(body),
            "complete": complete,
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
    return AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://test")


async def _open(client: AsyncClient, **options) -> dict:
    response = await client.post("/v1/browser/sessions", json=options, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _file_url(name: str) -> str:
    return f"/v1/browser/sessions/{SID}/downloads/file?" + urllib.parse.urlencode({"name": name})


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
async def test_a_session_with_downloads_lists_its_files(daemon, config):
    daemon.files = {"b.pdf": (b"12345", True), "a.zip": (b"12", False)}
    async with _client(config) as client:
        session = await _open(client, allow_downloads=True)
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert daemon.calls[0]["opts"]["capabilities"]["download"] is True
    assert session["allow_downloads"] is True
    assert listed.json()["files"] == [
        {"name": "a.zip", "size": 2, "complete": False},
        {"name": "b.pdf", "size": 5, "complete": True},
    ]


@pytest.mark.asyncio
async def test_another_key_cannot_read_a_sessions_files(daemon, config):
    daemon.files = {"secret.pdf": (b"secret", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        # Huginn has one key at a time: a caller with the next key is another caller.
        config.server.api_key = "key-b"
        other = {"Authorization": "Bearer key-b"}
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=other)
        fetched = await client.get(_file_url("secret.pdf"), headers=other)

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
    daemon.files = {"big.bin": (body, True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url("big.bin"), headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-length"] == str(len(body))
    assert response.headers["content-type"] == "application/octet-stream"
    assert hashlib.sha256(response.content).hexdigest() == hashlib.sha256(body).hexdigest()
    offsets = [call["offset"] for call in daemon.calls if call["cmd"] == "get_download"]
    assert offsets == [0, PIECE_BYTES]


@pytest.mark.asyncio
async def test_a_first_piece_at_the_wrong_offset_is_refused(daemon, config):
    daemon.files = {"f.bin": (b"0123456789", True)}
    daemon.tamper = lambda offset, piece: {**piece, "offset": offset + 1}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url("f.bin"), headers=AUTH)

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
    daemon.files = {"f.bin": (b"0123456789", True)}
    daemon.piece_bytes = 4
    daemon.tamper = lambda offset, piece: {**piece, **change} if offset == 4 else piece
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        with pytest.raises(RuntimeError, match="response already started") as raised:
            await client.get(_file_url("f.bin"), headers=AUTH)

    # The headers were sent, so the server can only end the body early.
    assert raised.value.__cause__.detail["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
async def test_an_unfinished_file_is_not_sent(daemon, config):
    daemon.files = {"f.bin": (b"0123", False)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url("f.bin"), headers=AUTH)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "download_incomplete"
    assert response.json()["detail"]["retryable"] is True


@pytest.mark.asyncio
async def test_a_hostile_file_name_reaches_the_header_only_encoded(daemon, config):
    name = 'a"b\r\nSet-Cookie: x=1; \\ é.pdf'
    daemon.files = {name: (b"%PDF-1.7", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(name), headers=AUTH)

    disposition = response.headers["content-disposition"]
    quoted = disposition.split('filename="', 1)[1].split('"', 1)[0]
    encoded = disposition.split("filename*=UTF-8''", 1)[1]
    assert response.status_code == 200
    assert "set-cookie" not in response.headers
    assert quoted == "a_b__Set-Cookie_ x_1_ _ _.pdf"
    assert urllib.parse.unquote(encoded) == name
    assert response.content == b"%PDF-1.7"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["../etc/passwd", "..", "a/b"])
async def test_a_path_is_never_a_download_name(daemon, config, name):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url(name), headers=AUTH)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_download_name"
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
    assert "5e83fc3" in detail["message"]
    assert [call["cmd"] for call in daemon.calls] == [
        "new_session",
        "list_downloads",
        "close_session",
    ]
    assert SID not in get_state().browser_sessions


@pytest.mark.asyncio
async def test_a_visit_that_becomes_a_download_names_the_file(daemon, config):
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.post(
            f"/v1/browser/sessions/{SID}/commands",
            json={"command": "navigate", "url": "https://example.com/report.pdf"},
            headers=AUTH,
        )

    assert response.status_code == 200
    assert response.json()["result"]["download"]["suggested_filename"] == "report.pdf"


@pytest.mark.asyncio
async def test_a_refused_download_says_how_to_allow_it(daemon, config):
    async with _client(config) as client:
        await _open(client)
        response = await client.post(
            f"/v1/browser/sessions/{SID}/commands",
            json={"command": "navigate", "url": "https://example.com/file.zip"},
            headers=AUTH,
        )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "downloads_disabled"
    assert "allow_downloads=true" in response.json()["detail"]["message"]


def _piece(**change) -> dict:
    piece = {
        "name": "f",
        "offset": 0,
        "size": 4,
        "data": base64.b64encode(b"abcd").decode(),
        "last": True,
        "complete": True,
    }
    return {**piece, **change}


@pytest.mark.parametrize(
    "piece",
    [
        _piece(last=False),  # the bytes reach the end, the flag says more follow
        _piece(size=8, data="", last=False),  # empty before the end: would loop forever
        _piece(data="YWJj!ZA=="),  # "abcd" with a stray mark a loose decoder drops
        _piece(name="g"),  # another file
    ],
)
def test_a_piece_that_contradicts_itself_is_refused(piece):
    with pytest.raises(PieceError):
        checked_piece(piece, name="f", offset=0, size=None)


def test_a_piece_past_the_end_of_the_file_is_refused():
    with pytest.raises(PieceError, match="past the file"):
        checked_piece(_piece(size=2), name="f", offset=0, size=None)


def test_a_piece_larger_than_starsearch_sends_is_refused():
    data = base64.b64encode(bytes(PIECE_BYTES + 1)).decode()
    piece = _piece(size=PIECE_BYTES + 2, data=data, last=False)
    with pytest.raises(PieceError, match="past the file"):
        checked_piece(piece, name="f", offset=0, size=None)


@pytest.mark.parametrize(
    "piece",
    [
        _piece(offset=False),  # equal to 0, and not an offset
        _piece(offset=0.0),
        _piece(complete=None),  # only false means unfinished
        _piece(complete="false"),
        _piece(data="é"),  # non-ASCII: base64 raises ValueError, not binascii.Error
    ],
)
def test_a_piece_field_of_the_wrong_type_is_refused(piece):
    with pytest.raises(PieceError) as raised:
        checked_piece(piece, name="f", offset=0, size=None)
    assert type(raised.value) is PieceError


def test_a_later_piece_at_offset_true_is_refused():
    """Four bytes from byte 1 end a file of 5, so only the type of the offset is wrong."""
    assert checked_piece(_piece(offset=1, size=5), name="f", offset=1, size=5) == (b"abcd", 5, True)
    with pytest.raises(PieceError, match="another offset"):
        checked_piece(_piece(offset=True, size=5), name="f", offset=1, size=5)


@pytest.mark.asyncio
async def test_a_first_piece_of_non_ascii_data_is_a_json_error(daemon, config):
    daemon.files = {"f.bin": (b"abcd", True)}
    daemon.tamper = lambda offset, piece: {**piece, "data": "é"}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url("f.bin"), headers=AUTH)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\0b", 7, "a" * 1025])
async def test_a_file_list_with_an_impossible_name_is_refused(daemon, config, name):
    daemon.listing = [{"name": name, "size": 1, "complete": True}]
    async with _client(config) as client:
        opened = await client.post(
            "/v1/browser/sessions", json={"allow_downloads": True}, headers=AUTH
        )
        daemon.listing = None
        await _open(client, allow_downloads=True)
        daemon.listing = [{"name": name, "size": 1, "complete": True}]
        listed = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)

    assert opened.status_code == 502
    assert opened.json()["detail"]["code"] == "browser_session_create_failed"
    assert listed.status_code == 502
    assert listed.json()["detail"]["code"] == "invalid_daemon_response"


@pytest.mark.asyncio
async def test_a_refused_download_named_like_an_error_keeps_the_session(daemon, config):
    async with _client(config) as client:
        await _open(client)
        refused = await client.post(
            f"/v1/browser/sessions/{SID}/commands",
            json={"command": "navigate", "url": "https://example.com/SessionNotFound.zip"},
            headers=AUTH,
        )
        after = await client.post(
            f"/v1/browser/sessions/{SID}/commands",
            json={"command": "navigate", "url": "https://example.com/"},
            headers=AUTH,
        )

    assert refused.status_code == 403
    assert after.status_code == 200
    assert SID in get_state().browser_sessions


@pytest.mark.asyncio
async def test_a_file_name_that_reads_like_a_category_does_not_choose_the_error(daemon, config):
    daemon.errors["get_download"] = ("DownloadReadFailed", "CapabilityDenied.txt: I/O error")
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        response = await client.get(_file_url("CapabilityDenied.txt"), headers=AUTH)

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "browser_download_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["list_downloads", "get_download"])
async def test_a_session_the_daemon_lost_is_forgotten(daemon, config, command):
    daemon.files = {"f.bin": (b"abcd", True)}
    async with _client(config) as client:
        await _open(client, allow_downloads=True)
        daemon.errors[command] = ("SessionNotFound", None)
        if command == "list_downloads":
            response = await client.get(f"/v1/browser/sessions/{SID}/downloads", headers=AUTH)
        else:
            response = await client.get(_file_url("f.bin"), headers=AUTH)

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
    """Fetch f.bin through the ASGI app."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/v1/browser/sessions/{SID}/downloads/file",
        "raw_path": f"/v1/browser/sessions/{SID}/downloads/file".encode(),
        "query_string": b"name=f.bin",
        "headers": [(b"authorization", f"Bearer {KEY}".encode()), (b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }

    async def receive():
        await asyncio.sleep(3600)

    await create_app(config)(scope, receive, send)


async def _stream_and_meddle(config: HuginnConfig, meddle) -> list[bytes]:
    """Fetch f.bin, calling `meddle()` after the first piece is sent."""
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
    daemon.files = {"f.bin": (b"0123456789", True)}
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
    daemon.files = {"f.bin": (b"0123456789", True)}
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
    daemon.files = {"f.bin": (b"0123456789", True)}
    daemon.piece_bytes = 4
    async with _client(config) as client:
        await _open(client, allow_downloads=True)

        async def reopen_with_other_bytes():
            # The fake daemon gives every session the same id.
            await client.delete(f"/v1/browser/sessions/{SID}", headers=AUTH)
            await _open(client, allow_downloads=True)
            daemon.files = {"f.bin": (b"abcdefghij", True)}

        bodies = await _stream_and_meddle(config, reopen_with_other_bytes)

    assert bodies == [b"0123"]
    offsets = [call["offset"] for call in daemon.calls if call["cmd"] == "get_download"]
    assert offsets == [0]


@pytest.mark.asyncio
async def test_the_first_piece_is_let_go_after_it_is_sent(daemon, config, monkeypatch):
    daemon.files = {"f.bin": (b"0123456789", True)}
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
