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
from .security import hide_credentials

# Two pages of one site rarely disagree, so more of them is not a comparison.
MAX_PER_SITE = 2
CONCURRENCY = 4

Fetch = Callable[[str], Awaitable[ScrapeResponse]]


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
        result = SkippedSource(url=candidate.url, reason=f"{type(exc).__name__}: {exc}")
    if isinstance(result, SkippedSource):
        return SkippedSource(url=hide_credentials(result.url), reason=hide_credentials(result.reason))
    return result


def _repeats(source: EvidenceSource, kept: list[EvidenceSource]) -> Optional[str]:
    """Why a page adds nothing to the ones already kept. Two addresses can lead to one page."""
    if any(_page(source.url) == _page(other.url) for other in kept):
        return f"It leads to {source.url}, which is already a source"
    if sum(_site(other.url) == _site(source.url) for other in kept) >= MAX_PER_SITE:
        return f"There are already {MAX_PER_SITE} sources from this site"
    return None


async def gather(
    candidates: list[Candidate], fetch: Fetch, wanted: int, *, distinct: bool = False
) -> tuple[list[EvidenceSource], list[SkippedSource]]:
    """Read candidates in order until *wanted* of them gave evidence.

    Pages are read in groups, so a later one is opened only to replace one that
    failed. The sources keep the order of the candidates. With *distinct*, a page
    that was reached before, or one more page of a site, is replaced too.
    """
    sources: list[EvidenceSource] = []
    skipped: list[SkippedSource] = []
    waiting = list(candidates)
    while waiting and len(sources) < wanted:
        size = min(CONCURRENCY, wanted - len(sources))
        group, waiting = waiting[:size], waiting[size:]
        results = await asyncio.gather(*(_read(candidate, fetch) for candidate in group))
        for candidate, result in zip(group, results):
            if isinstance(result, SkippedSource):
                skipped.append(result)
            elif distinct and (reason := _repeats(result, sources)):
                skipped.append(SkippedSource(url=candidate.url, reason=reason))
            else:
                sources.append(result)
    return sources, skipped
