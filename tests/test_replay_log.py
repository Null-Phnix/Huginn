"""Tests for the ReplayLog SQLite-backed scrape audit trail."""

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest
import pytest_asyncio

from huginn import replay_log as replay_log_module
from huginn.database import forget_old_secrets
from huginn.replay_log import ReplayLog


@pytest_asyncio.fixture
async def replay_log(temp_db):
    """Create and initialize a ReplayLog instance."""
    rl = ReplayLog(temp_db)
    await rl.init()
    yield rl
    await rl.close()


class TestReplayLogInit:
    """Tests for ReplayLog initialization and schema."""

    async def test_init_creates_table(self, temp_db):
        rl = ReplayLog(temp_db)
        await rl.init()
        # Table should exist — verify by inserting a row
        log_id = await rl.log_scrape(url="https://example.com", method="scrape")
        assert log_id is not None
        await rl.close()

    async def test_reopen_existing_db(self, temp_db):
        """Opening the same DB twice should not fail (IF NOT EXISTS)."""
        rl1 = ReplayLog(temp_db)
        await rl1.init()
        await rl1.log_scrape(url="https://example.com")
        await rl1.close()

        rl2 = ReplayLog(temp_db)
        await rl2.init()
        entries = await rl2.list_replay_logs()
        assert len(entries) == 1
        await rl2.close()


class TestLogScrape:
    """Tests for log_scrape()."""

    async def test_basic_log_entry(self, replay_log):
        log_id = await replay_log.log_scrape(
            url="https://example.com",
            method="scrape",
            status="success",
            duration_ms=150,
        )
        assert log_id is not None

        entry = await replay_log.get_replay_log(log_id)
        assert entry is not None
        assert entry["url"] == "https://example.com"
        assert entry["method"] == "scrape"
        assert entry["status"] == "success"
        assert entry["duration_ms"] == 150
        assert entry["error"] is None

    async def test_log_with_error(self, replay_log):
        log_id = await replay_log.log_scrape(
            url="https://broken.com",
            method="scrape",
            status="error",
            error="Connection refused",
            duration_ms=50,
        )
        entry = await replay_log.get_replay_log(log_id)
        assert entry["status"] == "error"
        assert entry["error"] == "Connection refused"

    async def test_log_with_request_and_response(self, replay_log):
        req = {"url": "https://example.com", "formats": ["markdown", "html"]}
        resp = {"title": "Example", "markdown_length": 1234}
        log_id = await replay_log.log_scrape(
            url="https://example.com",
            request=req,
            response_summary=resp,
        )
        entry = await replay_log.get_replay_log(log_id)
        assert json.loads(entry["request_json"]) == req
        assert json.loads(entry["response_summary"]) == resp

    async def test_log_truncates_long_error(self, replay_log):
        long_error = "x" * 10000
        log_id = await replay_log.log_scrape(
            url="https://example.com",
            error=long_error,
        )
        entry = await replay_log.get_replay_log(log_id)
        assert len(entry["error"]) < 5000  # truncated

    async def test_log_truncates_long_response(self, replay_log):
        big_response = {"data": "x" * 10000}
        log_id = await replay_log.log_scrape(
            url="https://example.com",
            response_summary=big_response,
        )
        entry = await replay_log.get_replay_log(log_id)
        summary = entry["response_summary"]
        assert len(summary) < 5000
        assert summary.endswith("…")

    async def test_log_with_http_status(self, replay_log):
        log_id = await replay_log.log_scrape(
            url="https://example.com",
            http_status=200,
        )
        entry = await replay_log.get_replay_log(log_id)
        assert entry["http_status"] == 200

    async def test_log_minimal_fields(self, replay_log):
        """Only url is required."""
        log_id = await replay_log.log_scrape(url="https://minimal.com")
        entry = await replay_log.get_replay_log(log_id)
        assert entry["url"] == "https://minimal.com"
        assert entry["method"] == "scrape"  # default
        assert entry["status"] == "success"  # default


