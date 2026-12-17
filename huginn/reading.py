"""Hand a long page to an agent in parts, or only the parts that fit a question.

Works on finished markdown, so a second call for the same page is served from
the cache. Positions are character offsets into the full markdown.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any

from .errors import HuginnValueError

# The start of a line that opens or closes a code block, or is a heading.
_MARKED_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,}|#{1,6}(?=[ \t]))(.*)", re.MULTILINE)
_WORD = re.compile(r"\w+")
# A heading is repeated with every passage under it, so a huge one is cut.
_HEADING_CHARS = 200
_WORD_END = re.compile(r"\W")
# Where a long text may be cut, best first. A PDF breaks its lines anywhere, so
# a sentence end is better than a line break, unless a list or table line follows.
_BREAKS = (
    re.compile(r"\n\n"),
    re.compile(r"\n(?=[ \t]*(?:[-*+|>]|\d+[.)][ \t]))"),
    re.compile(r"[.!?][)\"'\u201d\u2019]*\s"),
    re.compile(r"\n"),
    re.compile(r"\s"),
    _WORD_END,  # A cut inside a word would hide it from a question.
)
_OUTLINE_MAX = 60
_PASSAGE_CHARS = 900
_CUT_SMALLER = 8  # How many passages are cut again for a budget below that.
_GAP = "\n\n[...]\n\n"
# Okapi BM25 with its usual constants.
_K1, _B = 1.5, 0.75
# Too common to say which passage answers a question.
_STOP_WORDS = frozenset(
    "a an and are as at be by can do does for from how i if in is it its of on or "
    "that the this to was what when where which who why will with you "
    # What is left of "what's" and "don't".
    "s t".split()
)


@dataclass(frozen=True)
class _Passage:
    start: int
    end: int
    heading: str
    section: int  # Where its section starts. Two sections can share a heading.


def page_version(markdown: str) -> str:
    """A short name for this exact text. Offsets are only good within one version."""
    return hashlib.sha256(markdown.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _headings(markdown: str) -> list[tuple[int, int, str]]:
    """(offset, level, text) of each heading. A "#" line inside a code block is not one."""
    found = []
    fence = ""  # What opened the code block we are in.
    for match in _MARKED_LINE.finditer(markdown):
        mark, rest = match[1], match[2].strip()
        if fence:
            # Only a run of the same character, at least as long and alone, closes it.
            if mark.startswith(fence) and not rest:
                fence = ""
        elif mark[0] == "#":
            if rest:
                found.append((match.start(), len(mark), rest[:_HEADING_CHARS]))
        elif mark[0] == "~" or "`" not in rest:
            fence = mark
    return found


def outline(markdown: str) -> list[dict[str, Any]]:
    """The page's headings with the offset to pass as start_char."""
    return [
        {"start_char": offset, "level": level, "heading": text}
        for offset, level, text in _headings(markdown)[:_OUTLINE_MAX]
    ]


def _part_end(markdown: str, start: int, max_chars: int) -> int:
    """End of a part: the last break of the best kind that fits."""
    limit = start + max_chars
    if limit >= len(markdown):
        return len(markdown)
    # A break in the first half would waste most of the space asked for.
    middle = start + max_chars // 2
    for kind in _BREAKS:
        ends = [match.end() for match in kind.finditer(markdown, middle, limit)]
        if ends:
            return ends[-1]
    if not _inside_word(markdown, limit):
        return limit
    # A short part is better than a cut inside a word.
    ends = [match.end() for match in _WORD_END.finditer(markdown, start, middle)]
    return ends[-1] if ends else limit


def _inside_word(text: str, place: int) -> bool:
    """True when a cut at *place* would leave a piece of a word on both sides."""
    return 0 < place < len(text) and bool(_WORD.match(text[place - 1]) and _WORD.match(text[place]))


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


def _passages(markdown: str, size: int) -> list[_Passage]:
    """Split at headings, then into runs of whole paragraphs of at most *size*."""
    headings = _headings(markdown)
    bounds = [0, *(offset for offset, _, _ in headings), len(markdown)]
    titles = ["", *(text for _, _, text in headings)]
    passages = []
    for title, section_start, section_end in zip(titles, bounds, bounds[1:]):
        passages += _cut(markdown, _Passage(section_start, section_end, title, section_start), size)
    return passages


