"""Huginn Scheduler — cron-like recurring jobs.

Runs as a background asyncio task. Every 30 seconds it starts the jobs of the
schedules that are due, and deletes the jobs and the entries of the replay log
whose time is up.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from croniter import CroniterError, croniter

from .background import Background
from .errors import HuginnValueError
from .masking import GivenAddresses
from .web_address import own_words, own_words_and_place

logger = logging.getLogger(__name__)

# For each job type, the function that starts such a job and returns its ID.
_HANDLERS: Dict[str, Callable[[str, dict], Awaitable[str]]] = {}


def _calculate_next_run(cron: Optional[str], interval_seconds: Optional[int]) -> datetime:
    """The next time after now. Raises HuginnValueError when there is none."""
    now = datetime.now(timezone.utc)
    try:
        if cron:
            return croniter(cron, now).get_next(datetime)
        if interval_seconds and interval_seconds > 0:
            return now + timedelta(seconds=interval_seconds)
    except (CroniterError, OverflowError) as e:
        raise HuginnValueError("cron or interval_seconds gives no time to run at") from e
    raise HuginnValueError("Give a cron expression, or an interval_seconds above 0")


def _next_turn(schedule: Dict[str, Any]) -> Optional[datetime]:
    """When a schedule is due next, or None after its last turn: a cron can name a year."""
    try:
        return _calculate_next_run(schedule["cron"], schedule["interval_seconds"])
    except HuginnValueError:
        return None


class Scheduler:
    """Background scheduler that fires recurring jobs."""

    def __init__(self, job_store: Any, replay_log: Any = None):
        self.job_store = job_store
        self.replay_log = replay_log
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._webhooks = Background()
        self._unreadable: set[str] = set()  # The stored schedules that the log has named.

    # ─── Schedule CRUD ───────────────────────────────────────────────────────

    async def add_schedule(
        self,
        name: str,
        job_type: str,
        request: Dict[str, Any],
        cron: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        webhook_url: Optional[str] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        """Create a new schedule and return it as a dict. Raises HuginnValueError when it would never run."""
        schedule_id = str(uuid.uuid4())
        next_run = _calculate_next_run(cron, interval_seconds)

        await self.job_store.create_schedule(
            schedule_id=schedule_id,
            name=name,
            job_type=job_type,
            request={"request": request},  # Stored rows have always had it one level down.
            next_run=next_run if enabled else None,
            cron=cron,
            interval_seconds=interval_seconds,
            webhook_url=webhook_url,
        )
        logger.info(f"Schedule created: {schedule_id} ({name}), next_run={next_run if enabled else None}")
        return await self.get_schedule(schedule_id)

    async def get_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        """Get a schedule by ID."""
        row = await self.job_store.get_schedule(schedule_id)
        return self._readable(row) if row else None

    async def list_schedules(self) -> List[Dict[str, Any]]:
        """List all schedules that can be read."""
        rows = await self.job_store.list_schedules()
        return [schedule for schedule in map(self._readable, rows) if schedule]

    def _readable(self, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The schedule of a stored row. None for a row whose request cannot be read, which the log names once."""
        if isinstance(row["request_json"], dict) and "request" in row["request_json"]:
            return self._row_to_schedule(row)
        if row["id"] not in self._unreadable:
            self._unreadable.add(row["id"])
            logger.error("Schedule %s is stored with a request that cannot be read. It never runs. Delete it", row["id"])
        return None

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a schedule."""
        return await self.job_store.delete_schedule(schedule_id)

    async def pause_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        """Pause a schedule — clears next_run and sets enabled=False."""
        await self.job_store.update_schedule(schedule_id, enabled=False, next_run=None)
        return await self.get_schedule(schedule_id)

    async def resume_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        """Resume a paused schedule — recalculates next_run and sets enabled=True.

        Raises HuginnValueError when it would never run again.
        """
        schedule = await self.job_store.get_schedule(schedule_id)
        if not schedule:
            return None
        next_run = _calculate_next_run(
            schedule.get("cron"), schedule.get("interval_seconds")
        )
        await self.job_store.update_schedule(schedule_id, enabled=True, next_run=next_run)
        return await self.get_schedule(schedule_id)

    def _row_to_schedule(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Convert a DB row dict to a schedule dict with parsed datetimes."""
        def parse_dt(v):
            if not v:
                return None
            try:
                return datetime.fromisoformat(v) if isinstance(v, str) else v
            except (ValueError, TypeError):
                return None

        return {
            "id": row["id"],
            "name": row["name"],
            "job_type": row["job_type"],
            "request": row["request_json"]["request"],
            "cron": row.get("cron"),
            "interval_seconds": row.get("interval_seconds"),
            "webhook_url": row.get("webhook_url"),
            "enabled": bool(row.get("enabled", 1)),
            "created_at": parse_dt(row.get("created_at")),
            "last_run": parse_dt(row.get("last_run")),
            "next_run": parse_dt(row.get("next_run")),
            "last_job_id": row["last_job_id"],
            "last_error": row["last_error"] or row["job_error"],
        }

    # ─── Background loop ────────────────────────────────────────────────────

    def start(self, interval: int = 30) -> None:
        """Start the background scheduler loop."""
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._loop(interval))
            logger.info(f"Scheduler started (tick interval={interval}s)")

    async def stop(self) -> None:
        """Stop the background scheduler loop, and give the last webhooks time to arrive."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._webhooks.end()
        logger.info("Scheduler stopped")

    async def tick(self) -> List[str]:
        """Delete what is too old and fire the due schedules. Returns the IDs of the fired ones."""
        now = datetime.now(timezone.utc)
        for name, store in (("jobs", self.job_store), ("replay log entries", self.replay_log)):
            try:
                if store:
                    await store.cleanup_expired()
            except Exception as e:  # The schedules still have their turn.
                logger.error("Old %s were not deleted: %s", name, own_words_and_place(e))
        fired_ids = []

        for row in await self.job_store.list_schedules():
            try:
                schedule = self._readable(row)
                if not schedule or not schedule["enabled"] or not schedule["next_run"] or schedule["next_run"] > now:
                    continue
                if await self._fire_schedule(schedule, turn=row["next_run"]):
                    fired_ids.append(schedule["id"])
            except Exception as e:  # The other schedules still have their turn.
                logger.error("Schedule %s failed: %s", row["id"], own_words_and_place(e))
        return fired_ids

    async def _fire_schedule(self, schedule: Dict[str, Any], turn: str) -> bool:
        """Start the job of a due schedule. *turn* is its next run as the tick read it.

        False when it could not start, when its last job still runs, or when it
        was paused, resumed or deleted since the tick began.
        """
        schedule_id = schedule["id"]
        # Before the start, so that one that cannot start waits for its next turn too.
        if not await self.job_store.take_turn(schedule_id, turn, _next_turn(schedule)):
            return False
        last_job = schedule["last_job_id"]
        if last_job and await self.job_store.is_unfinished(last_job):
            logger.warning(f"Schedule {schedule_id} skips a turn, because its job {last_job} still runs")
            return False

        logger.info(f"Firing schedule {schedule_id} ({schedule['name']})")
        fired_at = datetime.now(timezone.utc)
        job_id = error = None
        try:
            job_id = await self._start_job(schedule["job_type"], schedule["request"])
        except Exception as e:
            given = GivenAddresses.of_request(schedule["request"], webhook=schedule["webhook_url"])
            logger.error("Error firing schedule %s: %s", schedule_id, given.hide_in_log(own_words_and_place(e)))
            error = own_words(e)
        await self.job_store.update_schedule(
            schedule_id, last_run=fired_at, last_job_id=job_id, last_error=error
        )
        if schedule["webhook_url"]:
            # Beside the tick, so that a slow receiver does not hold up the other schedules.
            self._webhooks.start(
                self._fire_webhook(schedule["webhook_url"], schedule, fired_at, job_id=job_id, error=error)
            )
        return error is None

    @staticmethod
    async def _start_job(job_type: str, request: Dict[str, Any]) -> str:
        handler = _HANDLERS.get(job_type)
        if handler is None:
            raise HuginnValueError("A schedule cannot start this type of job")
        return await handler(job_type, request)

    async def _fire_webhook(
        self,
        url: str,
        schedule: Dict[str, Any],
        fired_at: datetime,
        job_id: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        """Fire a webhook for a scheduled job."""
        try:
            from .webhook import send_webhook

            given = GivenAddresses.of_request(schedule["request"], webhook=url)
            payload = {
                "event": "schedule.fired",
                "schedule_id": schedule["id"],
                "schedule_name": given.hide(schedule["name"]),
                "job_type": schedule["job_type"],
                "job_id": job_id,
                "fired_at": fired_at.isoformat(),
                "request": given.hide_request(schedule["request"]),
            }
            if error:
                payload["error"] = given.hide_in_log(error)

            if await send_webhook(url, payload, timeout=10.0):
                logger.info("Schedule webhook fired")
            else:
                logger.warning("Schedule webhook delivery failed")
        except Exception as e:
            logger.warning("Schedule webhook failed: %s", type(e).__name__)

    async def _loop(self, interval: int) -> None:
        """Main scheduler loop."""
        while self._running:
            try:
                fired = await self.tick()
                if fired:
                    logger.info(f"Scheduler fired {len(fired)} schedule(s): {fired}")
            except Exception as e:
                logger.error("Scheduler tick error: %s", own_words_and_place(e))
            await asyncio.sleep(interval)
