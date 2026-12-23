"""The secret in an address that a caller sends comes back from no route, and stays in no table that does not need it.

All stores are filled once, and then every GET route and every table is looked through. A new route or table fails here
until somebody says how to read it.
"""

import asyncio
import html
import json
import sqlite3
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import aiosqlite
import pytest

from huginn import job_store, memory, tasks, watcher
from huginn.errors import HuginnRuntimeError, HuginnValueError
from huginn.job_store import JobStore
from huginn.masking import GivenAddresses, _secrets_of, without_values
from huginn.researcher import Citation, ResearchReport
from huginn.scheduler import _HANDLERS
from huginn.state import get_state
from huginn.web_address import without_credentials
from tests.test_jobs import (  # noqa: F401 - three are fixtures
    HOME,
    client,
    config,
    ended,
    running,
    site,
    start,
)
from tests.test_research import WordsAsMeaning
from tests.waiting import happens, soon

PAGE = f"{HOME}list?access_token=PAGE-TOKEN&sig=PAGE%2BSIG%3D1&page=2"
GONE = f"{HOME}gone?access_token=GONE-TOKEN"
SHOWN = f"{HOME}list?access_token=***&sig=***&page=***"
HOOK = "https://hooks.example/services/HOOK-PATH?key=HOOK-VALUE"
SECRETS = ("PAGE-TOKEN", "PAGE%2BSIG", "PAGE+SIG", "GONE-TOKEN", "HOOK-PATH", "HOOK-VALUE", "HEADER-VALUE")
# What a run needs again, and so the only places that keep a secret.
NEEDED = {("schedules", "request_json"), ("schedules", "webhook_url")}
# These tell of the service, the sites or a browser session, and of no address that a caller sent.
OF_NO_ADDRESS = {
    "/health", "/health/detailed", "/health/ready", "/health/live", "/v1/circuit-breakers", "/v1/metrics", "/v1/search/engines",
    "/v1/templates", "/v1/templates/{template_name}", "/v1/browser/sessions", "/v1/browser/sessions/{session_id}",
    "/v1/browser/sessions/{session_id}/downloads", "/v1/browser/sessions/{session_id}/downloads/file", "/v1/browser/contexts",
}


def secrets_in(text):
    return [secret for secret in SECRETS if secret in text]


@pytest.fixture
async def filled(client, config, site, monkeypatch):  # noqa: F811
    """The path of each GET route that tells of something stored, after something was stored in every place."""
    monkeypatch.setattr(memory, "_embedding_function", WordsAsMeaning)
    monkeypatch.setattr(watcher, "_watch_store", watcher.WatchStore())
    get_state().watcher.store = watcher.get_watch_store()
    monkeypatch.setattr("huginn.webhook._deliver_webhook", _allowed)
    site.texts[PAGE] = f"[Next]({HOME}list?page=3&access_token=PAGE-TOKEN) and {PAGE}"
    site.links[PAGE] = [PAGE, f"{HOME}list?page=3&amp;access_token=PAGE-TOKEN", f"{HOME}list?page=4"]
    site.answers = {PAGE: {"source_url": PAGE}, GONE: {"status_code": 404, "source_url": GONE}}

    options = {"scrape_options": {"headers": {"X-Key": "HEADER-VALUE"}}, "limit": 3}
    crawl = await start(client, "/v1/crawl", url=PAGE, webhook_url=HOOK, **options)
    batch = await start(client, "/v1/batch/scrape", urls=[PAGE, GONE], webhook_url=HOOK)
    extraction = await start(client, "/v1/extract", urls=[GONE], prompt="The name", webhook_url=HOOK)
    for job in (crawl, batch, extraction):
        await ended(client, job)
    schedule = (await client.post("/v1/schedule", json={
        "name": "daily", "job_type": "crawl", "cron": "0 6 * * *", "webhook_url": HOOK,
        "request": {"url": PAGE, "webhookUrl": HOOK, "scrapeOptions": options["scrape_options"]},
    })).json()["id"]
    await client.post("/v1/scrape", json={"url": PAGE, "headers": {"X-Key": "HEADER-VALUE"}})
    await client.post("/v1/watch", json={"url": PAGE, "webhook_url": HOOK})
    site.texts[PAGE] += f". New: {HOME}new?access_token=PAGE-TOKEN"
    await client.post(f"/v1/watch/{quote(PAGE, safe='')}/check")
    quotes = [Citation(PAGE, "List", "site.example", f"Bread at {PAGE}", 1.0, "")]
    report = ResearchReport("Bread", "", "", [], quotes, 0.0, 1, 0.0, 1, [])
    await memory.ResearchMemory(config.data_dir).store_research(report, given=[PAGE])
    await soon(get_state().background.end())  # The webhooks are told, so nobody needs their addresses.

    [entry] = (await client.get("/v1/replay")).json()["entries"]
    crawl_id, extraction_id = crawl.rsplit("/", 1)[-1], extraction.rsplit("/", 1)[-1]
    return {
        "/v1/crawl/{job_id}": crawl, "/v1/sweep/{job_id}": f"/v1/sweep/{crawl_id}",
        "/v1/batch/scrape/{job_id}": batch,
        "/v1/extract/{job_id}": extraction, "/v1/distill/{job_id}": f"/v1/distill/{extraction_id}",
        "/v1/jobs": "/v1/jobs",
        "/v1/schedule": "/v1/schedule", "/v1/schedule/{schedule_id}": f"/v1/schedule/{schedule}",
        "/v1/watches": "/v1/watches", "/v1/watch/{url}": f"/v1/watch/{quote(SHOWN, safe='')}",
        "/v1/replay": "/v1/replay", "/v1/replay/{log_id}": f"/v1/replay/{entry['id']}", "/v1/replay/stats": "/v1/replay/stats",
        "/v1/memory/query": "/v1/memory/query?q=bread&n=50", "/v1/memory/reports": "/v1/memory/reports",
        "/v1/memory/related": "/v1/memory/related?topic=bread",
    }


async def _allowed(*_, **__):
    """In place of what would look a host up, or send to it."""


