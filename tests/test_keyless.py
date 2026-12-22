"""Who may use a server that has no key, and what changes once it has one."""

import httpx
import pytest
import uvicorn
from click.testing import CliRunner

from huginn import cli as commands
from huginn.api import create_app
from huginn.config import HuginnConfig, ServerConfig
from huginn.state import reset_state

KEY = "a-key-for-tests"


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    for name in ("API_KEY", "API_KEY_FILE", "HOST", "CORS_ORIGINS"):
        monkeypatch.delenv(f"HUGINN_{name}", raising=False)
    yield
    reset_state()


async def _ask(server: ServerConfig, headers: dict, path="/v1/templates") -> httpx.Response:
    transport = httpx.ASGITransport(app=create_app(HuginnConfig(server=server)))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7432") as client:
        return await client.get(path, headers=headers)


@pytest.mark.parametrize("host", ["127.0.0.1:7432", "localhost:7432", "[::1]:7432"])
async def test_without_a_key_this_machine_is_let_in(host):
    assert (await _ask(ServerConfig(), {"Host": host})).status_code == 200


@pytest.mark.parametrize("host", ["evil.example:7432", "192.168.1.5:7432", "0.0.0.0:7432", "127.0.0.1.evil.example", "[", ""])
async def test_without_a_key_a_name_that_points_here_is_refused(host):
    answer = await _ask(ServerConfig(), {"Host": host})

    assert answer.status_code == 421
    assert "HUGINN_API_KEY" in answer.json()["detail"]


@pytest.mark.parametrize(
    "headers",
    [{"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}],
)
async def test_without_a_key_a_page_of_another_site_is_refused(headers):
    answer = await _ask(ServerConfig(), headers)

    assert answer.status_code == 403
    assert "HUGINN_CORS_ORIGINS" in answer.json()["detail"]


@pytest.mark.parametrize("origin", ["http://localhost:3000", "https://ui.example"])
async def test_without_a_key_a_local_page_and_a_trusted_origin_are_let_in(origin):
    server = ServerConfig(cors_origins="https://ui.example")

    assert (await _ask(server, {"Origin": origin, "Sec-Fetch-Site": "cross-site"})).status_code == 200


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
@pytest.mark.parametrize(("headers", "status"), [({"Host": "evil.example"}, 421), ({"Origin": "https://evil.example"}, 403)])
async def test_without_a_key_health_tells_other_sites_nothing(path, headers, status):
    assert (await _ask(ServerConfig(), headers, path)).status_code == status


async def test_a_probe_may_use_another_name():
    probe = {"Host": "huginn.internal"}
    assert (await _ask(ServerConfig(), probe, "/health/live")).status_code == 200
    assert (await _ask(ServerConfig(api_key=KEY), probe, "/health")).status_code == 200  # And needs no key.


@pytest.mark.parametrize(("key", "status"), [(KEY, 200), ("wrong", 401)])
async def test_behind_a_reverse_proxy_only_the_key_counts(key, status):
    """A proxy passes on the public name, and a browser app on it sends its own origin."""
    headers = {
        "Host": "scrape.example",
        "Origin": "https://app.example",
        "Sec-Fetch-Site": "cross-site",
        "X-Forwarded-For": "203.0.113.7",
        "Authorization": f"Bearer {key}",
    }

    assert (await _ask(ServerConfig(api_key=KEY), headers)).status_code == status


@pytest.fixture
def started(monkeypatch):
    """The addresses that uvicorn was told to listen on."""
    hosts = []
    monkeypatch.setattr(uvicorn, "run", lambda app, host, **options: hosts.append(host))
    return hosts


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "server.example"])
def test_serve_without_a_key_does_not_listen_for_other_machines(started, host):
    result = CliRunner().invoke(commands.cli, ["serve", "--host", host])

    assert result.exit_code == 1
    assert "HUGINN_API_KEY" in result.output and "127.0.0.1" in result.output
    assert started == []


@pytest.mark.parametrize("arguments", [["--host", "0.0.0.0", "--api-key", KEY], ["--host", "::1"], []])
def test_serve_listens_with_a_key_or_on_this_machine_only(started, arguments):
    assert CliRunner().invoke(commands.cli, ["serve", *arguments]).exit_code == 0
    assert len(started) == 1


def test_the_menu_does_not_get_around_it(started, monkeypatch):
    answers = iter(["v", "7432", "0.0.0.0"])
    monkeypatch.setattr(commands.console, "input", lambda *question, **options: next(answers))

    with pytest.raises(SystemExit) as end:
        commands._interactive_mode()

    assert end.value.code == 1
    assert started == []
