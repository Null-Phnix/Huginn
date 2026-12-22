"""Contract tests for the MCP-to-REST adapter."""

import functools
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from huginn.api import create_app
from huginn.job_store import JobStore
from huginn.state import get_state, reset_state
from mcp_server import blackreach_http_server as retired_http
from mcp_server import server


def test_copied_blackreach_gateway_is_quarantined():
    with pytest.raises(SystemExit, match="copied Blackreach HTTP gateway is retired"):
        retired_http.main()


def test_headers_read_api_key_file(monkeypatch, tmp_path):
    key_file = tmp_path / "api-key"
    key_file.write_text("mcp-local-key")
    monkeypatch.delenv("HUGINN_API_KEY", raising=False)
    monkeypatch.setenv("HUGINN_API_KEY_FILE", str(key_file))

    assert server._headers()["Authorization"] == "Bearer mcp-local-key"


@pytest.mark.asyncio
async def test_sweep_accepts_canonical_id(monkeypatch):
    calls = []

    async def fake_post(path, payload):
        calls.append((path, payload))
        return {"success": True, "id": "crawl-123"}

    async def fake_poll(path, ctx=None):
        calls.append((path, None))
        return {"success": True, "status": "completed"}

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "_poll_job", fake_poll)

    result = await server.sweep("https://example.com")

    assert result["status"] == "completed"
    assert calls[1][0] == "/v1/sweep/crawl-123"


@pytest.mark.asyncio
async def test_distill_accepts_canonical_id(monkeypatch):
    async def fake_post(path, payload):
        return {"success": True, "id": "extract-123"}

    async def fake_poll(path, ctx=None):
        assert path == "/v1/distill/extract-123"
        return {"success": True, "status": "completed"}

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "_poll_job", fake_poll)
    result = await server.distill(["https://example.com"], "Extract title")
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_seek_always_sends_requested_limit(monkeypatch):
    seen = {}

    async def fake_post(path, payload):
        seen.update(payload)
        return {"success": True, "data": []}

    monkeypatch.setattr(server, "_post_json", fake_post)
    await server.seek("browser automation", limit=10)
    assert seen["search_options"] == {"limit": 10}


@pytest.mark.asyncio
async def test_flock_returns_synchronous_response_without_polling(monkeypatch):
    async def fake_post(path, payload):
        assert path == "/v1/flock"
        return {"success": True, "data": [{"url": payload["urls"][0]}]}

    async def should_not_poll(*args, **kwargs):
        raise AssertionError("synchronous /v1/flock must not be polled")

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "_poll_job", should_not_poll)
    result = await server.flock(["https://example.com"])
    assert result["success"] is True


@pytest.fixture
async def finished_jobs(monkeypatch, tmp_path):
    """The real API, with one finished job of each type in its store. Gives their ids by type."""
    monkeypatch.delenv("HUGINN_API_KEY", raising=False)
    monkeypatch.delenv("HUGINN_API_KEY_FILE", raising=False)
    app = create_app()
    monkeypatch.setenv("HUGINN_API_KEY_FILE", str(tmp_path / "no-key"))
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app))
    )
    store = get_state().job_store = JobStore(str(tmp_path / "jobs.db"))
    await store.init()
    results = {
        "sweep": {"pages": [{"markdown": "a page"}]},
        "extract": {"data": {"title": "Widget"}},
        "flock": {"results": [{"url": "https://example.com", "success": True}]},
    }
    ids = {}
    for job_type, result in results.items():
        ids[job_type] = await store.create_job(job_type, {"url": "https://example.com"})
        await store.update_job(ids[job_type], status="completed", job_result=result)
    yield ids
    await store.close()
    reset_state()


async def test_jobs_reads_each_job_of_its_own_list(finished_jobs):
    listed = (await server.list_jobs())["jobs"]
    read = {job["type"]: await server.list_jobs(job["id"], job["type"]) for job in listed}

    assert {job["type"]: job["id"] for job in listed} == finished_jobs
    # Other clients find their own job in the list by its request.
    assert all(job["request_json"] == '{"url": "https://example.com"}' for job in listed)
    assert read["sweep"]["data"][0]["markdown"] == "a page"
    assert read["extract"]["data"] == {"data": {"title": "Widget"}}
    assert read["flock"]["data"][0]["url"] == "https://example.com"


async def test_jobs_asks_for_the_type_of_a_job(finished_jobs):
    with pytest.raises(ValueError, match="job_type"):
        await server.list_jobs(finished_jobs["flock"])


LOAD_COMMAND = """
import sys
from importlib.metadata import distribution
sys.path.insert(0, sys.argv[1])
[command] = distribution("huginn-mcp-server").entry_points
print(command.name, command.load().__code__.co_filename)
"""


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv builds the wheel")
def test_the_wheel_holds_what_the_huginn_mcp_command_starts(tmp_path):
    source = Path(server.__file__).parent
    built = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path), str(source)], capture_output=True, text=True
    )
    assert built.returncode == 0, built.stderr
    [wheel] = tmp_path.glob("*.whl")
    installed = tmp_path / "installed"
    shutil.unpack_archive(wheel, installed, "zip")

    # The repository must not lend the module: isolated mode leaves the current folder and PYTHONPATH out.
    loaded = subprocess.run(
        [sys.executable, "-I", "-c", LOAD_COMMAND, str(installed)], capture_output=True, text=True
    )

    assert loaded.stdout.split() == ["huginn-mcp", str(installed / "mcp_server" / "server.py")], loaded.stderr
