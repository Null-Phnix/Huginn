"""Tell the parts of a page apart: its introduction, its info table, its reference lists.

Works on finished markdown, by shape. A page in another language, or a site that
names its sections in its own way, has the same shapes. Every place is a
character offset into the markdown.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import Enum
from functools import cached_property

from .words import split_words

# The address and the title of a link or an image, as they stand between "](" and ")".
# Pages hold addresses with spaces and with brackets in brackets, and those stay in the markdown.
TARGET = (
    r"(?=[a-zA-Z][\w+.-]*:|[/.#?])"
    r"(?:[^()\s]| (?![ \"])|\((?:[^()\s]|\([^()\s]*\))*\))*"
    r"(?:\s+\"(?:[^\"\\]|\\.)*\")?(?=\))"
)
_TARGET = re.compile(r"(?<=\]\()" + TARGET)
_AUTOLINK = re.compile(r"(?<=<)(?:https?://|mailto:)[^<>\s]*(?=>)")
# Stands for each character of an address. It is no letter and no space, so it makes
# no word, and a text is not cut there while there is a better place.
_BLANK = "\0"
_LINK = re.compile(r"\]\(\0")
_LINK_TEXT = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(\0")
_IMAGE_FIRST = re.compile(r"\s*\[?!\[")  # A caption, or a notice with its icon.
# Not the marks of an image without a text, of a link around it, or of empty bold text.
_CELL_TEXT = re.compile(r"[^\s!\[\]()*_\0]")
_WORD = re.compile(r"\w+")
_SENTENCE_END = re.compile(r"[.!?][)\"'*_\u201d\u2019]*(?:\s|\[|\Z)|[\u3002\uff01\uff1f]")

_ITEM = re.compile(r"[ \t]*(?:(?:[-*+]|\d{1,3}[.)]|(\[\d{1,3}\]))[ \t]+|(?=[\^\u2191]))")
_YEAR = re.compile(r"\b(?:1[5-9]|20)\d\d\b")
_TAG = re.compile(r"\s*\[[^\[\]]{1,20}\](?!\()")  # "[RFC9110]" before the source it stands for.
# What only a reference has, in any language: the arrow back to the text, or an identifier.
_BACK_ARROW = re.compile(r"[\^\u2191]")
_IDENTIFIER = re.compile(
    r"\b(?:ISBN|ISSN|OCLC|PMID|PMC|DOI|arXiv|Bibcode|JSTOR|S2CID|PubMed|CrossRef|Google Scholar)\b",
    re.IGNORECASE,
)
# Such a heading is a hint. Its section must still look like a list of references.
_REFERENCE_HEADINGS = frozenset(
    (
        "references|reference list|notes|notes and references|references and notes|footnotes|endnotes|"
        "citations|works cited|literature cited|bibliography|sources|further reading|external links|"
        "see also|related links|"
        "einzelnachweise|anmerkungen|literatur|quellen|weblinks|siehe auch|"
        "notes et références|références|bibliographie|liens externes|voir aussi|articles connexes|"
        "referencias|notas|bibliografía|enlaces externos|véase también|"
        "note|bibliografia|collegamenti esterni|voci correlate|"
        "referências|ligações externas|ver também|referenties|externe links|zie ook"
    ).split("|")
)

# Both count letters and digits only.
_PROSE_SIZE = 30  # A shorter paragraph is a caption, a date or a button.
_LONG_PROSE_SIZE = 160  # Navigation boxes hold short notes, and an article does not end in one.
_MOSTLY_LINKS = 0.8
_LIST_ITEMS = 2  # One link is a pointer in the text.
_CONTENTS_ITEMS = 4  # Fewer can share the names of headings by chance.
# Text that starts after more sections than this is no introduction.
_OPENING_SECTIONS = 6
_INFO_ROWS = 3


class Part(Enum):
    BODY = "body"
    LINKS = "links"  # Navigation, and lists of other pages.
    REFERENCES = "references"


@dataclass(frozen=True)
class Row:
    start: int
    end: int
    cells: int  # How many hold text.

    @property
    def tells(self) -> bool:
        """False for a caption, a heading inside the table, and a name without a value."""
        return self.cells > 1


@dataclass(frozen=True)
class Structure:
    parts: list[tuple[int, int, Part]]  # The whole page, in order.
    intro: tuple[int, int] | None
    info_rows: list[Row]

    def moved(self, place: Callable[[int], int]) -> Structure:
        """The same parts on another form of the page, where *place* gives each offset."""
        return Structure(
            [(place(start), place(end), part) for start, end, part in self.parts],
            (place(self.intro[0]), place(self.intro[1])) if self.intro else None,
            [Row(place(row.start), place(row.end), row.cells) for row in self.info_rows],
        )


def without_addresses(markdown: str) -> str:
    """The markdown with each link address and link title blanked. Offsets stay the same."""

    def blank(match: re.Match[str]) -> str:
        return _BLANK * len(match[0])

    return _AUTOLINK.sub(blank, _TARGET.sub(blank, markdown))


def _letters(text: str) -> int:
    return sum(map(len, _WORD.findall(text)))


@dataclass
class _Block:
    """Lines that belong together, with the blank lines after them."""

    page: str
    start: int
    end: int
    kind: str  # "heading", "text", "list" or "table"
    part: Part = Part.BODY

    @cached_property
    def text(self) -> str:
        return self.page[self.start : self.end]

    @cached_property
    def size(self) -> int:
        return _letters(self.text)

    @cached_property
    def link_share(self) -> float:
        linked = sum(_letters(text) for text in _LINK_TEXT.findall(self.text))
        return linked / self.size if self.size else 0.0

    @cached_property
    def items(self) -> list[str]:
        """The items of a list, each with the lines that continue it."""
        items: list[str] = []
        for line in self.text.splitlines():
            if _ITEM.match(line) or not items:
                items.append(line)
            else:
                items[-1] += "\n" + line
        return items

    @cached_property
    def is_sentence(self) -> bool:
        return (
            self.kind == "text"
            and self.link_share < _MOSTLY_LINKS
            and not _IMAGE_FIRST.match(self.text)
            and "|" not in self.text  # A row of a table that was taken apart.
            and bool(_SENTENCE_END.search(self.text))
        )

    @property
    def is_prose(self) -> bool:
        return self.size >= _PROSE_SIZE and self.is_sentence

    @property
    def is_long_prose(self) -> bool:
        return self.size >= _LONG_PROSE_SIZE and self.is_sentence


@dataclass
class _Section:
    level: int  # 0 before the first heading.
    name: str
    blocks: list[_Block]  # Its heading is the first.

    @cached_property
    def content(self) -> list[_Block]:
        """The blocks without the heading and an "edit" link below it."""
        return [
            block
            for block in self.blocks
            if block.kind != "heading"
            and not (block.kind == "text" and block.size < _PROSE_SIZE and block.link_share >= _MOSTLY_LINKS)
        ]


def _line_kind(line: str, previous: str, after_blank: bool) -> str:
    if line.lstrip(" \t").startswith("|"):
        return "table"
    if _ITEM.match(line):
        return "list"
    # A list item may go on in the next line, or in an indented paragraph.
    if previous == "list" and (not after_blank or line.startswith(("  ", "\t"))):
        return "list"
    return "text"


def _blocks(page: str, start: int, end: int) -> list[_Block]:
    """The blocks between two headings. A blank line ends a paragraph, but no list."""
    blocks: list[_Block] = []
    place, after_blank, previous = start, True, ""
    for line in page[start:end].splitlines(keepends=True):
        begin, place = place, place + len(line)
        if not line.strip():
            after_blank = True
            if blocks:
                blocks[-1].end = place
            continue
        kind = _line_kind(line, previous, after_blank)
        if kind == previous and (kind == "list" or not after_blank):
            blocks[-1].end = place
        else:
            blocks.append(_Block(page, begin, place, kind))
        previous, after_blank = kind, False
    return blocks


def _sections(page: str, headings: list[tuple[int, int, str]]) -> list[_Section]:
    bounds = [(0, 0, ""), *headings, (len(page), 0, "")]
    sections = []
    for (start, level, name), (end, _, _) in zip(bounds, bounds[1:]):
        body = (page.find("\n", start, end) + 1 or end) if level else start
        first = [_Block(page, start, body, "heading")] if level else []
        sections.append(_Section(level, name, first + _blocks(page, body, end)))
    return sections


# ---------------------------------------------------------------- lists to leave out


def _is_citation(item: str) -> bool:
    mark = _ITEM.match(item)
    text = item[mark.end() :] if mark else item
    numbered = bool(mark and mark[1])  # "[12] Author, title, 2019"
    return bool(_BACK_ARROW.match(text) or _IDENTIFIER.search(text) or (numbered and _YEAR.search(text)))


def _is_citation_list(block: _Block) -> bool:
    return block.kind == "list" and 2 * sum(map(_is_citation, block.items)) > len(block.items)


def _is_link_list(block: _Block) -> bool:
    return (
        block.kind == "list" and len(block.items) >= _LIST_ITEMS and block.link_share >= _MOSTLY_LINKS
    )


def _looks_like_references(section: _Section) -> bool:
    """True when a section with a telling name holds sources, and not advice under "Notes"."""
    pointing = other = 0
    for block in section.content:
        if block.kind == "table":
            is_source = [block.link_share >= _MOSTLY_LINKS]
        elif block.kind == "list":
            is_source = [_is_citation(i) or bool(_LINK.search(i) or _YEAR.search(i)) for i in block.items]
        else:
            is_source = [bool(_TAG.match(block.text) or _is_citation(block.text))] if block.is_prose else []
        pointing += sum(is_source)
        other += len(is_source) - sum(is_source)
    return pointing > other or not section.content


def _plain_name(heading: str) -> str:
    """A heading without its number, its links and the "edit" mark behind it."""
    name = re.sub(r"\[\W{0,3}edit\W{0,3}\]|\(\0*\)", "", heading.lower())
    name = re.sub(r"^[\W_]*(?:\d+(?:\.\d+)*[.)]?\s+)?", "", name)
    return name.strip("*_[]:. \t")


def _mark_references(sections: list[_Section]) -> None:
    inside = 0  # The level of the telling heading we are under. Smaller ones belong to it.
    for section in sections:
        named = bool(inside) and section.level > inside
        if not named:
            named = _plain_name(section.name) in _REFERENCE_HEADINGS
            inside = section.level if named else 0
        whole = named and _looks_like_references(section)
        for block in section.blocks:
            if whole or _is_citation_list(block):
                block.part = Part.REFERENCES


def _mark_links(blocks: list[_Block], names: Collection[str]) -> None:
    """Mark link lists above the first text and below the last, and lists of the page's headings."""
    body = [index for index, block in enumerate(blocks) if block.part is Part.BODY]
    first = next((index for index in body if blocks[index].is_prose or blocks[index].kind == "table"), len(blocks))
    last = max((index for index in body if blocks[index].is_long_prose), default=first)
    back = next(
        (index for index in range(last, len(blocks)) if blocks[index].part is Part.REFERENCES), len(blocks)
    )
    _mark_behind_sources(blocks[back:])
    front = [block for block in blocks[:back] if block.part is Part.BODY]
    menus = [block for block in blocks[:first] + blocks[last:back] if _is_link_list(block)]
    # On a page that is mostly link lists they are the content, so they stay.
    if 2 * sum(block.size for block in menus) > sum(block.size for block in front):
        menus = []
    for block in menus + [block for block in front if _lists_headings(block, names)]:
        block.part = Part.LINKS


