"""Hand a long page to an agent in parts, or only the parts that fit a question.

Works on finished markdown, so a second call for the same page is served from
the cache. Positions are character offsets into the full markdown.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, replace
from typing import Any

from .errors import HuginnValueError
from .link_text import LinkText
from .page_structure import Part, Row, Structure, read_structure, without_addresses
from .words import count_words, split_words

# The start of a line that opens or closes a code block, or is a heading.
_MARKED_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,}|#{1,6}(?=[ \t]))(.*)", re.MULTILINE)
_WORD = re.compile(r"\w+")
# A heading is repeated with every passage under it, so a huge one is cut.
_HEADING_CHARS = 200
_WORD_END = re.compile(r"\W")
# The past of a verb that ends in "e". Other verbs in "ed" stay as they are: cutting
# those too loses answers that tests/fixtures/passages holds.
_PAST_OF_E = re.compile(r"\w[aeiou][crsvz]ed$")
# Where a long text may be cut, best first. A PDF breaks its lines anywhere, so
# a sentence end is better than a line break, unless a list or table line follows.
_BREAKS = (
    re.compile(r"\n\n"),
    re.compile(r"\n(?=[ \t]*(?:[-*+|>]|\d+[.)][ \t]))"),
    # "[5]" may stand after it. Chinese and Japanese put no space after a sentence.
    re.compile(r"[.!?][)\"'\u201d\u2019]*(?:\[[^\[\]\s]{1,8}\])*\s|[\u3002\uff01\uff1f][\u300d\u300f\u201d\uff09]*"),
    re.compile(r"\n"),
    re.compile(r"\s"),
    _WORD_END,  # A cut inside a word would hide it from a question.
)
_OPENS_WITH_CODE = re.compile(r"\s*(?:#{1,6} [^\n]*\n\s*)?(?:`{3}|~{3})")
_OUTLINE_MAX = 60
_PASSAGE_CHARS = 350  # A few sentences, so that several fit next to the introduction.
_CUT_SMALLER = 8  # How many passages are cut again for the room that is left.
_WORTH_FILLING = 200  # A piece shorter than that rarely says something.
_TITLE_BREAK = re.compile(r"\s+[-\u2013\u2014|\u00b7]\s+")
_GAP = "\n\n[...]\n\n"
# The part of the size that the introduction may fill. The larger part is for the best
# passages and rows of the info table, so a long introduction takes nothing from them.
# What it leaves over is theirs too.
_INTRO_SHARE = 0.4
# For the rows that no word of the question names. A long table would take all that is left.
_OTHER_ROWS_SHARE = 0.2
# A row of a table, or an item of a list, that begins with a number: the year, the rank, the code.
_NUMBERED_ROW = re.compile(r"^[ \t]*(?:\|[ \t]*|[-*+][ \t]+)[*_]*(\d{2,})\b.*", re.MULTILINE)
_NUMBERED_ROW_CHARS = 600
# A number that begins more rows than this names none of them.
_NUMBERED_ROWS = 3
# A page without headings would be one long introduction.
_INTRO_CHARS = 4_000
# A question with one of these asks for the lists that are left out otherwise. The
# singular "source" is not one of them: a river has a source.
_SOURCE_WORDS = frozenset("sources references citations footnotes bibliography cite cites cited".split())
_SOURCE_PHRASES = re.compile(r"\b(?:further reading|external links?|see also)\b", re.IGNORECASE)
# Okapi BM25 with its usual constants.
_K1, _B = 1.5, 0.75
# Too common to say which passage answers a question.
_STOP_WORDS = frozenset(
    "a an and are as at be by can do does for from how i if in is it its of on or "
    "that the this to was what when where which who why will with you "
    # What is left of "what's" and "don't".
    "s t".split()
)
# They ask, and say nothing about the passage. Whether a search result fits is
# judged with content_words, which keeps them.
_ASKING_WORDS = frozenset("did had has have been were many much".split())


@dataclass(frozen=True)
class _Passage:
    start: int
    end: int
    heading: str
    section: int  # Where its section starts. Two sections can share a heading.
    part: Part = Part.BODY
    is_row: bool = False  # A row of the info table, which is never cut.

    @property
    def size(self) -> int:
        return self.end - self.start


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


def _passages(page: str, headings: list[tuple[int, int, str]], structure: Structure) -> list[_Passage]:
    """The page cut at each heading and at the borders of its parts. Some can be long."""
    sections = {0: "", **{offset: text for offset, _, text in headings}}
    parts = {start: part for start, _, part in structure.parts}
    bounds = sorted({*sections, *parts, len(page)})
    passages = []
    section, part = 0, Part.BODY
    for start, end in zip(bounds, bounds[1:]):
        section = start if start in sections else section
        part = parts.get(start, part)
        passages.append(_Passage(start, end, sections[section], section, part))
    return passages


def _without(passages: list[_Passage], taken: list[_Passage]) -> list[_Passage]:
    """What is left of the passages. Each taken one lies inside one of them, in page order."""
    left = []
    waiting = iter(taken)
    hole = next(waiting, None)
    for passage in passages:
        start = passage.start
        while hole and hole.start < passage.end:
            left.append(replace(passage, start=start, end=hole.start))
            start = hole.end
            hole = next(waiting, None)
        left.append(replace(passage, start=start))
    return [passage for passage in left if passage.start < passage.end]


def _cut(page: str, passage: _Passage, size: int) -> list[_Passage]:
    """The passage in pieces of at most *size*, without the blank ones. A row stays whole."""
    if passage.is_row:
        return [passage]
    pieces = []
    start = passage.start
    while start < passage.end:
        end = min(_part_end(page, start, size), passage.end)
        if end < passage.end:
            end = _row_edge(page, start, end)
        if page[start:end].strip("\0 \t\r\n"):
            pieces.append(replace(passage, start=start, end=end))
        start = end
    return pieces


def _row_edge(page: str, start: int, end: int) -> int:
    """The start of the table row that a cut at *end* would split, or *end*."""
    line = page.rfind("\n", start, end) + 1
    is_row = page[line or start : end].lstrip(" \t").startswith("|")
    return line if is_row and line > start else end


def _stem(word: str) -> str:
    """One name for "task" and "tasks", and for "score" and "scored"."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word[:-1] if _PAST_OF_E.search(word) else word


