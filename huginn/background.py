"""Tasks that run beside a request, and that a stop of the service lets end first."""

import asyncio
import logging
from typing import Coroutine, Set

logger = logging.getLogger(__name__)

SECONDS_TO_END = 5.0


class Background:
    def __init__(self):
        # asyncio itself keeps no task alive.
        self._tasks: Set[asyncio.Task] = set()

    def start(self, work: Coroutine) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def end(self) -> None:
        """Wait until all tasks are over, or the time for it is."""
        if not self._tasks:
            return
        _, late = await asyncio.wait(self._tasks, timeout=SECONDS_TO_END)
        if late:
            logger.warning("%s tasks still ran after %s seconds", len(late), SECONDS_TO_END)
