"""Hand a long page to an agent in parts, or only the parts that fit a question.

Works on finished markdown, so a second call for the same page is served from
the cache. Positions are character offsets into the full markdown.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_WORD = re.compile(r"\w+")
_FENCE = re.compile(r"^(```|~~~)", re.MULTILINE)
_OUTLINE_MAX = 60
_PASSAGE_CHARS = 900
# Okapi BM25 with its usual constants.
_K1, _B = 1.5, 0.75
# Too common to say which passage answers a question.
_STOP_WORDS = frozenset(
    "a an and are as at be by can do does for from how i if in is it its of on or "
    "that the this to was what when where which who why will with you".split()
)


@dataclass(frozen=True)
class _Passage:
    start: int
    end: int
    heading: str


def _headings(markdown: str) -> list[tuple[int, int, str]]:
    """(offset, level, text) of each heading. A "#" line inside a code block is not one."""
    fences = [match.start() for match in _FENCE.finditer(markdown)]
    found = []
    for match in _HEADING.finditer(markdown):
        fences_before = sum(1 for fence in fences if fence < match.start())
        if fences_before % 2 == 0:
            found.append((match.start(), len(match[1]), match[2]))
    return found


def outline(markdown: str) -> list[dict[str, Any]]:
    """The page's headings with the offset to pass as start_char."""
    return [
        {"start_char": offset, "level": level, "heading": text}
        for offset, level, text in _headings(markdown)[:_OUTLINE_MAX]
    ]


def _part_end(markdown: str, start: int, max_chars: int) -> int:
    """End of a part: the last paragraph, line or word break that fits."""
    limit = start + max_chars
    if limit >= len(markdown):
        return len(markdown)
    for mark in ("\n\n", "\n", " "):
        cut = markdown.rfind(mark, start, limit)
        # A break in the first half would waste most of the space asked for.
        if cut > start + max_chars // 2:
            return cut + len(mark)
    return limit


def read_part(markdown: str, start: int, max_chars: int) -> tuple[str, dict[str, Any]]:
    """The part that begins at *start*, and where the next one begins."""
    start = min(start, len(markdown))
    end = _part_end(markdown, start, max_chars)
    info: dict[str, Any] = {
        "total_chars": len(markdown),
        "start_char": start,
        "end_char": end,
        "next_start_char": end if end < len(markdown) else None,
    }
    if start == 0 and end < len(markdown):
        info["outline"] = outline(markdown)
    return markdown[start:end], info


def _passages(markdown: str) -> list[_Passage]:
    """Split at headings, then into runs of whole paragraphs."""
    headings = _headings(markdown)
    bounds = [0, *(offset for offset, _, _ in headings), len(markdown)]
    titles = ["", *(text for _, _, text in headings)]
    passages = []
    for title, section_start, section_end in zip(titles, bounds, bounds[1:]):
        start = section_start
        while start < section_end:
            end = min(_part_end(markdown, start, _PASSAGE_CHARS), section_end)
            if markdown[start:end].strip():
                passages.append(_Passage(start, end, title))
            start = end
    return passages


def _words(text: str) -> list[str]:
    """Lower-case words, with a plural "s" removed so "task" finds "tasks"."""
    words = (word.lower() for word in _WORD.findall(text))
    return [
        word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word
        for word in words
    ]


def content_words(text: str) -> set[str]:
    """The words of a question that say what it is about."""
    return {word for word in _words(text) if word not in _STOP_WORDS}


def fair_share(words: set[str]) -> int:
    """How many of a question's words a search result must hold to be about it."""
    return min(len(words), max(2, math.ceil(len(words) / 3)))


def _scores(passages: list[_Passage], markdown: str, query: str) -> list[float]:
    terms = content_words(query)
    # A heading says what its passage is about, so its words count for each part.
    counts = [Counter(_words(f"{p.heading} {markdown[p.start:p.end]}")) for p in passages]
    sizes = [sum(count.values()) for count in counts]
    average = sum(sizes) / len(sizes)
    weights = {}
    for term in terms:
        holders = sum(1 for count in counts if term in count)
        weights[term] = math.log(1 + (len(counts) - holders + 0.5) / (holders + 0.5))
    return [
        sum(
            weight * count[term] * (_K1 + 1)
            / (count[term] + _K1 * (1 - _B + _B * size / average))
            for term, weight in weights.items()
            if count[term]
        )
        for count, size in zip(counts, sizes)
    ]


def read_relevant(markdown: str, query: str, max_chars: int) -> tuple[str, dict[str, Any]]:
    """The passages that fit *query* best, in page order, within *max_chars*.

    Words are matched, not meaning. When no word matches, the text is empty and
    the outline is given, so the caller can pick a part or ask in other words.
    """
    passages = _passages(markdown)
    scores = _scores(passages, markdown, query) if passages else []
    ranked = sorted(range(len(passages)), key=lambda index: -scores[index])
    chosen: list[int] = []
    room = max_chars
    for index in ranked:
        size = passages[index].end - passages[index].start
        if scores[index] <= 0:
            break
        if size <= room:
            chosen.append(index)
            room -= size
    pieces: list[str] = []
    ranges: list[dict[str, Any]] = []
    for index in sorted(chosen):
        passage = passages[index]
        if ranges and ranges[-1]["end_char"] == passage.start:
            ranges[-1]["end_char"] = passage.end
            pieces[-1] += markdown[passage.start : passage.end]
            continue
        ranges.append(
            {"start_char": passage.start, "end_char": passage.end, "heading": passage.heading}
        )
        pieces.append(markdown[passage.start : passage.end])
    info: dict[str, Any] = {"total_chars": len(markdown), "query": query, "passages": ranges}
    if not ranges:
        info["outline"] = outline(markdown)
    return "\n\n[...]\n\n".join(piece.strip() for piece in pieces), info