def _mark_behind_sources(blocks: list[_Block]) -> None:
    """Link lists and tables of links after the sources are never the content, however long they are."""
    for block in blocks:
        if block.part is Part.BODY and block.kind in ("list", "table") and block.link_share >= _MOSTLY_LINKS:
            block.part = Part.LINKS


def _lists_headings(block: _Block, names: Collection[str]) -> bool:
    if block.kind != "list" or len(block.items) < _CONTENTS_ITEMS:
        return False
    return 2 * sum(_plain_name(item) in names for item in block.items) > len(block.items)


def _mark_lone_headings(sections: list[_Section]) -> None:
    """A heading and its "edit" link go with what is below them when all of that is left out."""
    for section in sections:
        content = section.content
        if content and all(block.part is not Part.BODY for block in content):
            for block in section.blocks:
                block.part = content[0].part


def _parts(blocks: list[_Block], length: int) -> list[tuple[int, int, Part]]:
    starts: list[tuple[int, Part]] = []
    for block in blocks:
        if not starts or starts[-1][1] is not block.part:
            starts.append((block.start if starts else 0, block.part))
    ends = [start for start, _ in starts[1:]] + [length]
    return [(start, end, part) for (start, part), end in zip(starts, ends)]


# ---------------------------------------------------------------- what stands first