class TestListReplayLogs:
    """Tests for list_replay_logs()."""

    async def test_list_all(self, replay_log):
        for i in range(5):
            await replay_log.log_scrape(url=f"https://example{i}.com")
        entries = await replay_log.list_replay_logs()
        assert len(entries) == 5

    async def test_list_filter_by_url(self, replay_log):
        await replay_log.log_scrape(url="https://a.com")
        await replay_log.log_scrape(url="https://b.com")
        await replay_log.log_scrape(url="https://a.com")
        entries = await replay_log.list_replay_logs(url="https://a.com")
        assert len(entries) == 2
        assert all(e["url"] == "https://a.com" for e in entries)

    async def test_list_filter_by_status(self, replay_log):
        await replay_log.log_scrape(url="https://a.com", status="success")
        await replay_log.log_scrape(url="https://b.com", status="error")
        await replay_log.log_scrape(url="https://c.com", status="success")
        entries = await replay_log.list_replay_logs(status="error")
        assert len(entries) == 1
        assert entries[0]["status"] == "error"

    async def test_list_filter_by_method(self, replay_log):
        await replay_log.log_scrape(url="https://a.com", method="scrape")
        await replay_log.log_scrape(url="https://b.com", method="crawl")
        entries = await replay_log.list_replay_logs(method="crawl")
        assert len(entries) == 1
        assert entries[0]["method"] == "crawl"

    async def test_list_limit_and_offset(self, replay_log):
        for i in range(10):
            await replay_log.log_scrape(url=f"https://example{i}.com")
        entries = await replay_log.list_replay_logs(limit=3, offset=0)
        assert len(entries) == 3
        entries2 = await replay_log.list_replay_logs(limit=3, offset=3)
        assert len(entries2) == 3
        # Ensure offset works — different entries
        assert entries[0]["id"] != entries2[0]["id"]

    async def test_list_ordered_descending(self, replay_log):
        """Most recent entries should come first."""
        import time
        await replay_log.log_scrape(url="https://first.com")
        time.sleep(0.01)
        await replay_log.log_scrape(url="https://second.com")
        entries = await replay_log.list_replay_logs()
        assert entries[0]["url"] == "https://second.com"
        assert entries[1]["url"] == "https://first.com"


class TestGetReplayLog:
    """Tests for get_replay_log()."""

    async def test_get_nonexistent(self, replay_log):
        entry = await replay_log.get_replay_log("nonexistent-id")
        assert entry is None

    async def test_get_existing(self, replay_log):
        log_id = await replay_log.log_scrape(url="https://example.com")
        entry = await replay_log.get_replay_log(log_id)
        assert entry is not None
        assert entry["id"] == log_id


