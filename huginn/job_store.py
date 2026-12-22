"""
Huginn Job Store — SQLite-backed async job queue.

No Redis, no Supabase. Just SQLite + asyncio.
Stores job state, results, and metadata.
"""

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

import aiosqlite

from .database import open_database
from .masking import GivenAddresses, without_webhook

logger = logging.getLogger(__name__)

# A job in one of these states can still change. In any other state it is over.
_UNFINISHED = "status IN ('pending', 'running')"
# Keeps a job that ends at the given moment for as long as it was created to be kept.
_KEEP_FROM = (
    "expires_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', "
    "julianday(?) + julianday(expires_at) - julianday(created_at))"
)
# With `job_error`: why the job of the last run failed.
_READ_SCHEDULES = (
    "SELECT schedules.*, jobs.error AS job_error FROM schedules "
    "LEFT JOIN jobs ON jobs.id = schedules.last_job_id AND jobs.status = 'failed'"
)
_NEW_COLUMNS = (
    ("schedules", "last_job_id", "TEXT"),
    ("schedules", "last_error", "TEXT"),
    ("jobs", "masked", "INTEGER NOT NULL DEFAULT 0"),
)
# In place of a request that is no JSON object. It could hold a secret at any place.
_UNREADABLE = {"unreadable": "This request was stored by an older version and could not be read"}
_NOT_CONVERTED = "This job is of an older version and not converted yet. The next start of huginn serve does it"
_DROPPED = "The result was dropped at the update of Huginn, because it could hold secrets of the address. Start the job again"
# A longer result of an older version that holds a secret is dropped: to take it apart needs many times its size in memory.
_LONGEST_TO_CONVERT = 20_000_000
INTERRUPTED = "Interrupted: the service stopped while this job ran. Start it again."

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,        -- "sweep" or "extract"
    status TEXT NOT NULL DEFAULT 'pending',
    request_json TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT,
    completed INTEGER DEFAULT 0,
    total INTEGER,
    masked INTEGER NOT NULL DEFAULT 0 -- 1 when no secret is left in the row, but for the webhook of a job that is not over.
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_expires ON jobs(expires_at);

CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    job_type TEXT NOT NULL,
    cron TEXT,
    interval_seconds INTEGER,
    request_json TEXT NOT NULL,
    webhook_url TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_run TEXT,
    next_run TEXT,
    last_job_id TEXT,          -- The job of the last run, or null when none could start.
    last_error TEXT            -- Then why.
);

