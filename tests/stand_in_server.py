"""The real app on a real port, for commands and clients that talk to a server.

Its web and its model are stand-ins. Every request model refuses a field that
it does not know, so a command that sends one fails here.
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest
import uvicorn
from pydantic import BaseModel

from huginn import models, watcher
from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.job_store import JobStore
from huginn.scheduler import Scheduler
from huginn.state import get_state, reset_state
from tests.stand_in_model import model  # noqa: F401 - a fixture
from tests.stand_in_site import browser, site  # noqa: F401 - site is a fixture


@pytest.fixture
def strict_requests():
    takes = [
        kind for name, kind in vars(models).items()
        if isinstance(kind, type) and issubclass(kind, BaseModel) and name.endswith(("Options", "Request"))
    ]
    before = [dict(kind.model_config) for kind in takes]
    for kind in takes:
        kind.model_config["extra"] = "forbid"
    for kind in takes:
        kind.model_rebuild(force=True)
    yield
    for kind, config in zip(takes, before):
        kind.model_config.clear()
        kind.model_config.update(config)
    for kind in takes:
        kind.model_rebuild(force=True)


@pytest.fixture
def server(strict_requests, site, model, tmp_path, monkeypatch):  # noqa: F811
    """Its address, the state behind it, and the site and model it sees."""
    config = HuginnConfig(data_dir=str(tmp_path))
    reset_state()
    state = get_state()
    state.config, state.browser = config, browser()
    state.job_store = JobStore(str(tmp_path / "jobs.db"))
    state.scheduler = Scheduler(state.job_store)
    monkeypatch.setattr(watcher, "_watch_store", watcher.WatchStore())
    state.watcher = watcher.PageWatcher(state.browser)
    running = uvicorn.Server(uvicorn.Config(create_app(config), port=0, lifespan="off", log_level="error"))
    ready = threading.Event()

    async def serve():
        await state.job_store.init()
        serving = asyncio.create_task(running.serve())
        while not running.started:
            await asyncio.sleep(0.01)
        ready.set()
        await serving
        await state.job_store.close()

    thread = threading.Thread(target=lambda: asyncio.run(serve()))
    thread.start()
    assert ready.wait(20)
    port = running.servers[0].sockets[0].getsockname()[1]
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", port=port, state=state, site=site, model=model)
    running.should_exit = True
    thread.join(20)
    reset_state()
