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

# Forms that no ending explains, and words that are compared.
_IRREGULAR = {
    form: base
    for base, forms in {
        "begin": "began begun", "break": "broke broken", "build": "built", "buy": "bought", "deep": "deeper deepest",
        "die": "dead death died dying", "draw": "drew drawn", "eat": "ate eaten", "fall": "fell fallen",
        "far": "farther farthest further furthest", "fast": "faster fastest", "find": "found", "fly": "flew flown",
        "foot": "feet", "freeze": "froze frozen", "grow": "grew grown", "high": "higher highest height",
        "hold": "held", "large": "larger largest", "lead": "led", "leave": "left", "long": "longer longest length",
        "lose": "lost", "make": "made", "man": "men", "old": "older oldest", "pay": "paid", "person": "people",
        "sell": "sold sale", "shoot": "shot", "sing": "sang sung", "sink": "sank sunk", "small": "smaller smallest",
        "speak": "spoke spoken", "steal": "stole stolen", "swim": "swam swum", "tall": "taller tallest",
        "teach": "taught", "win": "won", "woman": "women", "write": "wrote written",
    }.items()
    for form in forms.split()
}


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


def stem(word: str) -> str:
    """One name for the forms of a word: "sank", "sinking" and "sinks" are "sink"."""
    word = word.lower()
    word = _IRREGULAR.get(word, word)
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    word = _IRREGULAR.get(word, word)
    for ending, shortest in (("ing", 6), ("ed", 5), ("ion", 7)):
        if len(word) >= shortest and word.endswith(ending):
            word = word.removesuffix(ending)
            if word[-1] == word[-2] and word[-1] not in "ls":  # "running", and not "falling".
                word = word[:-1]
            break
    if len(word) > 6 and word.endswith("y"):  # "discovery" and "discovered".
        word = word[:-1]
    return word.removesuffix("e") if len(word) > 3 else word


def stemmed_words(text: str) -> list[str]:
    return [stem(word) for word in split_words(text)]