async def test_no_route_gives_a_secret_back(client, filled):  # noqa: F811
    routes = {path for path, methods in client._transport.app.openapi()["paths"].items() if "get" in methods}
    assert routes == OF_NO_ADDRESS | set(filled), "Say here how to read a new route, or that it tells of no address"
    for route, path in filled.items():
        answer = await client.get(path)
        assert answer.status_code == 200, (route, answer.text)
        assert not secrets_in(answer.text), route

    first = (await client.get(filled["/v1/batch/scrape/{job_id}"])).json()["data"][0]
    assert (first["url"], first["data"]["metadata"]["source_url"]) == (SHOWN, SHOWN)
    # What the site says of its own pages stays, or a caller could not tell them apart.
    assert first["data"]["links"] == [SHOWN, f"{HOME}list?page=3&amp;access_token=***", f"{HOME}list?page=4"]


async def test_no_database_keeps_a_secret_that_nobody_needs(client, config, filled):  # noqa: F811
    with sqlite3.connect(config.db_path) as db:
        db.row_factory = sqlite3.Row
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in tables:
            rows = [dict(row) for row in db.execute(f"SELECT * FROM {table}")]
            assert rows, f"Nothing was stored in {table}, so this test does not see what it keeps"
            found = {(table, column) for row in rows for column, value in row.items() if secrets_in(str(value))}
            assert found <= NEEDED
    schedule = await get_state().scheduler.get_schedule(filled["/v1/schedule/{schedule_id}"].rsplit("/", 1)[-1])
    assert (schedule["request"]["url"], schedule["webhook_url"]) == (PAGE, HOOK)  # A run needs them whole.

    await client.delete(filled["/v1/schedule/{schedule_id}"])
    # The files beside Chroma's database hold only vectors, and whatever was in the memory that it did not clear.
    for name in ("huginn.db", "chroma.sqlite3"):
        [path] = Path(config.data_dir).rglob(name)
        assert not secrets_in(path.read_bytes().decode("latin-1")), name


async def test_watch_is_read_and_ended_by_the_address_that_the_list_shows(client, filled):  # noqa: F811
    [watch] = (await client.get("/v1/watches")).json()["watches"]
    assert (watch["url"], watch["webhook_url"], watch["change_count"]) == (SHOWN, "https://hooks.example/***", 1)
    other = PAGE.replace("PAGE-TOKEN", "ANOTHER-TOKEN")
    await client.post("/v1/watch", json={"url": other})
    at_both = f"/v1/watch/{quote(SHOWN, safe='')}"
    assert [(await client.request(method, at_both)).status_code for method in ("GET", "DELETE")] == [409, 409]

    assert (await client.delete(f"/v1/watch/{quote(other, safe='')}")).json() == {"success": True, "url": SHOWN}
    assert (await client.delete(at_both)).json()["success"]
    assert (await client.get("/v1/watches")).json()["count"] == 0
    assert (await client.delete(at_both)).json()["success"] is False


SECRET = "Ab_c+d/e&f'g=7"
WRITINGS = {
    "bare": f"Your token is {SECRET}.",
    "form": f'<input name="token" value="{html.escape(SECRET)}">',
    "html-of-a-template": f"<b>{SECRET.replace('&', '&amp;').replace(chr(39), '&#39;')}</b>",
    "script": json.dumps({"token": SECRET}).replace("/", "\\/"),
    "address": f"{HOME}n?page=3&token={quote(SECRET, safe='')}",
    "address-in-an-address": f"{HOME}login?next={quote(f'/n?token={quote(SECRET, safe=str())}', safe='')}",
    "small-letters": quote(SECRET, safe="").lower().replace("ab_c", "Ab_c"),
    "markdown": f"Your token is {SECRET.replace('_', chr(92) + '_')}",
}


@pytest.mark.parametrize("name", ["token", "authorization", "api_key", "apiKey", "X-Amz-Signature", "AWSAccessKeyId", "sig", "client_secret", "PHPSESSID", "code"])
async def test_value_of_a_secret_name_goes_wherever_the_page_has_it(client, site, name):  # noqa: F811
    url = f"{HOME}reset?{name}={quote(SECRET, safe='')}&lang=en"
    site.texts[url] = json.dumps(WRITINGS)
    site.more = {"html": "\n".join(WRITINGS.values())}
    job = await start(client, "/v1/batch/scrape", urls=[url])
    page = (await ended(client, job))["data"][0]
    assert page["url"] == f"{HOME}reset?{name}=***&lang=***"
    left = [*json.loads(page["data"]["markdown"]).values(), *page["data"]["html"].split("\n")]
    assert len(left) == 2 * len(WRITINGS) and all("***" in text for text in left), left


@pytest.mark.parametrize("name", ["q", "title", "keyword", "author", "design", "page"])
async def test_value_of_any_other_name_stays_in_the_page(client, site, name):  # noqa: F811
    url, text = f"{HOME}?{name}=elephants", f"All elephants, and more={HOME}?{name}=elephants&size=2 of elephants"
    site.texts[url], site.links[url] = text, [url]
    page = (await ended(client, await start(client, "/v1/crawl", url=url, limit=1)))["data"][0]
    assert page["markdown"] == text
    assert (page["metadata"]["url"], page["links"]) == (f"{HOME}?{name}=***", [f"{HOME}?{name}=***"])


async def test_user_name_and_password_go_too():
    given = GivenAddresses(["https://some-user:pass%40word1@site.example/"])
    assert given.hide("some-user has pass@word1 or pass%40word1 at https://some-user:pass%40word1@site.example/x") == (
        "*** has *** or *** at https://site.example/x"
    )


@pytest.mark.parametrize(("address", "shown"), [
    ("https://a.example/?SECRETTOKEN", "https://a.example/?***"),
    ("https://a.example/?SECRETTOKEN&page=2&flag#part", "https://a.example/?***&page=***&***#part"),
    ("https://a.example/x#access_token=abc", "https://a.example/x#access_token=***"),
    ("https://a.example/x#part", "https://a.example/x#part"),
])
async def test_value_without_a_name_is_masked_in_the_address(client, site, address, shown):  # noqa: F811
    site.links[address] = []
    site.answers[address] = {"status_code": 404}
    job = await start(client, "/v1/batch/scrape", urls=[address])
    assert (await ended(client, job))["data"][0]["url"] == shown