def _rows(block: _Block) -> list[Row]:
    """The rows of a table. The line of dashes stays with the header above it."""
    rows: list[Row] = []
    place = block.start
    for line in block.text.splitlines(keepends=True):
        begin, place = place, place + len(line)
        is_ruler = len(rows) == 1 and not line.strip("|-: \t\r\n")
        if rows and (is_ruler or not line.strip()):
            rows[-1] = Row(rows[-1].start, place, rows[-1].cells)
        else:
            rows.append(Row(begin, place, sum(bool(_CELL_TEXT.search(cell)) for cell in line.split("|"))))
    return rows


def _info_rows(block: _Block) -> list[Row]:
    """The rows of a table that gives a name and a value in each row, or nothing."""
    rows = _rows(block)
    pairs = sum(row.cells == 2 for row in rows)
    wider = sum(row.cells > 2 for row in rows)
    return rows if len(rows) >= _INFO_ROWS and pairs >= 2 and 5 * wider <= len(rows) else []


def _opening(sections: list[_Section]) -> list[_Section]:
    """The sections that can hold the introduction: up to the first heading with a sentence below it."""
    first = [section for section in sections if any(block.part is Part.BODY for block in section.blocks)]
    first = first[:_OPENING_SECTIONS]
    for index, section in enumerate(first):
        if section.level and any(block.is_sentence for block in section.blocks):
            return first[: index + 1]
    return first


