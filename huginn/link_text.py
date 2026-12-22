"""Take the links and images out of markdown and leave their text.

Every other character stays, so a quote from the result is a quote of the page.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from itertools import accumulate

from .page_structure import TARGET

# A run of marks is taken whole, so that a very long one is not tried again at each length.
_RUN = r"`{3,}(?!`)|~{3,}(?!~)"
_TOKEN = re.compile(
    r"^[ \t>]*(?:(?:[-*+]|\d{1,3}[.)])[ \t]+)?"  # A block of code can stand in a quote or a list.
    rf"(?P<fence>{_RUN})(?:(?<=~)[^\n]*|[^`\n]*)\n"
    r"|(?P<ticks>`+)"
    r"|\\."
    r"|<[a-zA-Z][\w+.-]*:[^<>\s]*>"
    r"|(?P<open>!?\[)"
    rf"|(?P<close>\](?:\({TARGET}\))?)",
    re.MULTILINE,
)
_FENCE_END = re.compile(rf"^[ \t>]*(?P<fence>{_RUN})[ \t]*$", re.MULTILINE)
_BLANK_LINE = re.compile(r"\n[ \t]*\n")


@dataclass(frozen=True)
class LinkText:
    text: str
    _starts: list[int]  # Where each piece that was taken out began, in page order.
    _ends: list[int]
    _taken: list[int]  # How many characters are gone before each piece, and in all.

    def place(self, offset: int) -> int:
        """Where a place in the markdown is in the text."""
        before = bisect_right(self._starts, offset)
        if before and offset < self._ends[before - 1]:
            return self._starts[before - 1] - self._taken[before - 1]
        return offset - self._taken[before]


class _Code:
    """Finds the end of code. Each lookup is a search in a list, so many open marks cost no time."""

    def __init__(self, markdown: str) -> None:
        self._length = len(markdown)
        self._blank_lines = [match.start() for match in _BLANK_LINE.finditer(markdown)]
        self._runs: dict[int, list[int]] = defaultdict(list)
        for match in re.finditer(r"`+", markdown):
            self._runs[len(match[0])].append(match.start())
        self._fences = [(match.start(), match.end(), match["fence"]) for match in _FENCE_END.finditer(markdown)]

    def end_of_block(self, start: int, fence: str) -> int:
        """A block that is never closed goes on to the end of the page."""
        for index in range(bisect_left(self._fences, (start,)), len(self._fences)):
            _, end, mark = self._fences[index]
            if mark.startswith(fence):
                return end
        return self._length

    def end_of_span(self, start: int, ticks: str) -> int:
        """The end of code in a line of text, or *start* when nothing closes it in its paragraph."""
        runs = self._runs[len(ticks)]
        following = bisect_left(runs, start)
        blank = bisect_left(self._blank_lines, start)
        limit = self._blank_lines[blank] if blank < len(self._blank_lines) else self._length
        return runs[following] + len(ticks) if following < len(runs) and runs[following] < limit else start


def _link_marks(markdown: str) -> list[tuple[int, int]]:
    """What stands around the text of each link and image, in page order. Code has none."""
    code = _Code(markdown)
    marks: list[tuple[int, int]] = []
    waiting: list[tuple[int, int]] = []  # Brackets that are still open. An image can stand in a link.
    place = 0
    while match := _TOKEN.search(markdown, place):
        place = match.end()
        if match["fence"]:
            place = code.end_of_block(place, match["fence"])
        elif match["ticks"]:
            place = code.end_of_span(place, match["ticks"])
        elif match["open"]:
            waiting.append(match.span())
        elif match["close"] and waiting:
            opened = waiting.pop()
            if match["close"] != "]":
                marks += [opened, match.span()]
    return sorted(marks)


def link_text(markdown: str) -> LinkText:
    """The markdown with the text of each link and image in its place: no address and no title."""
    marks = _link_marks(markdown)
    starts, ends = [start for start, _ in marks], [end for _, end in marks]
    pieces = [markdown[start:end] for start, end in zip([0, *ends], [*starts, len(markdown)])]
    taken = accumulate((end - start for start, end in marks), initial=0)
    return LinkText("".join(pieces), starts, ends, list(taken))
