"""Commands of a browser session, from the route to a stand-in daemon on a real socket and back."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.state import reset_state
from tests.test_starsearch_scrape import egress

NEW, OLD = ["document_id", "press_key", "dialogs"], ["document_id"]


@pytest.fixture
async def daemon(monkeypatch):
    """Answers every command with success, except the one in *refuses*: its name, the error and the detail."""
    fake = SimpleNamespace(features=NEW, refuses=None, asked=[])

    def answer(asked):
        name = asked.get("cmd")
        if name is None:
            return {"starsearch": "1.0", "compatible": True}
        fake.asked.append(asked)
        if fake.refuses and name == fake.refuses[0]:
            return {"ok": False, "sid": "s", "error": fake.refuses[1], "detail": fake.refuses[2]}
        if name == "press_key" and "press_key" not in fake.features:
            return {"ok": False, "sid": None, "error": "ParseError: unknown variant `press_key`, expected one of `status`"}
        result = {"status": {"features": fake.features}, "new_session": {"daemon_instance_id": "a" * 32, "egress": egress()}}
        return {"ok": True, "sid": "s", "result": result.get(name, {})}

    async def serve(reader, writer):
        while line := await reader.readline():
            writer.write(json.dumps(answer(json.loads(line))).encode() + b"\n")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", f"127.0.0.1:{server.sockets[0].getsockname()[1]}")
    reset_state()
    yield fake
    server.close()
    reset_state()


@pytest.fixture
async def command(daemon):
    async with AsyncClient(transport=ASGITransport(app=create_app(HuginnConfig())), base_url="http://127.0.0.1") as client:
        opened = await client.post("/v1/browser/sessions", json={})
        assert opened.status_code == 200, opened.text

        async def run(**body):
            return await client.post(f"/v1/browser/sessions/{opened.json()['id']}/commands", json=body)

        yield run


@pytest.mark.parametrize("selector", [None, "#q"])
async def test_press_sends_a_real_key(command, daemon, selector):
    place = {"selector": selector} if selector else {}

    answer = await command(command="press", key="Enter", **place)

    assert answer.status_code == 200, answer.text
    assert answer.json() == {"success": True, "id": "s", "command": "press", "result": {}, "security": {}}
    assert daemon.asked[-1] == {"v": 1, "cmd": "press_key", "sid": "s", "key": "Enter", **place}


async def test_press_with_an_older_daemon_is_an_error_that_says_so(command, daemon):
    daemon.features = OLD

    answer = await command(command="press", key="Enter")

    detail = answer.json()["detail"]
    assert (answer.status_code, detail["code"], detail["retryable"]) == (502, "starsearch_press_unsupported", False)
    assert "Nothing was pressed. Update StarSearch" in detail["message"]


@pytest.mark.parametrize(("body", "status"), [({}, 400), ({"key": "a"}, 422), ({"key": "Enter", "selector": ""}, 400)])
async def test_press_without_a_key_it_knows_is_refused_here(command, daemon, body, status):
    assert (await command(command="press", **body)).status_code == status
    assert "press_key" not in [asked["cmd"] for asked in daemon.asked]


INCOMPLETE = "at most 6 of 10 characters were typed: the field lost the focus. Read or clear the field before typing again"
CERTIFICATE = "the site's certificate is not valid: net::ERR_CERT_DATE_INVALID"


@pytest.mark.parametrize(("body", "features", "refusal", "code", "retryable", "says"), [
    ({"command": "type"}, NEW, ("type", "TypeIncomplete", INCOMPLETE), "type_incomplete", False, "at most 6 of 10 characters"),
    # Nothing was typed. An older daemon says the same when a part was.
    ({"command": "type"}, NEW, ("type", "TypeFailed: no focus", None), "browser_command_failed", True, "TypeFailed"),
    ({"command": "type"}, OLD, ("type", "TypeFailed: no focus", None), "browser_command_failed", False, "Look at the page"),
    ({"command": "navigate"}, NEW, ("navigate", "CertificateInvalid", CERTIFICATE), "ssl_error", False, "ERR_CERT_DATE_INVALID"),
    # The key may have arrived.
    ({"command": "press"}, NEW, ("press_key", "PressKeyFailed: gone", None), "browser_command_failed", False, "PressKeyFailed. It may"),
    ({"command": "press"}, NEW, ("press_key", "ElementNotFound", None), "browser_command_failed", True, "ElementNotFound"),
])
async def test_an_error_keeps_its_name_and_says_whether_to_try_again(command, daemon, body, features, refusal, code, retryable, says):
    daemon.features, daemon.refuses = features, refusal

    answer = await command(**body, selector="#q", text="0123456789", key="Enter", url="https://example.com/")

    detail = answer.json()["detail"]
    assert (answer.status_code, detail["code"], detail["retryable"]) == (502, code, retryable)
    assert says in detail["message"]
