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
from typing import Any
from urllib.parse import urlsplit

from .models import EvidenceSource, ScrapeResponse, SkippedSource

# Two pages of one site rarely disagree, so more of them is not a comparison.
MAX_PER_SITE = 2
CONCURRENCY = 4

Fetch = Callable[[str], Awaitable[ScrapeResponse]]


@dataclass(frozen=True)
class Candidate:
    url: str
    title: str = ""


def _site(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return url  # A broken address. Reading it fails, and says so.


def spread_over_sites(candidates: list[Candidate]) -> list[Candidate]:
    """Drop repeated addresses, and all but the first few results of each site."""
    seen: Counter[str] = Counter()
    kept = {}
    for candidate in candidates:
        site = _site(candidate.url)
        if candidate.url not in kept and seen[site] < MAX_PER_SITE:
            seen[site] += 1
            kept[candidate.url] = candidate
    return list(kept.values())


def _as_source(candidate: Candidate, response: ScrapeResponse) -> EvidenceSource | SkippedSource:
    if not response.success or response.data is None:
        return SkippedSource(url=candidate.url, reason=response.error or "The page gave no content")
    metadata: dict[str, Any] = response.data.metadata or {}
    if not response.data.markdown:
        return SkippedSource(url=candidate.url, reason="No passage on the page fits the question")
    reading = metadata.get("reading") or {}
    version = reading.get("page_version")
    return EvidenceSource(
        url=metadata.get("url") or candidate.url,
        title=metadata.get("title") or candidate.title,
        text=response.data.markdown,
        passages=reading.get("passages", []),
        page_version=version if isinstance(version, str) and version.strip() else None,
        cached=response.cached,
    )


async def _read(candidate: Candidate, fetch: Fetch) -> EvidenceSource | SkippedSource:
    try:
        return _as_source(candidate, await fetch(candidate.url))
    except Exception as exc:  # One bad page must not lose the others.
        return SkippedSource(url=candidate.url, reason=f"{type(exc).__name__}: {exc}")


async def gather(
    candidates: list[Candidate], fetch: Fetch, wanted: int
) -> tuple[list[EvidenceSource], list[SkippedSource]]:
    """Read candidates in order until *wanted* of them gave evidence.

    Pages are read in groups, so a later one is opened only to replace one that
    failed. The sources keep the order of the candidates.
    """
    sources: list[EvidenceSource] = []
    skipped: list[SkippedSource] = []
    waiting = list(candidates)
    while waiting and len(sources) < wanted:
        size = min(CONCURRENCY, wanted - len(sources))
        group, waiting = waiting[:size], waiting[size:]
        for result in await asyncio.gather(*(_read(candidate, fetch) for candidate in group)):
            if isinstance(result, EvidenceSource):
                sources.append(result)
            else:
                skipped.append(result)
    return sources, skipped
