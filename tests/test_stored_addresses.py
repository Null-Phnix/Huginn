"""An address with a secret in it is stored whole only as long as a job still needs it."""

import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from huginn.config import HuginnConfig
from huginn.job_store import JobStore
from huginn.scheduler import _HANDLERS
from tests.test_jobs import running, site  # noqa: F401 - site is a fixture

HOOK = "https://hooks.example/services/T000/B000/HOOK-KEY?sig=HOOK-SIG"
REQUEST = {
    "url": "https://user:PASSWORD@shop.example/list?token=URL-TOKEN&page=2",
    "urls": ["https://shop.example/a?api_key=URL-KEY"],
    "webhook_url": HOOK,
}
SECRETS = ("PASSWORD", "URL-TOKEN", "URL-KEY", "HOOK-KEY", "HOOK-SIG")


def stored(path, job_id):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT request_json FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]


@pytest.fixture
async def store(tmp_path):
    store = JobStore(str(tmp_path / "huginn.db"))
    await store.init()
    yield store
    await store.close()


async def test_a_job_keeps_only_its_webhook_whole_and_only_until_it_is_over(store):
    job_id = await store.create_job("sweep", REQUEST)
    waiting = stored(store.db_path, job_id)
    assert HOOK in waiting and not any(secret in waiting for secret in SECRETS[:3])
    assert json.loads(waiting)["url"] == "https://shop.example/list?token=***&page=***"

    await store.update_job(job_id, status="completed")
    told = stored(store.db_path, job_id)
    assert not any(secret in told for secret in SECRETS)
    assert json.loads(told)["webhook_url"] == "https://hooks.example/***"


async def test_a_caller_never_reads_the_key_of_a_webhook(store):
    job_id = await store.create_job("sweep", REQUEST)
    shown = [(await store.get_job(job_id))["request_json"], (await store.list_jobs())[0]["request_json"]]
    for text in shown:
        assert not any(secret in text for secret in SECRETS)
        assert json.loads(text)["webhook_url"] == "https://hooks.example/***"


async def test_jobs_of_an_older_version_are_masked_at_the_start(tmp_path):
    path = str(tmp_path / "huginn.db")
    first = JobStore(path)
    await first.init()
    await first.close()
    old = json.dumps(REQUEST)
    with sqlite3.connect(path) as db:
        for job_id, status in (("over", "completed"), ("runs", "running")):
            db.execute(
                "INSERT INTO jobs (id, type, status, request_json, result_json, error, created_at, updated_at) "
                "VALUES (?, 'sweep', ?, ?, 'PASSWORD', 'PASSWORD', '2026-12-01', '2026-12-01')", (job_id, status, old),
            )
        db.execute(
            "INSERT INTO jobs (id, type, status, request_json, created_at, updated_at) "
            "VALUES ('broken', 'sweep', 'completed', 'no json', '2026-12-01', '2026-12-01')"
        )

    store = JobStore(path)
    await store.init()
    await store.convert_old_jobs()
    shown = {job["id"]: job for job in await store.list_jobs()}  # As the command line shows it when the start ends here.
    await store.close()

    assert (shown["runs"]["status"], shown["runs"]["result_json"], shown["runs"]["error"]) == ("running", None, None)
    assert "PASSWORD" not in str(shown)
    assert not any(secret in stored(path, "over") for secret in SECRETS)
    assert json.loads(stored(path, "runs"))["webhook_url"] == HOOK
    assert not any(secret in stored(path, "runs") for secret in SECRETS[:3])
    assert "could not be read" in json.loads(stored(path, "broken"))["unreadable"]


@pytest.mark.parametrize("odd", [
    {"actions": [1]}, {"actions": 1}, {"scrape_options": "x"}, {"headers": 5}, {"urls": 5}, {"url": 5}, {"webhook_url": 7},
], ids=str)
async def test_stored_request_of_any_shape_does_not_stop_the_start(tmp_path, odd):
    path = str(tmp_path / "huginn.db")
    jobs = {}
    for request in ({}, odd):
        store = JobStore(path)
        await store.init()
        job_id = await store.create_job("sweep", REQUEST)
        await store.close()
        jobs[job_id] = request
        with sqlite3.connect(path) as db:
            db.execute("UPDATE jobs SET request_json = ?, status = 'completed', masked = 0 WHERE id = ?", (json.dumps(request), job_id))
    store = JobStore(path)
    await store.init()
    await store.convert_old_jobs()
    shown = {job["id"]: json.loads(job["request_json"]) for job in await store.list_jobs()}
    await store.close()
    assert {job_id: list(request) for job_id, request in shown.items()} == {job_id: list(request) for job_id, request in jobs.items()}


async def test_the_jobs_route_gives_no_secret_of_an_address(tmp_path, monkeypatch, site):  # noqa: F811
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    config = HuginnConfig(data_dir=str(tmp_path / "data"))
    config.browser.backend = "starsearch"
    async with running(config) as client:
        from huginn.state import get_state

        await get_state().job_store.create_job("sweep", REQUEST)
        answer = (await client.get("/v1/jobs")).text
    assert "hooks.example" in answer and not any(secret in answer for secret in SECRETS)


@pytest.mark.parametrize("names", [("webhook_url", "scrape_options"), ("webhookUrl", "scrapeOptions")])
async def test_a_schedule_shows_no_secret_and_starts_its_job_with_all_of_them(tmp_path, monkeypatch, site, names):  # noqa: F811
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    config = HuginnConfig(data_dir=str(tmp_path / "data"))
    config.browser.backend = "starsearch"
    request = {"url": REQUEST["url"], names[0]: HOOK, names[1]: {"headers": {"X-Key": "HEADER-KEY"}}}
    body = {"name": "daily", "job_type": "crawl", "interval_seconds": 86400, "webhook_url": HOOK, "request": request}
    started = AsyncMock(return_value="job")
    async with running(config) as client:
        from huginn.state import get_state

        made = await client.post("/v1/schedule", json=body)
        answers = [made, await client.get("/v1/schedule"), await client.get(f"/v1/schedule/{made.json()['id']}")]
        schedules = get_state().scheduler
        await schedules.stop()  # Or its own first tick can take the turn.
        monkeypatch.setitem(_HANDLERS, "crawl", started)
        monkeypatch.setattr("huginn.webhook.send_webhook", AsyncMock(return_value=True))
        await get_state().job_store.update_schedule(made.json()["id"], next_run=datetime(2020, 1, 1, tzinfo=timezone.utc))
        assert await schedules.tick() == [made.json()["id"]]
        stored = await get_state().job_store.get_schedule(made.json()["id"])
    started.assert_awaited_once_with("crawl", request)
    assert stored["webhook_url"] == HOOK
    for answer in answers:
        assert answer.status_code == 200 and "shop.example/list?token=***" in answer.text
        assert "https://hooks.example/***" in answer.text
        assert not any(secret in answer.text for secret in (*SECRETS, "HEADER-KEY"))
