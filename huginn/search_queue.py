"""One queue for the searches of all callers, so an engine never gets a burst.

An engine is asked for one search at a time, in the order the callers came, with
a pause after each. A question that was just asked is answered from memory, and
callers with the same question share one search. A caller that has waited too
long gets SearchBusyError with the time to try again.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Optional

from .config import SearchConfig
from .errors import HuginnRuntimeError

# A gap is up to this share longer than the setting, by chance.
_GAP_VARIATION = 0.5
_MAX_KEPT = 200


class SearchBusyError(HuginnRuntimeError):
    """No engine had a turn for this search in time."""

    def __init__(self, retry_after: float):
        self.retry_after = max(1, math.ceil(retry_after))
        super().__init__(f"Other searches are waiting for the search engines. Try again in {self.retry_after} seconds")


class EngineNotAskedError(HuginnRuntimeError):
    """The turn ended before the engine was asked, so the next one needs no pause."""


@dataclass(frozen=True)
class Question:
    """What makes two searches the same one. A proxy gives an answer of its own."""

    engine: str
    query: str
    params: tuple[tuple[str, str], ...] = ()
    proxy: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Answer:
    results: Sequence[Any]
    age: Optional[float] = None  # Seconds since the engine gave it. None for a new one.
    took: float = 0.0  # Seconds the engine needed, without the wait. 0 from memory.


@dataclass(frozen=True)
class _Kept:
    results: Sequence[Any]
    limit: int
    since: float

    def holds(self, limit: int) -> bool:
        """An answer shorter than its own limit was all there is."""
        return limit <= self.limit or len(self.results) < self.limit


@dataclass(eq=False)
class _Job:
    """One search, waiting or running, and how many callers want it."""

    question: Question
    limit: int
    started: asyncio.Future[None]
    task: Optional[asyncio.Task[Sequence[Any]]] = None
    callers: int = 0
    took: float = 0.0


@dataclass
class _Lane:
    """The turns of one engine. asyncio.Lock gives them out in the order of asking."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    jobs: set[_Job] = field(default_factory=set)
    free_at: float = 0.0


class SearchQueue:
    def __init__(self, pace: Optional[SearchConfig] = None):
        self.pace = pace or SearchConfig()
        self._lanes: dict[str, _Lane] = {}
        self._open: dict[Question, _Job] = {}
        self._kept: OrderedDict[Question, _Kept] = OrderedDict()

    def kept(self, question: Question, limit: int) -> Optional[Answer]:
        """The answer the engine gave a moment ago, when it holds enough results."""
        entry = self._kept.get(question)
        if entry is None or not entry.holds(limit):
            return None
        age = time.monotonic() - entry.since
        return Answer(entry.results, age) if age < self.pace.cache_seconds else None

    def shortest_wait(self, engine: str, *, without: Optional[_Job] = None) -> float:
        """Seconds before a new search can start at the earliest, once *without* has left."""
        lane = self._lane(engine)
        ahead = len(lane.jobs - {without})
        return max(0.0, lane.free_at - time.monotonic()) + ahead * self.pace.gap_seconds

    async def ask(
        self,
        question: Question,
        limit: int,
        search: Callable[[], Awaitable[Sequence[Any]]],
        *,
        wait_until: float,
    ) -> Answer:
        """The results of *search*, run when it is this engine's next turn.

        There can be more than *limit* of them, when another caller wanted more.
        *wait_until* (time.monotonic) limits the wait for the turn, not the search.
        """
        if kept := self.kept(question, limit):
            return kept
        job = self._open.get(question)
        if job is None or job.limit < limit:
            wait = self.shortest_wait(question.engine)
            if wait > 0 and time.monotonic() + wait > wait_until:
                raise SearchBusyError(wait)  # Waiting would only end the same way.
            job = self._begin(question, limit, search)
        return Answer(await self._results_of(job, wait_until), took=job.took)

    def _lane(self, engine: str) -> _Lane:
        return self._lanes.setdefault(engine, _Lane())

    def _begin(self, question: Question, limit: int, search: Callable[[], Awaitable[Sequence[Any]]]) -> _Job:
        job = _Job(question, limit, asyncio.get_running_loop().create_future())
        job.task = asyncio.create_task(self._run(job, search))
        job.task.add_done_callback(lambda task: self._close(job))
        self._open[question] = job
        self._lane(question.engine).jobs.add(job)
        return job

    async def _run(self, job: _Job, search: Callable[[], Awaitable[Sequence[Any]]]) -> Sequence[Any]:
        lane = self._lane(job.question.engine)
        async with lane.lock:
            while (wait := lane.free_at - time.monotonic()) > 0:
                await asyncio.sleep(wait)
            job.started.set_result(None)
            asked, began = True, time.monotonic()
            try:
                results = await search()
                job.took = time.monotonic() - began
            except EngineNotAskedError:
                asked = False
                raise
            finally:
                if asked:
                    gap = self.pace.gap_seconds * (1 + random.random() * _GAP_VARIATION)
                    lane.free_at = time.monotonic() + gap
        if results:
            self._keep(job, results)
        return results

    async def _results_of(self, job: _Job, wait_until: float) -> Sequence[Any]:
        job.callers += 1
        try:
            left = max(0.0, wait_until - time.monotonic())
            await asyncio.wait({job.started, job.task}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            if not (job.started.done() or job.task.done()):
                raise SearchBusyError(self.shortest_wait(job.question.engine, without=job))
            # Shielded, because another caller may want the same search.
            return await asyncio.shield(job.task)
        finally:
            job.callers -= 1
            if not job.callers and not job.task.done():
                job.task.cancel()
                self._close(job)  # At once, or the next caller would join a cancelled search.

    def _close(self, job: _Job) -> None:
        self._lane(job.question.engine).jobs.discard(job)
        if self._open.get(job.question) is job:
            del self._open[job.question]
        if job.task.done() and not job.task.cancelled():
            job.task.exception()  # Nobody may be left to look at it, and asyncio would complain.

    def _keep(self, job: _Job, results: Sequence[Any]) -> None:
        self._kept[job.question] = _Kept(results, job.limit, time.monotonic())
        self._kept.move_to_end(job.question)
        while len(self._kept) > _MAX_KEPT:
            self._kept.popitem(last=False)


SEARCH_QUEUE = SearchQueue()
