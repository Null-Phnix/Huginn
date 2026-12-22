"""
Huginn Job Store — SQLite-backed async job queue.

No Redis, no Supabase. Just SQLite + asyncio.
Stores job state, results, and metadata.
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

import aiosqlite

from .masking import without_secrets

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
    total INTEGER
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


def _stored_request(text: Optional[str]) -> Any:
    """What a row holds as its request. None for text that is no JSON, so that one row costs only itself."""
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


class JobStore:
    """Async SQLite job store."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def init(self):
        """Initialize database connection and schema."""
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._add_new_columns()
        await self._db.commit()
        logger.info(f"JobStore initialized: {self.db_path}")

    async def _add_new_columns(self):
        """Bring a database of an older version up to date. That version can still use it afterwards."""
        cursor = await self._db.execute("PRAGMA table_info(schedules)")
        known = {column["name"] for column in await cursor.fetchall()}
        for name in ("last_job_id", "last_error"):
            if name not in known:
                await self._db.execute(f"ALTER TABLE schedules ADD COLUMN {name} TEXT")

    async def close(self):
        """Close database connection."""
        if self._db:
            await self._db.close()
            self._db = None

    async def create_job(self, job_type: str, request: dict, ttl: int = 3600) -> str:
        """Create a new job and return its ID. The stored request only tells what was asked, so it holds no secrets."""
        job_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()
        await self._db.execute(
            "INSERT INTO jobs (id, type, status, request_json, created_at, updated_at, expires_at) "
            "VALUES (?, ?, 'pending', ?, ?, ?, ?)",
            (job_id, job_type, json.dumps(without_secrets(request)), now, now, expires)
        )
        await self._db.commit()
        logger.info(f"Created {job_type} job: {job_id}")
        return job_id

    async def get_job(self, job_id: str) -> Optional[dict]:
        """Get job details by ID."""
        cursor = await self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        row = await cursor.fetchone()
        if not row:
            return None
        return dict(row)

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
                sets.append(_KEEP_FROM)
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
        await self._db.commit()
        return cursor.rowcount > 0

    async def is_unfinished(self, job_id: str) -> bool:
        """Whether this job waits or runs. False for one that does not exist."""
        cursor = await self._db.execute(f"SELECT 1 FROM jobs WHERE id = ? AND {_UNFINISHED}", (job_id,))
        return await cursor.fetchone() is not None

    async def fail_interrupted_jobs(self) -> List[dict]:
        """End the jobs that ran when the service stopped, and return `id`, `request_json` and `created_at` of each.

        Only the service may call this, before it starts a job. Another process,
        such as the command line, opens the same database while those jobs run.
        """
        now = datetime.now(timezone.utc).isoformat()
        cursor = await self._db.execute(
            f"UPDATE jobs SET status = 'failed', error = ?, updated_at = ?, {_KEEP_FROM} "
            f"WHERE {_UNFINISHED} RETURNING id, request_json, created_at",
            (INTERRUPTED, now, now),
        )
        interrupted = [dict(row) for row in await cursor.fetchall()]
        await self._db.commit()
        if interrupted:
            logger.warning("%s jobs were interrupted when the service stopped", len(interrupted))
        return interrupted

    async def list_jobs(self, status: Optional[str] = None, limit: int = 50) -> List[dict]:
        """List jobs, optionally filtered by status."""
        if status:
            cursor = await self._db.execute(
                "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit)
            )
        else:
            cursor = await self._db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,)
            )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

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
        await self._db.commit()
        logger.info(f"Created schedule: {schedule_id} ({name})")
        return schedule_id

    async def get_schedule(self, schedule_id: str) -> Optional[dict]:
        """Get schedule by ID."""
        cursor = await self._db.execute(f"{_READ_SCHEDULES} WHERE schedules.id = ?", (schedule_id,))
        row = await cursor.fetchone()
        if not row:
            return None
        result = dict(row)
        result["request_json"] = _stored_request(result.get("request_json"))
        return result

    async def list_schedules(self) -> List[dict]:
        """List all schedules."""
        cursor = await self._db.execute(f"{_READ_SCHEDULES} ORDER BY schedules.created_at DESC")
        rows = await cursor.fetchall()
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
        await self._db.commit()

    async def take_turn(self, schedule_id: str, turn: str, next_run: Optional[datetime]) -> bool:
        """Move a schedule on from *turn*, its stored next run. False when it was paused, resumed or deleted since."""
        cursor = await self._db.execute(
            "UPDATE schedules SET next_run = ? WHERE id = ? AND next_run = ?",
            (next_run.isoformat() if next_run else None, schedule_id, turn),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a schedule."""
        cursor = await self._db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        await self._db.commit()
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
        await self._db.commit()
        if deleted:
            logger.info(f"Cleaned up {deleted} expired jobs")
        return deleted

    async def delete_job(self, job_id: str) -> bool:
        """Delete a job by ID."""
        cursor = await self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        await self._db.commit()
        return cursor.rowcount > 0