def _words(text: str) -> list[str]:
    return [_stem(word) for word in split_words(text)]


def content_words(text: str) -> set[str]:
    """The words of a question that say what it is about."""
    return {_stem(word) for word in split_words(text) if word not in _STOP_WORDS}


def _asked_words(query: str) -> set[str]:
    """The words to look for on a page: "did" and "many" only ask, unless there is nothing else."""
    words = content_words(query)
    return words - _ASKING_WORDS or words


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
    terms = _asked_words(query)
    # Only the words asked for are counted, so a long page does not fill the memory.
    counts, sizes = [], []
    for passage in passages:
        # A heading says what its passage is about, so its words count for each part.
        words = _words(f"{passage.heading} {_whole_words(markdown, passage)}")
        counts.append(count_words(terms, words))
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


class _Selection:
    """Passages whose text, with a gap mark between pieces, fits *max_chars*."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        self.passages: set[_Passage] = set()
        self.room = max_chars + len(_GAP)  # The first piece needs no gap before it.
        self._starts: set[int] = set()
        self._ends: set[int] = set()

    def add(self, passage: _Passage, keep: int = 0) -> bool:
        """Take the passage when it leaves at least *keep* characters of room. True when it is in."""
        if passage in self.passages:
            return True
        joins = (passage.start in self._ends) + (passage.end in self._starts)
        cost = passage.size + len(_GAP) * (1 - joins)
        if cost > self.room - keep:
            return False
        self.room -= cost
        self._starts.add(passage.start)
        self._ends.add(passage.end)
        self.passages.add(passage)
        return True


def _place(passage: _Passage) -> int:
    return passage.start


def _best_first(passages: list[_Passage], scores: list[float]) -> list[_Passage]:
    """The passages that hold a word of the question."""
    ranked = sorted(range(len(passages)), key=lambda index: -scores[index])
    return [passages[index] for index in ranked if scores[index] > 0]


def _first_sentences(page: str, start: int, end: int, size: int) -> int | None:
    """Where the whole paragraphs or sentences end that fit *size*, or None."""
    if end - start <= size:
        return end
    ends = [match.end() for kind in (_BREAKS[0], _BREAKS[2]) for match in kind.finditer(page, start, start + size)]
    return max(ends, default=None)


def _add_intro(selection: _Selection, page: str, passages: list[_Passage], intro: tuple[int, int]) -> None:
    """Take the start of the introduction, up to its share."""
    keep = int((selection.room - len(_GAP)) * (1 - _INTRO_SHARE))
    share = selection.room - keep - len(_GAP)
    start, end = intro
    size = min(_INTRO_CHARS, share)
    until = _first_sentences(page, start, end, size) or _part_end(page, start, size)
    selection.add(replace(_owner(passages, start), start=start, end=until), keep)


def _owner(passages: list[_Passage], place: int) -> _Passage:
    return next(passage for passage in passages if passage.start <= place < passage.end)


def _table_rows(passages: list[_Passage], rows: list[Row]) -> list[_Passage]:
    owner = _owner(passages, rows[0].start) if rows else None
    return [replace(owner, start=row.start, end=row.end, is_row=True) for row in rows]


def _with_what_follows(page: str, start: int, end: int) -> int:
    """The end of the row at *start* with the lines that belong to it.

    A year with three winners is a full row and two shorter ones, or an item with
    more items below it.
    """
    first = page[start:end]
    cells, indent = first.count("|"), len(first) - len(first.lstrip(" \t"))
    while end < len(page) and end - start <= _NUMBERED_ROW_CHARS:
        until = page.find("\n", end + 1)
        until = len(page) if until < 0 else until
        line = page[end + 1 : until]
        if first.lstrip().startswith("|"):
            texts = [cell.strip() for cell in line.split("|")[1:-1]]
            belongs = any(texts) and (not texts[0] or line.count("|") < cells)
        else:
            belongs = bool(line.strip()) and len(line) - len(line.lstrip(" \t")) > indent
        if not belongs:
            break
        end = until
    return end


def _numbered_rows(page: str, passages: list[_Passage], numbers: set[str]) -> list[_Passage]:
    """The rows that begin with a number of the question, whole. None when it begins too many."""
    rows = []
    for passage in passages if numbers else []:
        if passage.part is not Part.BODY:
            continue
        for match in _NUMBERED_ROW.finditer(page, passage.start, passage.end):
            if match[1] in numbers and (not rows or match.start() >= rows[-1].end):
                end = min(_with_what_follows(page, match.start(), match.end()), passage.end)
                rows.append(replace(passage, start=match.start(), end=end, is_row=True))
                if len(rows) > _NUMBERED_ROWS:
                    return []
    return [row for row in rows if row.size <= _NUMBERED_ROW_CHARS]


def _asks_for_sources(query: str) -> bool:
    return bool(_SOURCE_PHRASES.search(query) or _SOURCE_WORDS.intersection(_WORD.findall(query.lower())))


def _that_fit(page: str, passages: list[_Passage], query: str) -> list[_Passage]:
    """The passages that hold a word of the question, best first."""
    return _best_first(passages, _scores(passages, page, query)) if passages else []


def _candidates(page: str, passages: list[_Passage], query: str) -> list[_Passage]:
    """The passages that may answer, best first. Lists of links and of sources only when needed."""
    body = [passage for passage in passages if passage.part is Part.BODY]
    # Scored apart, so that a word is not taken for a common one because the sources repeat it.
    found = [] if _asks_for_sources(query) else _that_fit(page, body, query)
    return found or _that_fit(page, passages, query)


def _cut_smaller(page: str, passages: list[_Passage], selection: _Selection, query: str) -> list[_Passage]:
    """The first of the passages in pieces that fit the room left, best first.

    Cutting the whole page into pieces of a few characters would need far more
    memory than the page.
    """
    size = max(1, selection.room - len(_GAP))
    pieces = [piece for passage in passages[:_CUT_SMALLER] for piece in _cut(page, passage, size)]
    return _that_fit(page, pieces, query)


def _select(
    markdown: str, query: str, max_chars: int, title: str, linkless: LinkText | None = None
) -> list[_Passage]:
    """The passages to hand over, in page order. None when no word of the question is found.

    With *linkless*, they are places in its text.
    """
    page = without_addresses(markdown)
    headings = _headings(page)
    # The name of the site often follows the title, and each notice of the site has it.
    subject = split_words(f"{_TITLE_BREAK.split(title)[0]} {query}")
    structure = read_structure(page, headings, {word for word in subject if word not in _STOP_WORDS})
    if linkless:  # A menu is known by its links, so the parts are found before those go.
        page = without_addresses(linkless.text)
        headings = _headings(page)
        structure = structure.moved(linkless.place)
    parts = _passages(page, headings, structure)
    table = _table_rows(parts, structure.info_rows)
    rows = [passage for passage, row in zip(table, structure.info_rows) if row.tells]
    selection = _Selection(max_chars)
    if structure.intro:
        _add_intro(selection, page, parts, structure.intro)
    intro = set(selection.passages)
    # What the title says holds for each passage, so its words tell no passage from another.
    wanted = _asked_words(query) - content_words(title)
    free = _without(parts, sorted(intro.union(table), key=_place))
    numbered = _numbered_rows(page, free, {word for word in wanted if word.isdecimal()})
    rest = _without(free, numbered)
    pieces = [piece for passage in rest for piece in _cut(page, passage, _PASSAGE_CHARS)]
    found = _candidates(page, sorted(intro.union(rows, numbered, pieces), key=_place), query)
    if not found:
        return []
    for row in numbered:
        selection.add(row, selection.room // 2)
    found = [passage for passage in found if passage not in intro]
    _fill(selection, page, found, rows, _code_blocks(page, pieces), wanted, query)
    return sorted(selection.passages, key=_place)


def _code_blocks(page: str, passages: list[_Passage]) -> dict[int, _Passage]:
    """The passages that open with a code block, by where they start.

    A text says what a command is for, and the block below it holds hardly a word of the question.
    """
    return {
        passage.start: passage
        for passage in passages
        if passage.size <= _PASSAGE_CHARS and _OPENS_WITH_CODE.match(page, passage.start, passage.end)
    }


def _fill(
    selection: _Selection,
    page: str,
    found: list[_Passage],
    rows: list[_Passage],
    code: dict[int, _Passage],
    wanted: set[str],
    query: str,
) -> None:
    """Take the passages found, best first, and the rows that no word of the question names.

    Such a row can hold the answer: "Elevation" to "How tall is it?". It goes in after the
    passages with a wanted word, so it pushes none of them out. A code block goes in with
    the passage right before it.
    """
    room = selection.room - len(_GAP)
    found = [passage for passage in found if not passage.is_row or passage.size <= room]
    if found and found[0].size > room:
        found = _cut_smaller(page, found, selection, query)
    matching = [
        passage
        for passage in found
        if count_words(wanted, _words(f"{passage.heading} {page[passage.start : passage.end]}"))
    ]
    waiting = []
    for passage in matching:
        if not selection.add(passage):
            waiting.append(passage)
        elif passage.end in code:
            selection.add(code[passage.end])
    keep = max(0, int(selection.room - selection.max_chars * _OTHER_ROWS_SHARE))
    for row in rows:
        selection.add(row, keep)
    tried = set(matching)
    waiting += [passage for passage in found if passage not in tried and not selection.add(passage)]
    if waiting and selection.room >= _WORTH_FILLING:
        for passage in _cut_smaller(page, waiting, selection, query):
            selection.add(passage)
    for row in rows:
        selection.add(row)


def read_relevant(
    markdown: str, query: str, max_chars: int, title: str = "", linkless: LinkText | None = None
) -> tuple[str, dict[str, Any]]:
    """The introduction, the info table and the passages that fit *query* best, in page order.

    They fit in *max_chars* together. Words are matched, not meaning. When no word
    matches, the text is empty and the outline is given, so the caller can pick a
    part or ask in other words. Each range in ``passages`` is the exact place of its
    text on the page. *title* is the heading of the text before the first section.
    With *linkless*, made from the same markdown, its text is handed over instead,
    and the size and the ranges count that text.
    """
    if max_chars < 1:
        raise HuginnValueError("max_chars must be at least 1")
    page = linkless.text if linkless else markdown
    names = {offset: name for offset, _, name in _headings(page)}
    pieces: list[str] = []
    ranges: list[dict[str, Any]] = []
    last = None
    for passage in _select(markdown, query, max_chars, title, linkless):
        if last and passage.start != last.end:
            pieces.append(_GAP)
        pieces.append(page[passage.start : passage.end])
        if last and passage.start == last.end and passage.section == last.section:
            ranges[-1]["end_char"] = passage.end
        else:
            heading = names.get(passage.section) or title.strip()[:_HEADING_CHARS]
            ranges.append({"start_char": passage.start, "end_char": passage.end, "heading": heading})
        last = passage
    info: dict[str, Any] = {"total_chars": len(page), "query": query, "passages": ranges}
    if not ranges:
        info["outline"] = outline(page)
    return "".join(pieces), info
