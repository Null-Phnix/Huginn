"""
Huginn Replay Log — SQLite-backed scrape audit trail.

Records every scrape/crawl/extract call with timing, status, and
abbreviated request/response context so failures can be looked into
later. The secrets in a request are not kept, so it cannot be sent again.
Lives in the same SQLite DB as JobStore.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite

from .database import note_old_secrets, open_database
from .masking import MASK, GivenAddresses
from .web_address import without_credentials

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS scrape_replay_log (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'scrape',
    status TEXT NOT NULL DEFAULT 'success',
    error TEXT,
    duration_ms INTEGER,
    request_json TEXT,
    response_summary TEXT,
    http_status INTEGER,
    created_at TEXT NOT NULL,
    masked INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_replay_url ON scrape_replay_log(url);
CREATE INDEX IF NOT EXISTS idx_replay_created ON scrape_replay_log(created_at);
CREATE INDEX IF NOT EXISTS idx_replay_status ON scrape_replay_log(status);
"""

_MAX_SUMMARY_LEN = 4096
# What `masked` says: 2 for an entry without secrets, 1 for one whose addresses still have the values of their query.
_MASKED = 2
_NEW_COLUMNS = (("scrape_replay_log", "masked", "INTEGER NOT NULL DEFAULT 0"),)
_OLD_AT_ONCE = 100
_DROPPED = "An older version of Huginn stored this error. It was dropped at the update, because it could hold secrets"


def _stored_request(text: Optional[str]) -> Optional[Dict[str, Any]]:
    """What an entry holds as its request. None for anything else, because nobody can say what is in it."""
    try:
        request = json.loads(text) if text else None
    except (ValueError, RecursionError):  # The second for one that is nested too deep.
        return None
    return request if isinstance(request, dict) else None


def _without_secrets(
    url: str, request: Optional[Dict[str, Any]], error: Optional[str], summary: Optional[str]
) -> Tuple[str, Optional[str], Optional[str], Optional[str]]:
    """The four texts of an entry as they are stored: address, request, error and summary of the response."""
    given = GivenAddresses.of_request(request, url)
    return (
        given.hide(url),
        json.dumps(given.hide_request(request), default=str) if request else None,
        _truncate(given.hide_in_log(error)) if error else None,
        _truncate(given.hide_in_log(summary)) if summary else None,
    )


def _stands_for(stored: str, address: str) -> bool:
    """Whether *stored* is what the log holds for *address*. Each `***` in it stands for any text."""
    first, *parts = stored.split(MASK)
    if not parts:
        return stored == address
    last = parts.pop()
    at, end = len(first), len(address) - len(last)
    if at > end or not address.startswith(first) or not address.endswith(last):
        return False
    for part in parts:
        at = address.find(part, at, end)
        if at < 0:
            return False
        at += len(part)
    return True


def _entry(row: aiosqlite.Row) -> Dict[str, Any]:
    return {name: row[name] for name in row.keys() if name != "masked"}


def _truncate(value: str, limit: int = _MAX_SUMMARY_LEN) -> str:
    if value and len(value) > limit:
        return value[:limit] + "…"
    return value