class TestCleanupExpired:
    """Tests for cleanup_expired()."""

    async def test_cleanup_removes_old_entries(self, replay_log):
        from datetime import datetime, timedelta, timezone

        # Log an entry
        await replay_log.log_scrape(url="https://old.com")

        # Manually backdate the entry
        old_time = (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat()
        await replay_log._db.execute(
            "UPDATE scrape_replay_log SET created_at = ? WHERE url = ?",
            (old_time, "https://old.com"),
        )
        await replay_log._db.commit()

        # Log a recent entry
        await replay_log.log_scrape(url="https://new.com")

        # Cleanup entries older than 168 hours (7 days)
        deleted = await replay_log.cleanup_expired(max_age_hours=168)
        assert deleted == 1

        entries = await replay_log.list_replay_logs()
        assert len(entries) == 1
        assert entries[0]["url"] == "https://new.com"

    async def test_cleanup_with_no_expired(self, replay_log):
        await replay_log.log_scrape(url="https://example.com")
        deleted = await replay_log.cleanup_expired(max_age_hours=168)
        assert deleted == 0


class TestStats:
    """Tests for stats()."""

    async def test_stats_empty(self, replay_log):
        stats = await replay_log.stats()
        assert stats["total"] == 0
        assert stats["by_status"] == {}
        assert stats["by_method"] == {}

    async def test_stats_with_entries(self, replay_log):
        await replay_log.log_scrape(url="https://a.com", status="success", method="scrape")
        await replay_log.log_scrape(url="https://b.com", status="error", method="scrape")
        await replay_log.log_scrape(url="https://c.com", status="success", method="crawl")

        stats = await replay_log.stats()
        assert stats["total"] == 3
        assert stats["by_status"]["success"] == 2
        assert stats["by_status"]["error"] == 1
        assert stats["by_method"]["scrape"] == 2
        assert stats["by_method"]["crawl"] == 1


async def test_secrets_that_an_older_version_stored_leave_the_file(temp_db):
    async def opened():
        log = ReplayLog(temp_db)
        await log.init()
        return log

    await (await opened()).close()
    request = {"url": "https://ann:hush@site.example/a?q=hush", "headers": {"X-Key": "hush"}, "cookies": {"session": "hush"}}
    rows = {"kept": json.dumps(request), "broken": '{"headers": "hush', "plain": '{"url": "https://site.example/b"}'}
    with sqlite3.connect(temp_db) as old:
        old.executemany(
            "INSERT INTO scrape_replay_log (id, url, request_json, created_at) VALUES (?, ?, ?, '9999')",
            [(name, request["url"], stored) for name, stored in rows.items()],
        )

    log = await opened()
    entries = {entry["id"]: entry for entry in await log.list_replay_logs()}
    await log.close()

    assert {entry["url"] for entry in entries.values()} == {"https://site.example/a?q=***"}
    assert json.loads(entries["kept"]["request_json"]) == {
        "url": "https://site.example/a?q=***", "headers": {"X-Key": "***"}, "cookies": {"session": "***"},
    }
    assert entries["broken"]["request_json"] is None
    assert entries["plain"]["request_json"] == rows["plain"]
    assert b"hush" not in Path(temp_db).read_bytes()


async def test_entries_are_masked_once(temp_db, monkeypatch):
    log = ReplayLog(temp_db)
    await log.init()
    try:
        await log.log_scrape("https://site.example/", request={"headers": {"X-Key": "hush"}})
        assert "masked" not in (await log.list_replay_logs())[0]
    finally:
        await log.close()
    looked_at = Mock(wraps=replay_log_module._without_secrets)
    monkeypatch.setattr(replay_log_module, "_without_secrets", looked_at)
    with sqlite3.connect(temp_db) as old:  # An older version names its columns, and knows none for this.
        old.execute("INSERT INTO scrape_replay_log (id, url, request_json, created_at) VALUES ('old', 'x', '{}', '9999')")
    for _ in range(2):
        again = ReplayLog(temp_db)
        await again.init()
        await again.close()
    looked_at.assert_called_once_with("x", {}, None, None)


async def test_error_and_summary_hold_no_secret_of_the_address(temp_db):
    url, shown = "https://site.example/a?token=long-secret&q=lamp", "https://site.example/a?token=***&q=***"
    said = {"error": f"No answer from {url}, and long-secret is wrong", "summary": {"url": url, "title": "A lamp", "seen": "long-secret"}}
    log = ReplayLog(temp_db)
    await log.init()
    new = await log.log_scrape(url, error=said["error"], response_summary=said["summary"])
    await log.close()
    with sqlite3.connect(temp_db) as old:
        old.executemany(
            "INSERT INTO scrape_replay_log (id, url, request_json, error, response_summary, created_at, masked) VALUES (?, ?, ?, ?, ?, '9999', ?)",
            [(f"{masked}", url, json.dumps({"url": url}), said["error"], json.dumps(said["summary"]), masked) for masked in (0, 1)],
        )
    await log.init()
    entries = {entry["id"]: entry for entry in await log.list_replay_logs()}
    await log.close()
    assert len(entries) == 3 and b"long-secret" not in Path(temp_db).read_bytes()
    assert entries[new]["error"] == f"No answer from {shown}, and *** is wrong"
    assert json.loads(entries[new]["response_summary"]) == {"url": shown, "title": "A lamp", "seen": "***"}


@pytest.mark.parametrize("masked", [0, 1])
@pytest.mark.parametrize("request_json", ['{"url": "https://site.example/a", "headers": {"Authorization": "***"}}', "no JSON"])
async def test_error_and_summary_of_an_older_version_go(temp_db, masked, request_json):
    """It took the header out of the request and left it in the error, so nobody can say that it is a secret."""
    await (await opened(temp_db)).close()
    with sqlite3.connect(temp_db) as old:
        old.executemany(
            "INSERT INTO scrape_replay_log (id, url, method, status, request_json, error, response_summary, http_status, created_at, masked) "
            "VALUES (?, 'https://site.example/a', 'scrape', ?, ?, ?, ?, 401, '9999', ?)",
            [("bad", "error", request_json, "The key header-secret is wrong", '{"title": "header-secret"}', masked),
             ("good", "success", request_json, None, '{"title": "header-secret"}', masked)],
        )
    log = await opened(temp_db)
    entries = {entry["id"]: entry for entry in await log.list_replay_logs()}
    await log.close()
    assert b"header-secret" not in Path(temp_db).read_bytes()
    assert entries["bad"]["error"] == replay_log_module._DROPPED and entries["good"]["error"] is None
    for name, status in (("bad", "error"), ("good", "success")):
        entry = entries[name]
        assert (entry["url"], entry["method"], entry["status"], entry["http_status"], entry["created_at"], entry["response_summary"]) == (
            "https://site.example/a", "scrape", status, 401, "9999", None)


@pytest.mark.parametrize(("logged", "asked", "found"), [
    ("https://site.example/items/long-secret", "https://site.example/items/long-secret", True),
    ("https://site.example/items/long-secret", "https://site.example/items/***", True),
    ("https://site.example/items/long-secret", "https://site.example/other/long-secret", False),
    ("https://site.example/items/long-secret", "https://site.example/items", False),
    ("https://site.example/long-secret/a/long-secret/b", "https://site.example/long-secret/a/long-secret/b", True),
    ("https://site.example/long-secret/a/long-secret/b", "https://site.example/long-secret/c/long-secret/b", False),
    ("https://site.example/long-secret/b", "https://site.example/long-secret/c", False),
    ("https://site.example/ab-long-secret-ba", "https://site.example/ab-ba", False),
    ("https://ann:pw@site.example/a?page=2", "https://ann:pw@site.example/a?page=2", True),
    ("https://site.example/a?page=2", "https://site.example/a?size=2", False),
    ("https://site.example/a.b", "https://site.example/a.b", True),
    ("https://site.example/a.b", "https://site.example/a-b", False),
    ("https://site.example/a", "https://site.example/a/b", False),
])
async def test_entry_is_found_by_its_address_whatever_was_masked_in_it(temp_db, logged, asked, found):
    log = await opened(temp_db)
    try:
        await log.log_scrape(logged, request={"url": "https://site.example/?token=long-secret"})
        assert len(await log.list_replay_logs(url=asked)) == found
    finally:
        await log.close()


async def test_old_entries_are_masked_a_few_at_a_time_and_a_cut_off_start_goes_on(temp_db, monkeypatch):
    await (await opened(temp_db)).close()
    with sqlite3.connect(temp_db) as old:
        old.executemany("INSERT INTO scrape_replay_log (id, url, created_at) VALUES (?, 'https://site.example/?key=hush', '9999')", [(n,) for n in range(5)])
    monkeypatch.setattr(replay_log_module, "_OLD_AT_ONCE", 2)
    executemany, at_once = aiosqlite.Connection.executemany, []

    async def cut_off_at_the_second(self, sql, rows):
        at_once.append(len(rows))
        if len(at_once) == 2:
            raise asyncio.CancelledError
        await executemany(self, sql, rows)

    monkeypatch.setattr(aiosqlite.Connection, "executemany", cut_off_at_the_second)
    with pytest.raises(asyncio.CancelledError):
        await opened(temp_db)
    with sqlite3.connect(temp_db) as left:
        assert [row[0] for row in left.execute("SELECT count(*) FROM scrape_replay_log WHERE url LIKE '%hush'")] == [3]
    log = await opened(temp_db)
    assert {entry["url"] for entry in await log.list_replay_logs()} == {"https://site.example/?key=***"}
    await log.close()
    assert at_once == [2, 2, 2, 1]


async def opened(path):
    log = ReplayLog(path)
    try:
        await log.init()
    except BaseException:
        await log.close()
        raise
    return log


async def test_database_of_an_older_version_gets_its_entries_masked(temp_db):
    with sqlite3.connect(temp_db) as old:
        old.executescript(replay_log_module.SCHEMA.replace(",\n    masked INTEGER NOT NULL DEFAULT 0", ""))
        old.execute(
            "INSERT INTO scrape_replay_log (id, url, request_json, created_at) VALUES ('old', 'x', ?, '9999')",
            [json.dumps({"headers": {"X-Key": "hush"}})],
        )
    log = ReplayLog(temp_db)
    await log.init()
    try:
        assert json.loads((await log.get_replay_log("old"))["request_json"]) == {"headers": {"X-Key": "***"}}
    finally:
        await log.close()


@pytest.mark.parametrize(("address", "stored"), [
    ("https://site.example/a=1?key=hush&page=&flag#at=hush", "https://site.example/a=1?key=***&page=&***#at=***"),
    ("https://site.example/?next=/b?key=hush", "https://site.example/?next=***"),
    ("https://site.example/a#part", "https://site.example/a#part"),
])
async def test_values_in_the_query_of_an_address_are_not_stored(temp_db, address, stored):
    request = {"url": address, "urls": [address], "scrape_options": {"url": address}}
    log = ReplayLog(temp_db)
    await log.init()
    try:
        await log.log_scrape(address, request=request)
        [entry] = await log.list_replay_logs(url=address)  # It is found by the whole address too.
    finally:
        await log.close()
    assert entry["url"] == stored
    assert json.loads(entry["request_json"]) == {"url": stored, "urls": [stored], "scrape_options": {"url": stored}}
    assert b"hush" not in Path(temp_db).read_bytes()


async def test_entries_of_1_4_0_lose_the_values_of_their_query(temp_db):
    log = ReplayLog(temp_db)
    await log.init()
    await log.close()
    address = "https://site.example/?key=hush"
    with sqlite3.connect(temp_db) as old:
        old.execute(
            "INSERT INTO scrape_replay_log (id, url, request_json, created_at, masked) VALUES ('old', ?, ?, '9999', 1)",
            [address, json.dumps({"url": address})],
        )
    await log.init()
    await log.close()
    assert b"hush" not in Path(temp_db).read_bytes()


@pytest.mark.parametrize("old", [False, True])
async def test_secret_of_the_address_goes_from_the_whole_request(temp_db, old):
    url, request = "https://site.example/?token=long-secret", {
        "url": "https://site.example/items/long-secret", "headers": {"long-secret": "x"},
        "actions": [{"type": "click", "selector": "[data-token='long-secret']"}],
    }
    log = ReplayLog(temp_db)
    await log.init()
    if old:
        await log.close()
        with sqlite3.connect(temp_db) as database:
            database.execute(
                "INSERT INTO scrape_replay_log (id, url, request_json, created_at) VALUES ('old', ?, ?, '9999')", (url, json.dumps(request))
            )
        await log.init()
    else:
        await log.log_scrape(url, request=request)
    [entry] = await log.list_replay_logs()
    await log.close()
    assert json.loads(entry["request_json"]) == {
        "url": "https://site.example/items/***", "headers": {"***": "***"},
        "actions": [{"type": "click", "selector": "[data-token='***']"}],
    }


@pytest.mark.parametrize("depth", [700, 100_000])  # One that can be read and not be searched, and one that cannot be read.
async def test_request_that_is_nested_too_deep_does_not_keep_the_others_from_being_read(temp_db, depth):
    await (log := ReplayLog(temp_db)).init()
    await log.close()
    deep = '{"url": "https://site.example/", "schema": ' + '{"a": ' * depth + '"long-secret"' + "}" * depth + "}"
    with sqlite3.connect(temp_db) as database:
        database.executemany(
            "INSERT INTO scrape_replay_log (id, url, request_json, created_at) VALUES (?, 'https://site.example/?token=long-secret', ?, '9999')",
            [("a", deep), ("b", '{"url": "https://site.example/?token=long-secret"}')],
        )
    await log.init()
    entries = {entry["id"]: entry["request_json"] for entry in await log.list_replay_logs()}
    await log.close()
    assert json.loads(entries["b"]) == {"url": "https://site.example/?token=***"}
    assert "long-secret" not in str(entries)


@pytest.mark.parametrize("ends", [sqlite3.OperationalError, asyncio.CancelledError])
async def test_log_that_did_not_open_leaves_no_connection(temp_db, monkeypatch, ends):
    monkeypatch.setattr(ReplayLog, "_mask_old_entries", AsyncMock(side_effect=ends))
    before = threading.active_count()
    with pytest.raises(ends):
        await ReplayLog(temp_db).init()
    for _ in range(100):  # The thread ends a moment after the connection.
        if threading.active_count() == before:
            break
        await asyncio.sleep(0.05)
    assert threading.active_count() == before


async def test_old_entries_are_all_as_they_were_when_a_start_ends_among_them(temp_db, monkeypatch):
    """The next start does the whole work, and writes the file anew."""
    log = ReplayLog(temp_db)
    await log.init()
    try:
        await forget_old_secrets(log._db)
    finally:
        await log.close()
    with sqlite3.connect(temp_db) as old:
        old.executemany(
            "INSERT INTO scrape_replay_log (id, url, created_at) VALUES (?, 'https://site.example/?key=hush', '9999')", [(str(n),) for n in range(150)]
        )

    def rows():
        with sqlite3.connect(temp_db) as db:
            [(masked,)], [(done,)] = db.execute("SELECT count(*) FROM scrape_replay_log WHERE url LIKE '%***'"), db.execute("PRAGMA user_version")
        return masked, done

    execute, stored = aiosqlite.Connection.execute, []

    async def ends_at_the_second(self, sql, *given):
        stored.extend([sql] if sql == "COMMIT" else [])
        if len(stored) == 2:
            raise sqlite3.OperationalError("database or disk is full")
        return await execute(self, sql, *given)

    with monkeypatch.context() as full:
        full.setattr(aiosqlite.Connection, "execute", ends_at_the_second)
        with pytest.raises(sqlite3.OperationalError):
            await log.init()
    assert rows() == (100, 0)
    await log.init()
    try:
        await forget_old_secrets(log._db)
    finally:
        await log.close()
    assert rows() == (150, 1) and b"hush" not in Path(temp_db).read_bytes()
