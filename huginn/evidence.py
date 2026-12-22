"""Answer a question with quoted passages from several pages, and no model.

The caller is usually an agent that writes the answer itself. It needs the few
passages that matter, each with the address it came from, and a plain list of
the pages that could not be read.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from .models import EvidenceSource, ScrapeResponse, SkippedSource
from .web_address import shown, without_credentials

# Two pages of one site rarely disagree, so more of them is not a comparison.
MAX_PER_SITE = 2
CONCURRENCY = 4
# Seconds after which one more page is opened beside a slow one. Most pages take 2 to 5.
SLOW_AFTER = 8.0

Fetch = Callable[[str], Awaitable[ScrapeResponse]]

_left_running: set[asyncio.Task[Any]] = set()  # The event loop alone does not keep a task alive.


@dataclass(frozen=True)
class Candidate:
    url: str
    title: str = ""


def _page(url: str) -> str:
    """The address without its "#part", which only says where to look on the page."""
    return url.partition("#")[0]


def _site(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return url  # A broken address. Reading it fails, and says so.


def spread_over_sites(candidates: list[Candidate]) -> list[Candidate]:
    """Drop repeated pages, and all but the first few results of each site."""
    seen: Counter[str] = Counter()
    kept = {}
    for candidate in candidates:
        site = _site(candidate.url)
        if _page(candidate.url) not in kept and seen[site] < MAX_PER_SITE:
            seen[site] += 1
            kept[_page(candidate.url)] = candidate
    return list(kept.values())


def _as_source(candidate: Candidate, response: ScrapeResponse) -> EvidenceSource | SkippedSource:
    if not response.success or response.data is None:
        return SkippedSource(url=candidate.url, reason=response.error or "The page gave no content")
    metadata: dict[str, Any] = response.data.metadata or {}
    reading = metadata.get("reading") or {}
    # Text with no list of passages was not chosen for the question.
    if not (response.data.markdown or "").strip() or not reading.get("passages"):
        return SkippedSource(url=candidate.url, reason="No passage on the page fits the question")
    version = reading.get("page_version")
    return EvidenceSource(
        url=metadata.get("url") or candidate.url,
        title=metadata.get("title") or candidate.title,
        text=response.data.markdown,
        passages=reading["passages"],
        page_version=version if isinstance(version, str) and version.strip() else None,
        cached=response.cached,
    )


async def _read(candidate: Candidate, fetch: Fetch) -> EvidenceSource | SkippedSource:
    try:
        result = _as_source(candidate, await fetch(candidate.url))
    except Exception as exc:  # One bad page must not lose the others.
        result = SkippedSource(url=candidate.url, reason=type(exc).__name__)
    if isinstance(result, SkippedSource):
        return SkippedSource(url=without_credentials(result.url), reason=result.reason)
    return result


def _repeats(source: EvidenceSource, kept: list[EvidenceSource]) -> Optional[str]:
    """Why a page adds nothing to the ones already kept. Two addresses can lead to one page."""
    if any(_page(source.url) == _page(other.url) for other in kept):
        return f"It leads to {shown(source.url)}, which is already a source"
    if sum(_site(other.url) == _site(source.url) for other in kept) >= MAX_PER_SITE:
        return f"There are already {MAX_PER_SITE} sources from this site"
    return None


@dataclass(frozen=True)
class _Reading:
    candidate: Candidate
    task: asyncio.Task[EvidenceSource | SkippedSource]
    slow_from: float

    @property
    def running(self) -> bool:
        return not self.task.done()


def _start(candidate: Candidate, fetch: Fetch) -> _Reading:
    slow_from = asyncio.get_running_loop().time() + SLOW_AFTER
    return _Reading(candidate, asyncio.create_task(_read(candidate, fetch)), slow_from)


def _choose(
    readings: list[_Reading], wanted: int, distinct: bool
) -> tuple[list[EvidenceSource], list[SkippedSource]]:
    """The first *wanted* sources among the pages read so far, and the pages that gave none."""
    sources: list[EvidenceSource] = []
    skipped: list[SkippedSource] = []
    for reading in readings:
        if reading.running:
            continue
        result = reading.task.result()
        if isinstance(result, SkippedSource):
            skipped.append(result)
        elif len(sources) == wanted:
            continue
        elif distinct and (reason := _repeats(result, sources)):
            skipped.append(SkippedSource(url=reading.candidate.url, reason=reason))
        else:
            sources.append(result)
    return sources, skipped


def _leave_running(readings: list[_Reading]) -> list[SkippedSource]:
    """Name the pages nobody waits for any more. They load to the end, so the next caller finds them in the cache."""
    late = [reading for reading in readings if reading.running]
    for reading in late:
        _left_running.add(reading.task)
        reading.task.add_done_callback(_left_running.discard)
    reason = "It was still loading when enough other pages had been read"
    return [SkippedSource(url=without_credentials(reading.candidate.url), reason=reason) for reading in late]


async def gather(
    candidates: list[Candidate], fetch: Fetch, wanted: int, *, distinct: bool = False
) -> tuple[list[EvidenceSource], list[SkippedSource]]:
    """Read candidates in order until *wanted* of them gave evidence.

    A later page is opened only to replace one that failed, or to stand in for
    one that is slow. The first *wanted* to give evidence are taken, and they
    keep the order of the candidates. With *distinct*, a page that was reached
    before, or one more page of a site, is replaced too.
    """
    waiting = list(candidates)
    readings: list[_Reading] = []
    clock = asyncio.get_running_loop().time
    try:
        while True:
            sources, skipped = _choose(readings, wanted, distinct)
            missing = wanted - len(sources)
            running = [reading for reading in readings if reading.running]
            on_time = [reading for reading in running if clock() < reading.slow_from]
            room = max(0, min(missing - len(on_time), CONCURRENCY - len(running)))
            started, waiting = [_start(candidate, fetch) for candidate in waiting[:room]], waiting[room:]
            readings += started
            running += started
            if not missing or not running:
                return sources, skipped + _leave_running(readings)
            # Looks again when the next page becomes slow, if there is one to open instead.
            on_time += started
            until = min((reading.slow_from for reading in on_time), default=None) if waiting else None
            await asyncio.wait(
                [reading.task for reading in running],
                timeout=None if until is None else max(0.0, until - clock()),
                return_when=asyncio.FIRST_COMPLETED,
            )
    except asyncio.CancelledError:
        for reading in readings:
            reading.task.cancel()
        raise