async def _old_job(config, url, status="completed", **request):  # noqa: F811
    """A job as version 1.4.0 left it: it took a login out of the request, and out of nothing else."""
    async with running(config):
        job_id = await get_state().job_store.create_job("flock", {})
    result = {"results": [{"url": url, "success": True, "data": {"markdown": f"Bread at {url}"}}]}
    with sqlite3.connect(config.db_path) as db:
        db.execute(
            "UPDATE jobs SET masked = 0, status = ?, request_json = ?, result_json = ?, error = ? WHERE id = ?",
            (status, json.dumps({"urls": [without_credentials(url)], **request}), json.dumps(result), f"No answer from {url}", job_id),
        )
    return job_id


async def test_old_job_keeps_its_request_and_loses_its_result_and_its_error(config, site):  # noqa: F811
    """The password stands nowhere in the request, so nobody can say that it is one."""
    async with running(config):
        new = await get_state().job_store.create_job("flock", {"urls": [HOME]})
        await get_state().job_store.update_job(new, status="completed", job_result={"results": []})
    address = f"{HOME[:8]}ann:longpassword@{HOME[8:]}list?token=long-secret"
    ends = {"completed": "failed", "failed": "failed", "cancelled": "cancelled"}
    jobs = {await _old_job(config, address, status): shown for status, shown in ends.items()}
    async with running(config) as client:  # noqa: F811
        rows = {row["id"]: row for row in [await get_state().job_store.get_job(job) for job in (new, *jobs)]}
        answers = [(await client.get(path)).text for path in ("/v1/jobs", *(f"/v1/batch/scrape/{job}" for job in jobs))]
    kept = rows.pop(new)
    assert (kept["status"], kept["error"], kept["result_json"]) == ("completed", None, '{"results": []}')
    assert {job: row["status"] for job, row in rows.items()} == jobs
    for row in rows.values():
        assert (row["type"], json.loads(row["request_json"])) == ("flock", {"urls": [f"{HOME}list?token=***"]})
        assert row["result_json"] is None and "An older version" in row["error"] and "Start the job again" in row["error"]
    everything = f"{answers}{Path(config.db_path).read_bytes().decode('latin-1')}"
    assert "longpassword" not in everything and "long-secret" not in everything


@pytest.mark.parametrize("status", ["pending", "running"])
async def test_unfinished_old_job_is_ended_and_its_webhook_told(config, site, monkeypatch, status):  # noqa: F811
    told = asyncio.Queue()

    async def webhook(address, *_, error, **__):
        told.put_nowait((address, error))

    monkeypatch.setattr(tasks, "fire_webhook_for_job", webhook)
    job_id = await _old_job(config, PAGE, status, webhook_url=HOOK)
    async with running(config):  # noqa: F811
        assert await soon(told.get()) == (HOOK, job_store.INTERRUPTED)
        job = await get_state().job_store.get_job(job_id)
    assert (job["status"], job["error"], job["result_json"]) == ("failed", job_store.INTERRUPTED, None)
    assert secrets_in(Path(config.db_path).read_bytes().decode("latin-1")) == []


@pytest.mark.parametrize("request_json", [
    "json_array(json_object('url', :url))", "'{\"url\": \"' || :url", "json_quote(:url)", "'no JSON, but ' || :url",
    "'{\"url\": \"' || replace(:url, '/', '\\u002f')", "'{\"url\": \"' || :url || '\", \"deep\": ' || replace(hex(zeroblob(50000)), '0', '[')",
    "X'FF'", "CAST(X'FF' AS TEXT)", "replace(hex(zeroblob(200000)), '0', 'a')",
], ids=["list", "cut", "text", "words", "escaped", "deep", "bytes", "no UTF-8", "one long word"])
async def test_request_that_cannot_be_read_is_not_kept(config, site, request_json):  # noqa: F811
    """The jobs beside it are converted, and before that nobody reads anything of one."""
    broken, whole = [await _old_job(config, PAGE) for _ in range(2)]
    with sqlite3.connect(config.db_path) as db:
        db.execute("UPDATE jobs SET masked = 0")
        db.execute(f"UPDATE jobs SET request_json = {request_json} WHERE id = :id", {"url": PAGE, "id": broken})
        db.execute("UPDATE jobs SET request_json = json_object('url', ?), error = ?, result_json = ? WHERE id = ?", (PAGE, PAGE, PAGE, whole))
    store = JobStore(config.db_path)
    await store.init()
    try:
        before = await store.list_jobs()
    finally:
        await store.close()
    async with running(config) as client:  # noqa: F811
        shown = {job["id"]: job["request_json"] for job in (await client.get("/v1/jobs")).json()["jobs"]}
    assert "could not be read" in shown[broken] and json.loads(shown[whole]) == {"url": SHOWN}
    assert secrets_in(f"{before}{shown}") == []
    assert secrets_in(Path(config.db_path).read_bytes().decode("latin-1")) == []


@pytest.mark.parametrize("column", ["result_json", "error"])
@pytest.mark.parametrize("value", ["X'FF'", "CAST(X'FF' AS TEXT)"])
async def test_text_of_an_older_version_that_is_none_does_not_stop_the_start(config, site, column, value):  # noqa: F811
    await _old_job(config, PAGE)
    with sqlite3.connect(config.db_path) as db:
        db.execute(f"UPDATE jobs SET {column} = {value}")
    async with running(config) as client:  # noqa: F811
        assert (await client.get("/v1/jobs")).status_code == 200


async def test_full_disk_changes_no_old_job(config, site, monkeypatch):  # noqa: F811
    """They are all as they were, or all converted."""
    for _ in range(3):
        await _old_job(config, PAGE)
    with sqlite3.connect(config.db_path) as db:
        db.execute("UPDATE jobs SET masked = 0, request_json = json_object('url', ?), result_json = ?", (PAGE, PAGE * 1000))

    def rows():
        with sqlite3.connect(config.db_path) as db:
            return db.execute("SELECT * FROM jobs ORDER BY rowid").fetchall()

    before, seen = rows(), []

    def full_at_the_second(*given):
        seen.append(given)
        if len(seen) == 2:
            raise OSError("No space left on device")
        return masked_request(*given)

    masked_request = job_store._masked_request
    with monkeypatch.context() as full:
        full.setattr(job_store, "_masked_request", full_at_the_second)
        with pytest.raises(HuginnRuntimeError, match="cannot be used"):
            async with running(config):  # noqa: F811
                pytest.fail("The server started")
    assert rows() == before
    async with running(config):  # noqa: F811
        assert secrets_in(str(rows())) == [] and len(rows()) == 3