CREATE INDEX IF NOT EXISTS idx_schedules_enabled ON schedules(enabled);
"""


def _stored_request(text: Any) -> Optional[dict]:
    """What a row holds as its request. None for anything but a JSON object, so that one row costs only itself."""
    try:
        request = json.loads(text) if text else None
    except (ValueError, RecursionError):
        return None
    return request if isinstance(request, dict) else None


def _with_site_of_webhook(request_json: Any) -> str:
    """A stored request with only the site of its webhook."""
    request = _stored_request(request_json)
    return json.dumps(_UNREADABLE if request is None else without_webhook(request))


def _shown(row: aiosqlite.Row) -> dict:
    """A job as a caller may see it. The webhook is named by its site only, also while the whole address is still needed."""
    job = dict(row)
    if not job.pop("masked"):
        return {**job, "request_json": json.dumps({"unreadable": _NOT_CONVERTED}), "result_json": None, "error": _NOT_CONVERTED}
    return {**job, "request_json": _with_site_of_webhook(job["request_json"])}


def _old_result(given: GivenAddresses, result: Any) -> Optional[str]:
    """The result of an older version without the secrets of its request. None for one that cannot be kept."""
    if not isinstance(result, str):
        return None
    if given.hide_in_log(result) == result:
        return result
    if len(result) > _LONGEST_TO_CONVERT:
        return None
    try:
        return json.dumps(given.hide_result(json.loads(result)))
    except (ValueError, RecursionError):
        return None


class JobStore:
    """Async SQLite job store."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def init(self):
        """Open the database. The server calls cleanup_expired() and convert_old_jobs() after it, and nobody else does."""
        self._db = await open_database(self.db_path, SCHEMA, _NEW_COLUMNS)
        await self._db.create_function("with_site_of_webhook", 1, _with_site_of_webhook)
        logger.info(f"JobStore initialized: {self.db_path}")

    async def convert_old_jobs(self) -> None:
        """Take the secrets out of the jobs that an older version stored.

        One at a time, so that a start that is cut off goes on from there at the next one.
        """
        old = await self._db.execute_fetchall("SELECT rowid FROM jobs WHERE masked = 0")
        for (rowid,) in old:
            [job] = await self._db.execute_fetchall(
                f"SELECT id, request_json, result_json, error, status, {_UNFINISHED} AS goes_on FROM jobs WHERE rowid = ?", (rowid,)
            )
            await self._db.execute(
                "UPDATE jobs SET request_json = ?, result_json = ?, error = ?, status = ?, masked = 1 WHERE rowid = ?",
                (*self._converted(dict(job)), rowid),
            )
        if not old:
            return
        logger.info("Looked for secrets in %s stored jobs and took them out", len(old))
        try:
            await self._db.execute("VACUUM")  # An older version leaves what it deletes or changes in the free parts of the file.
        except sqlite3.OperationalError as exc:  # Such as a disk that has no room for a copy.
            logger.warning("The free parts of the database can still hold secrets of old jobs (%s)", exc.sqlite_errorname)

    @staticmethod
    def _converted(job: dict) -> tuple:
        """Request, result, error and status of an old job, as they are stored now."""
        request, result, error, status = _stored_request(job["request_json"]), job["result_json"], job["error"], job["status"]
        given = GivenAddresses.of_request(request)
        if request is not None:
            request = given.hide_request(request, keep_webhook=bool(job["goes_on"]))
            result, error = result and _old_result(given, result), error and given.hide_in_log(str(error))
        else:
            logger.warning("The request of job %s cannot be read, so it is not kept and no webhook in it is told", job["id"])
            result, error = None, error and _DROPPED  # Nobody can say which secrets they hold.
        if job["result_json"] and not result:
            status, error = "failed", _DROPPED
        return json.dumps(_UNREADABLE if request is None else request), result, error, status

    async def close(self):
        """Close database connection."""
        if self._db:
            await self._db.close()
            self._db = None

    async def create_job(self, job_type: str, request: dict, ttl: int = 3600) -> str:
        """Create a new job and return its ID. The stored request only tells what was asked, so it holds no secrets.

        Its webhook is the one address that is still needed. It stays whole until the job is over.
        """
        job_id = str(uuid.uuid4())
        request = GivenAddresses.of_request(request).hide_request(request, keep_webhook=True)
        now = datetime.now(timezone.utc).isoformat()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()
        await self._db.execute(
            "INSERT INTO jobs (id, type, status, request_json, created_at, updated_at, expires_at, masked) "
            "VALUES (?, ?, 'pending', ?, ?, ?, ?, 1)",
            (job_id, job_type, json.dumps(request), now, now, expires)
        )
        logger.info(f"Created {job_type} job: {job_id}")
        return job_id

    async def get_job(self, job_id: str) -> Optional[dict]:
        """Get job details by ID."""
        rows = await self._db.execute_fetchall("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return _shown(rows[0]) if rows else None

    async def update_job(
        self,
        job_id: str,
        status: Optional[str] = None,
        job_result: Optional[Any] = None,
        error: Optional[str] = None,
        completed: Optional[int] = None,
        total: Optional[int] = None,
    ) -> bool:
        """Update an unfinished job. False when there is none: a job that is over stays as it ended.

        A job that ends is kept from then on for the time it was created with.
        """
        sets = ["updated_at = ?"]
        now = datetime.now(timezone.utc).isoformat()
        params: List[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
            if status not in ("pending", "running"):
                sets += ["request_json = with_site_of_webhook(request_json)", _KEEP_FROM]
                params.append(now)
        if job_result is not None:
            sets.append("result_json = ?")
            params.append(json.dumps(job_result))
        if error is not None:
            sets.append("error = ?")
            params.append(error)
        if completed is not None:
            sets.append("completed = ?")
            params.append(completed)
        if total is not None:
            sets.append("total = ?")
            params.append(total)
        params.append(job_id)
        cursor = await self._db.execute(
            f"UPDATE jobs SET {', '.join(sets)} WHERE id = ? AND {_UNFINISHED}", params
        )
        return cursor.rowcount > 0

    async def is_unfinished(self, job_id: str) -> bool:
        """Whether this job waits or runs. False for one that does not exist."""
        return bool(await self._db.execute_fetchall(f"SELECT 1 FROM jobs WHERE id = ? AND {_UNFINISHED}", (job_id,)))

    async def fail_interrupted_jobs(self) -> List[dict]:
        """End the jobs that ran when the service stopped, and return `id`, `webhook_url` and `created_at` of each.

        Only the service may call this, before it starts a job. Another process,
        such as the command line, opens the same database while those jobs run.
        """
        now = datetime.now(timezone.utc).isoformat()
        rows = await self._db.execute_fetchall(f"SELECT id, request_json, created_at FROM jobs WHERE {_UNFINISHED}")
        interrupted = [
            {"id": row["id"], "created_at": row["created_at"], "webhook_url": (_stored_request(row["request_json"]) or {}).get("webhook_url")}
            for row in rows
        ]
        await self._db.execute(
            f"UPDATE jobs SET status = 'failed', error = ?, updated_at = ?, {_KEEP_FROM}, "
            f"request_json = with_site_of_webhook(request_json) WHERE {_UNFINISHED}",
            (INTERRUPTED, now, now),
        )
        if interrupted:
            logger.warning("%s jobs were interrupted when the service stopped", len(interrupted))
        return interrupted

    async def list_jobs(self, status: Optional[str] = None, limit: int = 50) -> List[dict]:
        """List jobs, optionally filtered by status."""
        if status:
            rows = await self._db.execute_fetchall(
                "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit)
            )
        else:
            rows = await self._db.execute_fetchall(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,)
            )
        return [_shown(row) for row in rows]

    # ─── Schedules ───────────────────────────────────────────────────────────────

    async def create_schedule(self, schedule_id: str, name: str, job_type: str,
                              request: dict, next_run: Optional[datetime],
                              cron: Optional[str] = None,
                              interval_seconds: Optional[int] = None,
                              webhook_url: Optional[str] = None) -> str:
        """Create a new schedule and return its ID. One without a next run is paused."""
        now = datetime.now(timezone.utc).isoformat()
        await self._db.execute(
            "INSERT INTO schedules (id, name, job_type, request_json, cron, interval_seconds, "
            "webhook_url, enabled, created_at, next_run) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (schedule_id, name, job_type, json.dumps(request), cron, interval_seconds,
             webhook_url, int(next_run is not None), now, next_run.isoformat() if next_run else None)
        )
        logger.info(f"Created schedule: {schedule_id} ({name})")
        return schedule_id

    async def get_schedule(self, schedule_id: str) -> Optional[dict]:
        """Get schedule by ID."""
        rows = await self._db.execute_fetchall(f"{_READ_SCHEDULES} WHERE schedules.id = ?", (schedule_id,))
        if not rows:
            return None
        result = dict(rows[0])
        result["request_json"] = _stored_request(result.get("request_json"))
        return result

    async def list_schedules(self) -> List[dict]:
        """List all schedules."""
        rows = await self._db.execute_fetchall(f"{_READ_SCHEDULES} ORDER BY schedules.created_at DESC")
        results = []
        for row in rows:
            result = dict(row)
            result["request_json"] = _stored_request(result.get("request_json"))
            results.append(result)
        return results

    async def update_schedule(self, schedule_id: str, **kwargs) -> None:
        """Update schedule fields."""
        if not kwargs:
            return
        sets = []
        params = []
        for key, value in kwargs.items():
            col = key
            if key == "request":
                col = "request_json"
                value = json.dumps(value) if value is not None else None
            elif key in ("last_run", "next_run") and value is not None:
                value = value.isoformat() if hasattr(value, "isoformat") else value
            elif key == "enabled":
                value = 1 if value else 0
            sets.append(f"{col} = ?")
            params.append(value)
        params.append(schedule_id)
        await self._db.execute(
            f"UPDATE schedules SET {', '.join(sets)} WHERE id = ?", params
        )

    async def take_turn(self, schedule_id: str, turn: str, next_run: Optional[datetime]) -> bool:
        """Move a schedule on from *turn*, its stored next run. False when it was paused, resumed or deleted since."""
        cursor = await self._db.execute(
            "UPDATE schedules SET next_run = ? WHERE id = ? AND next_run = ?",
            (next_run.isoformat() if next_run else None, schedule_id, turn),
        )
        return cursor.rowcount > 0

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a schedule."""
        cursor = await self._db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        return cursor.rowcount > 0

    async def cleanup_expired(self):
        """Remove expired jobs. One that still runs is kept, and so is one that says why the last run of a schedule failed."""
        now = datetime.now(timezone.utc).isoformat()
        cursor = await self._db.execute(
            f"DELETE FROM jobs WHERE expires_at < ? AND NOT {_UNFINISHED} AND NOT "
            "(status = 'failed' AND id IN (SELECT last_job_id FROM schedules WHERE last_job_id IS NOT NULL))",
            (now,),
        )
        deleted = cursor.rowcount
        if deleted:
            logger.info(f"Cleaned up {deleted} expired jobs")
        return deleted

    async def delete_job(self, job_id: str) -> bool:
        """Delete a job by ID."""
        cursor = await self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return cursor.rowcount > 0