class ReplayLog:
    """Async SQLite replay log for scrape audit trails."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def init(self):
        """Open the database, delete what is too old, and take the secrets out of what an older version stored."""
        self._db = await open_database(self.db_path, SCHEMA, _NEW_COLUMNS)
        try:
            await self._db.create_function("stands_for", 2, _stands_for)
            await self.cleanup_expired()
            await self._mask_old_entries()
        except BaseException:  # Nobody closes a log that never opened, and its thread would keep the program from ending.
            await self.close()
            raise
        logger.info(f"ReplayLog initialized: {self.db_path}")

    async def _mask_old_entries(self):
        """That older version may run again, and gives a lower *masked*. A few at a time, so that they fit in the memory.

        It took logins and headers out of the request only, so nobody can say what is secret in the error and the
        summary. Both go.
        """
        done = 0
        while rows := await self._db.execute_fetchall(
            "SELECT id, url, request_json, error IS NOT NULL AS failed FROM scrape_replay_log WHERE masked < ? LIMIT ?",
            (_MASKED, _OLD_AT_ONCE),
        ):
            if not done:
                await note_old_secrets(self._db)
            await self._db.execute("BEGIN IMMEDIATE")  # To store each row by itself takes a hundred times as long.
            try:
                await self._db.executemany(
                    "UPDATE scrape_replay_log SET url = ?, request_json = ?, error = ?, response_summary = ?, masked = ? WHERE id = ?",
                    [
                        (*_without_secrets(row["url"], _stored_request(row["request_json"]), _DROPPED if row["failed"] else None, None),
                         _MASKED, row["id"])
                        for row in rows
                    ],
                )
                await self._db.execute("COMMIT")
            except BaseException:
                await self._db.rollback()
                raise
            done += len(rows)
        if done:
            logger.info("Took the secrets out of %s old entries of the replay log", done)

    async def close(self):
        """Close database connection."""
        if self._db:
            await self._db.close()
            self._db = None

    async def log_scrape(
        self,
        url: str,
        method: str = "scrape",
        status: str = "success",
        error: Optional[str] = None,
        duration_ms: Optional[int] = None,
        request: Optional[Dict[str, Any]] = None,
        response_summary: Optional[Dict[str, Any]] = None,
        http_status: Optional[int] = None,
    ) -> str:
        """Record a scrape attempt, without the secrets in it, and return the log entry ID."""
        log_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        shown_url, request_json, error, summary = _without_secrets(
            url, request, error, json.dumps(response_summary, default=str) if response_summary else None
        )
        await self._db.execute(
            "INSERT INTO scrape_replay_log "
            "(id, url, method, status, error, duration_ms, request_json, "
            "response_summary, http_status, created_at, masked) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                log_id,
                shown_url,
                method,
                status,
                error,
                duration_ms,
                request_json,
                summary,
                http_status,
                now,
                _MASKED,
            ),
        )
        return log_id

    async def get_replay_log(self, log_id: str) -> Optional[dict]:
        """Get a replay log entry by ID."""
        rows = await self._db.execute_fetchall("SELECT * FROM scrape_replay_log WHERE id = ?", (log_id,))
        return _entry(rows[0]) if rows else None

    async def list_replay_logs(
        self,
        url: Optional[str] = None,
        status: Optional[str] = None,
        method: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[dict]:
        """List replay log entries, optionally filtered. *url* is an address as it was sent, or as the log shows it."""
        clauses: List[str] = []
        params: List[Any] = []
        if url:
            clauses.append("stands_for(url, ?)")
            params.append(without_credentials(url))
        if status:
            clauses.append("status = ?")
            params.append(status)
        if method:
            clauses.append("method = ?")
            params.append(method)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        rows = await self._db.execute_fetchall(
            f"SELECT * FROM scrape_replay_log {where} "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            params,
        )
        return [_entry(row) for row in rows]

    async def cleanup_expired(self, max_age_hours: int = 168) -> int:
        """Remove replay log entries older than max_age_hours (default 7 days)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        cursor = await self._db.execute(
            "DELETE FROM scrape_replay_log WHERE created_at < ?", (cutoff,)
        )
        deleted = cursor.rowcount
        if deleted:
            logger.info(f"Cleaned up {deleted} expired replay log entries")
        return deleted

    async def stats(self) -> dict:
        """Return aggregate stats for the replay log."""
        rows = await self._db.execute_fetchall(
            "SELECT status, COUNT(*) as count FROM scrape_replay_log GROUP BY status"
        )
        by_status = {row["status"]: row["count"] for row in rows}
        rows = await self._db.execute_fetchall(
            "SELECT method, COUNT(*) as count FROM scrape_replay_log GROUP BY method"
        )
        by_method = {row["method"]: row["count"] for row in rows}
        return {"total": sum(by_status.values()), "by_status": by_status, "by_method": by_method}