def _left_behind(config):  # noqa: F811
    """What version 1.4.0 leaves in the free parts of the file when it deletes a job."""
    with sqlite3.connect(config.db_path) as db:
        db.execute("PRAGMA secure_delete = OFF")
        db.execute("CREATE TABLE more AS SELECT ? AS text", (f"{PAGE} " * 1000,))
        db.execute("DROP TABLE more")


def _in_the_file(config):  # noqa: F811
    return secrets_in(Path(config.db_path).read_bytes().decode("latin-1"))


@pytest.fixture
def written_anew(monkeypatch):
    """The statements that write the file anew. While `full` is set they find no room for that."""
    execute, seen = aiosqlite.Connection.execute, []

    async def look(self, sql, *given):
        if sql == "VACUUM":
            seen.append(sql)
            if look.full:
                raise sqlite3.OperationalError("database or disk is full")
        return await execute(self, sql, *given)

    look.full = False
    monkeypatch.setattr(aiosqlite.Connection, "execute", look)
    return look, seen


@pytest.mark.parametrize("old", [
    "UPDATE jobs SET masked = 0",
    "INSERT INTO scrape_replay_log (id, url, created_at) VALUES ('old', 'https://site.example/', '9999')",
], ids=["a job", "an entry of the replay log"])
async def test_file_is_written_anew_once_and_again_after_an_older_version(config, site, written_anew, old):  # noqa: F811
    _, seen = written_anew
    for times in (1, 2):
        await _old_job(config, PAGE)
        with sqlite3.connect(config.db_path) as db:
            db.execute("UPDATE jobs SET masked = 1, request_json = '{}', result_json = NULL, error = NULL")
            db.execute(old)
        _left_behind(config)
        assert _in_the_file(config)
        seen.clear()
        for _ in range(3):
            async with running(config):  # noqa: F811
                assert _in_the_file(config) == []
        assert seen == ["VACUUM"], times
        with sqlite3.connect(config.db_path) as db:
            db.execute("DELETE FROM scrape_replay_log")


@pytest.mark.parametrize("cut_off", [False, True])
async def test_file_that_could_not_be_written_anew_is_so_at_the_next_start(config, site, written_anew, monkeypatch, caplog, cut_off):  # noqa: F811
    look, _ = written_anew
    await _old_job(config, PAGE)
    _left_behind(config)
    look.full = True
    if cut_off:
        with monkeypatch.context() as ended:
            ended.setattr(JobStore, "forget_old_secrets", AsyncMock(side_effect=OSError))
            with pytest.raises(HuginnRuntimeError):
                async with running(config):  # noqa: F811
                    pytest.fail("The server started")
    else:
        async with running(config) as client:  # noqa: F811
            assert (await client.get("/v1/jobs")).status_code == 200
        assert "can still hold secrets of old jobs" in caplog.text
    assert _in_the_file(config)
    look.full = False
    async with running(config):  # noqa: F811
        assert _in_the_file(config) == []


async def test_command_line_shows_nothing_of_an_old_job_and_converts_none(config, site):  # noqa: F811
    job_id = await _old_job(config, f"{HOME}?token=TOKEN-IN-TEXT")
    store = JobStore(config.db_path)
    await store.init()
    seen = [*await store.list_jobs(), await store.get_job(job_id)]
    await store.close()
    assert [job["error"] for job in seen] == [job_store._NOT_CONVERTED] * 2 and "TOKEN-IN-TEXT" not in str(seen)


def test_secrets_in_names_go_and_no_name_is_lost():
    one, two = (f"{HOME}?token=long-secret&page={page}" for page in (1, 2))
    shown = f"{HOME}?token=***&page=***"
    assert GivenAddresses([one, two]).hide({one: 1, two: {"long-secret": 2}, "title": "A"}) == {shown: 1, f"{shown} (2)": {"***": 2}, "title": "A"}


def test_picture_stays_whole_and_a_field_of_that_name_does_not():
    page = {"screenshot": "iVBORw0KGgoAAAabcdefghAAA", "extract": {"screenshot": "abcdefgh"}}  # Any 8 letters can stand in a picture.
    shown = GivenAddresses([f"{HOME}?code=abcdefgh"]).hide_page(page)
    assert shown == {**page, "extract": {"screenshot": "***"}}


