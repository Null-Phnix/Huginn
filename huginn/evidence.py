"""Answer a question with quoted passages from several pages, and no model.

The caller is usually an agent that writes the answer itself. It needs the few
passages that matter, each with the address it came from, and a plain list of
the pages that could not be read.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from .models import EvidenceSource, ScrapeResponse, SkippedSource
from .question import is_named_in
from .web_address import shown, without_credentials

# Two pages of one site rarely disagree, so more of them is not a comparison.
MAX_PER_SITE = 2
CONCURRENCY = 4
# Seconds after which one more page is opened beside a slow one. Most pages take 2 to 5.
SLOW_AFTER = 8.0

# How long a page that timed out is left out of the pages a search found.
SLOW_PAGE_REST = 180.0

Fetch = Callable[[str], Awaitable[ScrapeResponse]]

# A page that timed out: when it may be tried again, and the milliseconds that were too few.
_too_slow: dict[str, tuple[float, int]] = {}
_left_running: set[asyncio.Task[Any]] = set()  # The event loop alone does not keep a task alive.


@dataclass(frozen=True)
class Candidate:
    url: str
    title: str = ""
    names: tuple[str, ...] = ()  # The page has to hold a word of one of these. Empty when any page will do.


def _page(url: str) -> str:
    """The address without its "#part", which only says where to look on the page."""
    return url.partition("#")[0]


def _site(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return url  # A broken address. Reading it fails, and says so.


def spread_over_sites(candidates: list[Candidate], per_site: int = MAX_PER_SITE) -> list[Candidate]:
    """Drop repeated pages, and all but the first few results of each site."""
    seen: Counter[str] = Counter()
    kept = {}
    for candidate in candidates:
        site = _site(candidate.url)
        if _page(candidate.url) not in kept and seen[site] < per_site:
            seen[site] += 1
            kept[_page(candidate.url)] = candidate
    return list(kept.values())


def _skip(candidate: Candidate, reason: str) -> SkippedSource:
    return SkippedSource(url=without_credentials(candidate.url), reason=reason)


def note_timeout(url: str, timeout_ms: int) -> None:
    """Remember for a while that the page did not load within *timeout_ms*."""
    now = time.monotonic()
    for page in [page for page, (until, _) in _too_slow.items() if until <= now]:
        del _too_slow[page]
    _too_slow[_page(url)] = (now + SLOW_PAGE_REST, timeout_ms)


def without_slow_pages(candidates: list[Candidate], timeout_ms: int) -> tuple[list[Candidate], list[SkippedSource]]:
    """The candidates to read, and those that just timed out and would get no more time now."""
    now, kept, skipped = time.monotonic(), [], []
    for candidate in candidates:
        until, too_few = _too_slow.get(_page(candidate.url), (0.0, 0))
        if until <= now or timeout_ms > too_few:
            kept.append(candidate)
        else:
            reason = f"It timed out a short while ago, so it is not tried again for {math.ceil(until - now)} seconds"
            skipped.append(_skip(candidate, reason))
    return kept, skipped


def _as_source(candidate: Candidate, response: ScrapeResponse) -> EvidenceSource | SkippedSource:
    if not response.success or response.data is None:
        return _skip(candidate, response.error or "The page gave no content")
    metadata: dict[str, Any] = response.data.metadata or {}
    reading = metadata.get("reading") or {}
    # Text with no list of passages was not chosen for the question.
    if not (response.data.markdown or "").strip() or not reading.get("passages"):
        return _skip(candidate, "No passage on the page fits the question")
    title = metadata.get("title") or candidate.title
    if not is_named_in(candidate.names, f"{title} {response.data.markdown}"):
        return _skip(candidate, f"Neither its title nor its passages name {' or '.join(candidate.names)}")
    version = reading.get("page_version")
    return EvidenceSource(
        url=metadata.get("url") or candidate.url,
        title=title,
        text=response.data.markdown,
        passages=reading["passages"],
        page_version=version if isinstance(version, str) and version.strip() else None,
        cached=response.cached,
    )


async def _read(candidate: Candidate, fetch: Fetch) -> EvidenceSource | SkippedSource:
    try:
        return _as_source(candidate, await fetch(candidate.url))
    except Exception as exc:  # One bad page must not lose the others.
        return _skip(candidate, type(exc).__name__)


def _repeats(source: EvidenceSource, kept: list[EvidenceSource], per_site: int) -> Optional[str]:
    """Why a page adds nothing to the ones already kept. Two addresses can lead to one page."""
    if any(_page(source.url) == _page(other.url) for other in kept):
        return f"It leads to {shown(source.url)}, which is already a source"
    if sum(_site(other.url) == _site(source.url) for other in kept) >= per_site:
        return f"There are already {per_site} sources from this site"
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
    readings: list[_Reading], wanted: int, per_site: Optional[int]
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
            skipped.append(_skip(reading.candidate, "Enough other pages had already been read"))
        elif per_site and (reason := _repeats(result, sources, per_site)):
            skipped.append(_skip(reading.candidate, reason))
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
    return [_skip(reading.candidate, reason) for reading in late]


async def gather(
    candidates: list[Candidate], fetch: Fetch, wanted: int, *, per_site: Optional[int] = None
) -> tuple[list[EvidenceSource], list[SkippedSource]]:
    """Read candidates in order until *wanted* of them gave evidence.

    A later page is opened only to replace one that failed, or to stand in for
    one that is slow. The first *wanted* to give evidence are taken, and they
    keep the order of the candidates. With *per_site*, a page that was reached
    before, or one more page of a site than that, is replaced too.
    """
    waiting = list(candidates)
    readings: list[_Reading] = []
    clock = asyncio.get_running_loop().time
    try:
        while True:
            sources, skipped = _choose(readings, wanted, per_site)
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