def _cut(markdown: str, passage: _Passage, size: int) -> list[_Passage]:
    """The passage in pieces of at most *size*, without the blank ones."""
    pieces = []
    start = passage.start
    while start < passage.end:
        end = min(_part_end(markdown, start, size), passage.end)
        if markdown[start:end].strip():
            pieces.append(replace(passage, start=start, end=end))
        start = end
    return pieces


def _stem(word: str) -> str:
    """Remove a plural "s", so "task" finds "tasks"."""
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _words(text: str) -> list[str]:
    return [_stem(word) for word in _WORD.findall(text.lower())]


def content_words(text: str) -> set[str]:
    """The words of a question that say what it is about."""
    return {_stem(word) for word in _WORD.findall(text.lower()) if word not in _STOP_WORDS}


def fair_share(words: set[str]) -> int:
    """How many of a question's words a search result must hold to be about it."""
    return min(len(words), max(2, math.ceil(len(words) / 3)))


def _whole_words(markdown: str, passage: _Passage) -> str:
    """The text of a passage without a piece of a word that a cut left at its ends.

    The piece is no word of the page: "strawberry" does not hold "berry".
    """
    text = markdown[passage.start : passage.end]
    if _inside_word(markdown, passage.start):
        text = re.sub(r"^\w+", "", text)
    if _inside_word(markdown, passage.end):
        text = re.sub(r"\w+$", "", text)
    return text


def _scores(passages: list[_Passage], markdown: str, query: str) -> list[float]:
    terms = content_words(query)
    # Only the words asked for are counted, so a long page does not fill the memory.
    counts, sizes = [], []
    for passage in passages:
        # A heading says what its passage is about, so its words count for each part.
        words = _words(f"{passage.heading} {_whole_words(markdown, passage)}")
        counts.append(Counter(word for word in words if word in terms))
        sizes.append(len(words))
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


def _choose(passages: list[_Passage], scores: list[float], max_chars: int) -> list[_Passage]:
    """The best passages whose text, with a gap mark between pieces, fits *max_chars*."""
    starts: set[int] = set()
    ends: set[int] = set()
    chosen = []
    room = max_chars + len(_GAP)  # The first piece needs no gap before it.
    for index in sorted(range(len(passages)), key=lambda index: -scores[index]):
        if scores[index] <= 0:
            break
        passage = passages[index]
        joins = (passage.start in ends) + (passage.end in starts)
        cost = passage.end - passage.start + len(_GAP) * (1 - joins)
        if cost <= room:
            room -= cost
            starts.add(passage.start)
            ends.add(passage.end)
            chosen.append(passage)
    return sorted(chosen, key=lambda passage: passage.start)


def read_relevant(markdown: str, query: str, max_chars: int) -> tuple[str, dict[str, Any]]:
    """The passages that fit *query* best, in page order, within *max_chars*.

    Words are matched, not meaning. When no word matches, the text is empty and
    the outline is given, so the caller can pick a part or ask in other words.
    Each range in ``passages`` is the exact place of its text on the page.
    """
    if max_chars < 1:
        raise HuginnValueError("max_chars must be at least 1")
    passages = _passages(markdown, _PASSAGE_CHARS)
    scores = _scores(passages, markdown, query) if passages else []
    if max_chars < _PASSAGE_CHARS:
        # Only the best passages are cut to the budget. Cutting the whole page into
        # pieces of a few characters would need far more memory than the page.
        ranked = sorted(range(len(passages)), key=lambda index: -scores[index])
        best = [passages[index] for index in ranked[:_CUT_SMALLER] if scores[index] > 0]
        passages = [piece for passage in best for piece in _cut(markdown, passage, max_chars)]
        scores = _scores(passages, markdown, query) if passages else []
    pieces: list[str] = []
    ranges: list[dict[str, Any]] = []
    last = None
    for passage in _choose(passages, scores, max_chars):
        if last and passage.start != last.end:
            pieces.append(_GAP)
        pieces.append(markdown[passage.start : passage.end])
        if last and passage.start == last.end and passage.section == last.section:
            ranges[-1]["end_char"] = passage.end
        else:
            ranges.append(
                {"start_char": passage.start, "end_char": passage.end, "heading": passage.heading}
            )
        last = passage
    info: dict[str, Any] = {"total_chars": len(markdown), "query": query, "passages": ranges}
    if not ranges:
        info["outline"] = outline(markdown)
    return "".join(pieces), info