def _intro(opening: list[_Section], subject: set[str], info_rows: list[Row]) -> tuple[int, int] | None:
    """From the first paragraph about the page's subject to the end of its section."""
    first = _first_paragraph([block for section in opening for block in section.blocks], subject, info_rows)
    if not first:
        return None
    section = next(section for section in opening if any(block is first for block in section.blocks))
    end = first.end
    for block in section.blocks:
        if block.start > first.start:
            if block.kind == "table" or block.part is not Part.BODY:
                break
            end = block.end
    return first.start, end


def _first_paragraph(blocks: list[_Block], subject: set[str], info_rows: list[Row]) -> _Block | None:
    prose = [block for block in blocks if block.is_prose and block.part is Part.BODY]
    if info_rows:
        # Short lines above an info table are notices when there is text below it.
        above = [block for block in prose if block.start < info_rows[0].start]
        if not any(block.is_long_prose for block in above):
            prose = prose[len(above) :] or prose
    # A short notice may stand above the text that says what the page is about.
    about = (block for block in prose if block.is_long_prose or subject & set(split_words(block.text)))
    return next(about, prose[0] if prose else None)


def read_structure(page: str, headings: list[tuple[int, int, str]], subject: set[str]) -> Structure:
    """Find the parts of a page.

    *page* is the markdown after ``without_addresses``. *subject* holds words, in
    small letters, that tell what the page or the question is about.
    """
    sections = _sections(page, headings)
    blocks = [block for section in sections for block in section.blocks]
    _mark_references(sections)
    _mark_links(blocks, {_plain_name(section.name) for section in sections} - {""})
    _mark_lone_headings(sections)
    opening = _opening(sections)
    tables = (
        _info_rows(block)
        for section in opening
        for block in section.blocks
        if block.kind == "table" and block.part is Part.BODY
    )
    info_rows = next(filter(None, tables), [])
    intro = _intro(opening, subject, info_rows)
    return Structure(_parts(blocks, len(page)), intro, info_rows)