async def test_expired_job_is_deleted_at_the_start_and_not_looked_at(config, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(job_store, "_masked_request", None)
    await _old_job(config, f"{HOME}?token=TOKEN-IN-TEXT")
    with sqlite3.connect(config.db_path) as db:
        db.execute("UPDATE jobs SET expires_at = '2020-01-01T00:00:00+00:00'")
    async with running(config) as client:  # noqa: F811
        assert (await client.get("/v1/jobs")).json()["jobs"] == []


@pytest.mark.parametrize(("given", "shown"), [
    ([f"{HOME}long-secret?token=long-secret"], f"{HOME}***?token=***"),
    ([f"{HOME}long-secret", f"{HOME}?token=long-secret"], f"{HOME}***"),
])
def test_secret_goes_from_the_shown_address_too(given, shown):
    assert GivenAddresses(given).hide({given[0]: [given[0]]}) == {shown: [shown]}
    assert without_values(f"{HOME}long-secret?token=long-secret") == f"{HOME}***?token=***"


def test_number_that_is_a_secret_goes_and_no_other():
    found = {"token": 123456789, "price": 12345678, "ok": True, "rate": 1.5}
    assert GivenAddresses([f"{HOME}?token=123456789"]).hide(found) == {**found, "token": "***"}


@pytest.mark.parametrize("secret", ["completed", "job_result", "markdown", "metadata", "status_code", "not_found"])
async def test_secret_that_is_a_word_of_huginn_spoils_no_job(client, site, secret):  # noqa: F811
    address, bad = f"{HOME}?token={secret}", f"{HOME}gone"
    site.texts[address], site.answers[bad] = f"The word is {secret}.", {"status_code": 404, "error": f"No {secret} here"}
    crawl = await ended(client, await start(client, "/v1/crawl", url=address, limit=1))
    batch = await ended(client, await start(client, "/v1/batch/scrape", urls=[address, bad]))
    assert (crawl["status"], crawl["completed"], batch["status"]) == ("completed", 1, "completed")
    for page in (crawl["data"][0], batch["data"][0]["data"]):
        assert (page["markdown"], page["metadata"]["url"]) == ("The word is ***.", f"{HOME}?token=***")
        assert page["metadata"]["status_code"] == 200
    assert (batch["data"][1]["error_code"], batch["data"][1]["error"]) == ("not_found", "No *** here")


def _request_of(config, job_id):  # noqa: F811
    with sqlite3.connect(config.db_path) as db:
        return db.execute("SELECT request_json FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]


async def test_secret_goes_from_the_whole_request_and_only_the_webhook_waits(config, site, monkeypatch):  # noqa: F811
    asked = {
        "url": HOME, "urls": [f"{HOME}?token=long-secret", f"{HOME}items/long-secret"], "exclude_paths": ["/long-secret/"],
        "webhook_url": "https://hooks.example/long-secret",
    }
    async with running(config) as client:  # noqa: F811
        store = get_state().job_store
        job_id = await store.create_job("scrape", asked)
        stored = _request_of(config, job_id)
        shown = (await client.get("/v1/jobs")).json()["jobs"][0]["request_json"]
        await store.update_job(job_id, status="completed")
    assert json.loads(stored) == {
        "url": HOME, "urls": [f"{HOME}?token=***", f"{HOME}items/***"], "exclude_paths": ["/***/"], "webhook_url": asked["webhook_url"],
    }
    assert "long-secret" not in shown and "long-secret" not in _request_of(config, job_id)


def test_secret_is_found_three_addresses_deep_and_a_deeper_one_costs_nothing():
    assert GivenAddresses([f"{HOME}{'?next=/in' * 3}?token=abcdefgh"]).hide("It is abcdefgh") == "It is ***"
    assert len(_secrets_of(f"{HOME}{'?token=abcdefgh' * 2000}")) < 10


def test_webhook_of_a_request_that_is_nested_too_deep_is_kept():
    deep = "long-secret"
    for _ in range(5000):
        deep = [deep]
    webhook = {"webhook_url": "https://hooks.example/key"}
    assert GivenAddresses([f"{HOME}?token=long-secret"]).hide_request({"url": HOME, "schema": deep, **webhook}, keep_webhook=True) == webhook


async def test_authorization_and_a_login_go_as_they_were_given_and_as_they_are_meant(client, site):  # noqa: F811
    header, login = f"{HOME}a?authorization=Bearer%20header-secret", f"{HOME[:8]}ann:%61bcdefgh@{HOME[8:]}b"
    site.texts[header] = "You sent Bearer header-secret, so header-secret works"
    site.texts[f"{HOME}b"] = site.texts[login] = "The password %61bcdefgh is abcdefgh"
    job = await ended(client, await start(client, "/v1/batch/scrape", urls=[header]))
    assert job["data"][0]["data"]["markdown"] == "You sent ***, so *** works"
    assert GivenAddresses([login]).hide(site.texts[login]) == "The password *** is ***"


HOOK_WITH_SECRET = "https://hooks.example/send?token=long-secret"


@pytest.mark.parametrize("names", [("webhook_url", "scrape_options"), ("webhookUrl", "scrapeOptions")])
async def test_stored_request_keeps_the_words_of_huginn_and_no_secret_of_the_caller(client, config, names):  # noqa: F811
    webhook, options = names
    asked = {
        "url": f"{HOME}?token=screenshot&key=interval_seconds", webhook: HOOK_WITH_SECRET, "exclude_paths": ["/long-secret"],
        options: {
            "formats": ["screenshot"], "headers": {"Authorization": "Bearer value"}, "cookies": {"interval_seconds": "value"},
            "actions": [{"type": "screenshot"}, {"type": "click", "selector": "#screenshot"}, {"type": "type", "selector": "p", "text": "value"}],
        },
    }
    job_id = await get_state().job_store.create_job("sweep", asked)
    stored = json.loads(_request_of(config, job_id))
    assert stored == {
        "url": f"{HOME}?token=***&key=***", "webhook_url": HOOK_WITH_SECRET, "exclude_paths": ["/***"],
        "scrape_options": {
            "formats": ["screenshot"], "headers": {"Authorization": "***"}, "cookies": {"***": "***"},
            "actions": [{"type": "screenshot"}, {"type": "click", "selector": "#***"}, {"type": "type", "selector": "p", "text": "***"}],
        },
    }
    await get_state().job_store.update_job(job_id, status="completed")
    assert json.loads(_request_of(config, job_id)) == {**stored, "webhook_url": "https://hooks.example/***"}


def test_request_with_both_names_of_a_field_keeps_no_secret_of_either():
    both = {"webhook_url": HOOK_WITH_SECRET, "webhookUrl": "https://other.example/other-secret", "scrape_options": {}, "scrapeOptions": {"headers": {"X": "value"}}}
    shown = GivenAddresses.of_request(both).hide_request(both)
    assert shown == {"webhook_url": "https://hooks.example/***", "scrape_options": {}}


async def test_secret_of_a_webhook_goes_from_what_a_job_reads(client, site):  # noqa: F811
    site.texts[HOME] = f"The word long-secret, and {HOOK}, /services/HOOK-PATH, HOOK-PATH or HOOK-VALUE of our services"
    crawl = await start(client, "/v1/crawl", url=HOME, limit=1, webhook_url=HOOK_WITH_SECRET)
    batch = await start(client, "/v1/batch/scrape", urls=[HOME], webhook_url=HOOK)
    assert (await ended(client, crawl))["data"][0]["markdown"].startswith("The word ***")
    assert (await ended(client, batch))["data"][0]["data"]["markdown"] == "The word long-secret, and ***, /***, *** or *** of our services"


@pytest.mark.parametrize(("behind", "said", "in_page", "in_error"), [
    ("notify/abcdefgh", "/notify/abcdefgh", "/***", "/***"),
    ("notify/abcdefg1", "abcdefg1", "***", "***"),
    ("notify/abcdeFgh", "abcdeFgh", "***", "***"),
    ("notify/abcdefghijklmnop", "abcdefghijklmnop", "***", "***"),
    ("services/completed", "The services completed", "The services completed", "The *** ***"),
    ("services", "/services, https://hooks.example/services and our services", "/***, *** and our services",
     "/***, https://hooks.example/*** and our ***"),
    ("abcdefgh", "POST /abcdefgh", "POST /***", "POST /***"),
    ("notify/abcdefgh", "POST /abcdefgh and abcdefgh", "POST /*** and abcdefgh", "POST /*** and ***"),
    ("notify/abcdefgh/send", "/abcdefgh/send or /notify/abcdefgh", "/***/send or /notify/***", "/***/send or /notify/***"),
    ("notify/abcdefgh", "k=abcdefgh, ?abcdefgh, key:abcdefgh, %2Fabcdefgh, abcdefgh/send and (abcdefgh).",
     "k=***, ?***, key:***, %2F***, ***/send and (abcdefgh).", "k=***, ?***, key:***, %2F***, ***/send and (***)."),
    ("notify?k=abcdefgh", "k=abcdefgh, /abcdefgh and abcdefgh", "k=***, /*** and abcdefgh", "k=***, /*** and ***"),
    ("notify/abcdefgh", "%252Fabcdefgh or abcdefgh\\/send", "%252F*** or ***\\/send", "%252F*** or ***\\/send"),
    ("notify/abcdefgh", "abcdefgh?wait=1, abcdefgh;v=2, abcdefgh:x, k\\u003dabcdefgh and &#x2F;abcdefgh",
     "***?wait=1, ***;v=2, ***:x, k\\u003d*** and &#x2F;***", "***?wait=1, ***;v=2, ***:x, k\\u003d*** and &#x2F;***"),
    ("notify/k=abcdefgh", "k=abcdefgh, /abcdefgh and abcdefgh", "***, /*** and abcdefgh", "***, /*** and ***"),
    ("notify/a;v=abcdefgh", "/abcdefgh and abcdefgh", "/*** and abcdefgh", "/*** and ***"),
    ("notify?k=a%3Aabcdefgh", "/abcdefgh and abcdefgh", "/*** and abcdefgh", "/*** and ***"),
    ("notify/completed", "The%20task%20completed%20today, &quot;completed&quot;, completed? completed: completed; completed.",
     "The%20task%20completed%20today, &quot;completed&quot;, completed? completed: completed; completed.",
     "The%20task%20***%20today, &quot;***&quot;, ***? ***: ***; ***."),
    ("notify/abcdefgh?abcdefg1", "abcdefgh?abcdefg1, abcdefg1:abcdefgh and abcdefgh", "***?***, ***:*** and abcdefgh", "***?***, ***:*** and ***"),
    ("notify/abcdefgh", "abcdefgh&notify=1, abcdefgh&lt=1, abcdefgh&amp;x=1 and abcdefgh&nbsp;", "***&notify=1, ***&lt=1, ***&amp;x=1 and abcdefgh&nbsp;",
     "***&notify=1, ***&lt=1, ***&amp;x=1 and ***&nbsp;"),
    ("notify/k=%41bcdefg1", "/%41bcdefg1, Abcdefg1", "/***, ***", "/***, ***"),
    ("notify%2Fk%3D%41bcdefg1", "/%41bcdefg1, Abcdefg1", "/***, ***", "/***, ***"),
    ("abcdefg1h2/g1h2xyzw", "abcdefg1h2xyzw", "***", "***"),
    ("notify/a;threadid=abcdefg1", "/x?threadid=5 and abcdefg1", "/x?threadid=5 and ***", "/x?threadid=5 and ***"),
    ("notify/abcdefgh", "abcdefgh\\\\/send, abcdefgh\\#x and k\\x3dabcdefgh", "***\\\\/send, ***\\#x and k\\x3d***", "***\\\\/send, ***\\#x and k\\x3d***"),
    ("notify/a;v=Abc%2Fdef1", "/Abc%2Fdef1, Abc/def1", "/***, ***", "/***, ***"),
    ("notify?k=Abc%252Fdef1", "Abc%252Fdef1, Abc%2Fdef1, Abc/def1", "***, ***, ***", "***, ***, ***"),
    ("notify?redirect=%2Faccount", "/redirect and redirect=1", "/redirect and redirect=1", "/redirect and redirect=1"),
    ("notify?abcdefg1=", "abcdefg1", "***", "***"),
    ("notify/abc%2Bdefgh", "The abc+defgh and abc%2Bdefgh", "The *** and ***", "The *** and ***"),
    ("notify/a%3Bv%3DAbc%2Fdef1", "/Abc%2Fdef1, Abc/def1", "/***, ***", "/***, ***"),
    ("notify?a%3Bv%3DAbc%2Fdef1", "/Abc%2Fdef1, Abc/def1", "/***, ***", "/***, ***"),
    ("notify/a;v=YWJjZGVmZ2g=;mode=fast", "YWJjZGVmZ2g=, YWJjZGVmZ2g and mode=fast", "***, *** and mode=fast", "***, *** and mode=fast"),
    ("notify/YWJjZGVmZ2g=;mode=fast", "YWJjZGVmZ2g=, YWJjZGVmZ2g and mode=fast", "***, *** and mode=fast", "***, *** and mode=fast"),
    ("notify?v=abcdefg1%3D%2Fx", "abcdefg1", "***", "***"),
    ("notify?k=services", "k=services, /services and services", "k=***, /*** and services", "k=***, /*** and ***"),
    ("notify#k=webhooks", "k=webhooks and webhooks", "k=*** and webhooks", "k=*** and ***"),
    ("services/T1/abcdefg1", "https://shop.example/services and /services/T1/abcdefg1", "https://shop.example/services and /***",
     "https://shop.example/*** and /***"),
    ("abcdefgh/", "POST /abcdefgh or hooks.example/abcdefgh/", "POST /*** or hooks.example/***", "POST /*** or hooks.example/***"),
    ("abc1234", "POST /abc1234", "POST /***", "POST /***"),
    ("abcdefgh?wait=1", "POST /abcdefgh?wait=1 or /abcdefgh", "POST /*** or /***", "POST /*** or /***"),
    ("a/%41bcdefg1", "%41bcdefg1 or Abcdefg1", "*** or ***", "*** or ***"),
    ("T1/B2/k3?x=1", "https://hooks.example/T1/B2/k3 and T1/B2/k3?x=1 and T1", "https://hooks.example/*** and *** and T1", "https://hooks.example/*** and *** and T1"),
    ("send?k=abcdefg1&hidden-one#part-of-1", "abcdefg1 hidden-one part-of-1", "*** hidden-one ***", "*** *** ***"),
    ("hook", "The hook", "The hook", "The hook"),
])
def test_what_stands_behind_the_site_of_a_webhook_goes(behind, said, in_page, in_error):
    given = GivenAddresses([], [f"https://hooks.example/{behind}"])
    assert (given.hide(said), given.hide_in_log(said)) == (in_page, in_error)


async def test_key_of_a_webhook_goes_from_the_error_of_a_job(client, site):  # noqa: F811
    site.answers[HOME] = {"status_code": 404, "error": "No abcdefgh here"}
    job = await ended(client, await start(client, "/v1/crawl", url=HOME, limit=1, webhook_url="https://hooks.example/notify/abcdefgh"))
    assert job["status"] == "failed" and "No *** here" in job["error"]


@pytest.mark.parametrize("stream", [False, True])
async def test_key_of_a_webhook_goes_from_the_log(client, monkeypatch, caplog, stream):  # noqa: F811
    monkeypatch.setattr("huginn.tasks._read_site", AsyncMock(side_effect=HuginnValueError("No abcdefgh here")))
    answer = await client.post("/v1/crawl", json={"url": HOME, "stream": stream, "webhook_url": "https://hooks.example/notify/abcdefgh"})
    if not stream:
        await ended(client, f"/v1/crawl/{answer.json()['id']}")
    assert "failed: No *** here" in caplog.text and "abcdefgh" not in caplog.text + (answer.text if stream else "")
    assert not stream or '"error": "No *** here"' in answer.text


async def test_key_of_an_address_goes_from_the_failure_of_an_extraction_that_is_streamed(client, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr("huginn.tasks.Extractor.read_page", AsyncMock(side_effect=HuginnValueError("No abcdefgh here")))
    answer = await client.post("/v1/extract", json={"urls": [f"{HOME}?token=abcdefgh"], "prompt": "the title", "stream": True})
    done = json.loads(answer.text.strip().rpartition("data: ")[2])
    assert "No *** here" in json.dumps(done) and "abcdefgh" not in json.dumps(done) + caplog.text


async def test_key_of_a_webhook_goes_from_the_errors_of_a_crawl_that_is_streamed(client, site):  # noqa: F811
    site.answers[HOME] = {"status_code": 404, "error": "No abcdefgh here"}
    body = {"url": HOME, "limit": 1, "stream": True, "webhook_url": "https://hooks.example/notify/abcdefgh"}
    answer = await client.post("/v1/crawl", json=body)
    assert answer.text.count("No *** here") == 2 and "abcdefgh" not in answer.text  # As the error and among the errors.


@pytest.mark.parametrize(("address", "shown", "said", "left"), [
    (f"{HOME}page&lang=en?token=abcdefgh", f"{HOME}page&lang=en?token=***", "abcdefgh", "***"),
    (f"{HOME}a=b&token=abcdefgh", f"{HOME}a=b&token=abcdefgh", "abcdefgh", "abcdefgh"),  # A path.
    (f"{HOME}?token=abc?defgh=1&x=2", f"{HOME}?token=***&x=***", "abc?defgh=1", "***"),
    (f"{HOME}#a?b=1&token=abcdefgh", f"{HOME}#a?b=***&token=***", "abcdefgh", "***"),
    (f"{HOME}#/login?token=abcdefgh", f"{HOME}#/login?token=***", "abcdefgh", "***"),
    (f"{HOME}#/token?page=elephants", f"{HOME}#/token?page=***", "elephants", "elephants"),
    (f"{HOME}?next=/in?token=abcdefgh", f"{HOME}?next=***", "abcdefgh", "***"),
    (f"{HOME}?next=https%3A%2F%2Fann:password1%40b.example%2F%3Ftoken%3Dabcdefgh", f"{HOME}?next=***", "password1 abcdefgh", "*** ***"),
    (f"{HOME}?token=a%252Fb%252Fc", f"{HOME}?token=***", "a%2Fb%2Fc or a%252Fb%252Fc", "*** or ***"),
    (f"{HOME}?token=%61%62%63", f"{HOME}?token=***", "abc or %61%62%63", "abc or %61%62%63"),
    (f"{HOME}?authorization=Bearer%20a%252Fb%252Fc", f"{HOME}?authorization=***", "a%2Fb%2Fc or a%252Fb%252Fc", "*** or ***"),
    (f"{HOME}?authorization=%42earer%20abcdefgh", f"{HOME}?authorization=***", "abcdefgh", "***"),
    (f"{HOME}?authorization=Bearer+%2561bcdefgh", f"{HOME}?authorization=***", "%61bcdefgh", "***"),
    ("https://a.example:99999/?token=abcdefgh", "https://a.example:99999/?token=***", "abcdefgh", "***"),
])
def test_names_are_looked_for_in_the_query_and_the_fragment_only(address, shown, said, left):
    given = GivenAddresses([address])
    assert (given.hide(address), given.hide(said), given.hide_in_log(said)) == (shown, left, left)


async def test_schedule_shows_no_secret_of_its_own_webhook_and_sends_none(client, site, monkeypatch):  # noqa: F811
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr("huginn.webhook.send_webhook", sent)
    request = {"url": f"{HOME}items/long-secret", "scrapeOptions": {"headers": {"X-Key": "HEADER-VALUE"}}}
    schedules = get_state().scheduler
    await schedules.stop()  # Or its own first tick can take the turn.
    body = {"name": "long-secret", "job_type": "crawl", "interval_seconds": 86400, "webhook_url": HOOK_WITH_SECRET, "request": request}
    made = await client.post("/v1/schedule", json=body)
    path = f"/v1/schedule/{made.json()['id']}"
    await get_state().job_store.update_schedule(made.json()["id"], next_run=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert await schedules.tick() == [made.json()["id"]]
    await soon(schedules._webhooks.end())
    await ended(client, f"/v1/crawl/{(await client.get(path)).json()['last_job_id']}")
    assert sent.await_args.args[0] == HOOK_WITH_SECRET
    for told in (made.text, (await client.get(path)).text, (await client.get("/v1/schedule")).text, str(sent.await_args.args[1])):
        assert f"{HOME}items/***" in told and "long-secret" not in told and "HEADER-VALUE" not in told
    assert site.read == [request["url"]]


async def test_watch_shows_no_secret_of_its_webhook_or_in_its_selectors(client, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(watcher, "_watch_store", watcher.WatchStore())
    page, selector = f"{HOME}items/long-secret?key=other-secret", 'a[href*="other-secret"]'
    get_state().watcher.store = watcher.get_watch_store()
    body = {"url": page, "webhook_url": HOOK_WITH_SECRET, "selectors": [selector]}
    site.answers[page] = {"status_code": 500}
    answers = [await client.post("/v1/watch", json=body)]  # Nothing knows this page yet.
    del site.answers[page]
    answers += [await client.post("/v1/watch", json=body)]
    [entry] = (await client.get("/v1/watches")).json()["watches"]
    at = f"/v1/watch/{quote(entry['url'], safe='')}"
    answers += [await client.get(at)]
    site.answers[page] = {"status_code": 500}
    answers += [await client.post(f"{at}/check"), await client.get(at), await client.get("/v1/watches"), await client.post("/v1/watch", json=body)]
    assert [answer.json()["success"] for answer in answers] == [False, True, True, False, True, True, False]
    for answer in answers:
        assert f"{HOME}items/***?key=***" in answer.text
        assert "long-secret" not in answer.text and "other-secret" not in answer.text
    assert (await watcher.get_watch_store().get(page)).selectors == [selector]


async def test_name_of_a_schedule_loses_the_values_of_an_address_in_it_and_keeps_its_words(client):  # noqa: F811
    page, hook = f"{HOME}page?token=abc", "https://hooks.example/services/completed"
    body = {"name": f"Fetch {page} for completed orders", "job_type": "crawl", "interval_seconds": 86400, "webhook_url": hook, "request": {"url": page}}
    assert (await client.post("/v1/schedule", json=body)).json()["name"] == f"Fetch {HOME}page?token=*** for completed orders"


async def test_schedule_that_cannot_start_tells_its_webhook_no_secret(client, monkeypatch, caplog):  # noqa: F811
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr("huginn.webhook.send_webhook", sent)

    async def refuses(job_type, request):
        raise HuginnValueError("The page /items/long-secret cannot be read")

    monkeypatch.setitem(_HANDLERS, "crawl", refuses)
    schedules = get_state().scheduler
    await schedules.stop()
    body = {"name": "daily", "job_type": "crawl", "interval_seconds": 86400, "webhook_url": HOOK_WITH_SECRET, "request": {"url": HOME}}
    made = (await client.post("/v1/schedule", json=body)).json()
    await get_state().job_store.update_schedule(made["id"], next_run=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert await schedules.tick() == []
    await soon(schedules._webhooks.end())
    assert sent.await_args.args[1]["error"] == "The page /items/*** cannot be read"
    assert "The page /items/*** cannot be read" in caplog.text and "long-secret" not in caplog.text


@pytest.mark.parametrize("known", [None, "https://hooks.example/known-key"])
async def test_reason_of_a_failed_update_tells_no_secret_of_the_webhook_that_came_with_it(client, site, monkeypatch, known):  # noqa: F811
    monkeypatch.setattr(watcher, "_watch_store", watcher.WatchStore())
    get_state().watcher.store = watcher.get_watch_store()
    assert (await client.post("/v1/watch", json={"url": HOME, "webhook_url": known})).json()["success"]
    site.answers[HOME] = {"status_code": 404, "error": "No long-secret and no known-key here"}
    answers = [await client.post("/v1/watch", json={"url": HOME, "webhook_url": HOOK_WITH_SECRET})]
    answers += [await client.get("/v1/watches"), await client.get(f"/v1/watch/{quote(HOME, safe='')}")]
    for answer in answers:
        assert f"No *** and no {'***' if known else 'known-key'} here" in answer.text


async def test_older_change_tells_no_secret_of_a_newer_webhook(client, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(watcher, "_watch_store", watcher.WatchStore())
    get_state().watcher.store = watcher.get_watch_store()
    for text in ("Bread", "Bread. And long-secret."):
        site.texts[HOME] = text
        await client.post("/v1/watch", json={"url": HOME})
    await client.post("/v1/watch", json={"url": HOME, "webhook_url": HOOK_WITH_SECRET})
    [_, change, _] = (await client.get(f"/v1/watch/{quote(HOME, safe='')}")).json()["history"]
    assert change["detected_changes"] == ["+ Added: Bread.", "+ Added: And ***.", "- Removed: Bread"]


async def test_log_of_a_check_that_fails_later_tells_no_secret(monkeypatch, caplog):
    store, again = watcher.WatchStore(), asyncio.Event()
    page = f"{HOME}long-secret"
    await store.watch(page, webhook_url=HOOK_WITH_SECRET)
    pages = watcher.PageWatcher(None, store)

    async def fails_once(url):
        if caplog.records:
            again.set()
            await asyncio.Event().wait()
        raise HuginnValueError("No long-secret here")

    monkeypatch.setattr(pages, "check_and_notify", fails_once)
    await happens(again, await pages.start_monitoring(page, 0))
    pages.stop_all()
    assert f"Monitor check failed for {HOME}***: No *** here" in caplog.text


def test_a_page_of_one_repeated_sign_takes_little_memory():
    page = "0" * 2**18
    given = GivenAddresses(["https://shop.example/?token=00000000"])
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        shown = given.hide(page)
        used = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not was_tracing:
            tracemalloc.stop()
    assert shown == "***"
    assert used < 8 * len(page)
