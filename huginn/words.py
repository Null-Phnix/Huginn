"""The words of a text, to compare a question with a page or with a search result.

Chinese, Japanese, Thai and a few other languages put no space between words, so a
whole sentence would count as one word. There, each two neighbouring characters
stand for a word.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection

# Thai, Lao, Burmese, Khmer, Japanese and Chinese. Without the dot between Japanese names.
_NO_SPACES = r"\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005-\u3007\u3040-\u30fa\u30fc-\u30ff\u3400-\u9fff\uf900-\ufaff"
_RUN = re.compile(rf"([{_NO_SPACES}]+)|[^\W{_NO_SPACES}]+")


def split_words(text: str) -> list[str]:
    """The words as they are written, in small letters and in their order."""
    words: list[str] = []
    for match in _RUN.finditer(text.lower()):
        run = match[0]
        if match[1]:
            words += [run[place : place + 2] for place in range(max(1, len(run) - 1))]
        else:
            words.append(run)
    return words


def count_words(wanted: Collection[str], words: list[str]) -> Counter[str]:
    """How often each wanted word is among *words*. Both come from split_words, stemmed in the same way."""
    found = Counter(word for word in words if word in wanted)
    for word in wanted:
        if len(word) == 1 and _RUN.fullmatch(word)[1]:  # A character asked for alone. On a page it stands in pairs.
            found[word] = sum(word in pair for pair in words)
    return +found
