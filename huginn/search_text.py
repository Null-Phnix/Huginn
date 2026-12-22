"""A question in the few words that a search engine needs.

An engine that distrusts a visitor can answer one word of a question: "How many
bones does an adult human have?" gave ten pages about the word "many".
"""

import re

# Words in quotation marks stay together.
_TOKEN = re.compile(r'[^\s"“]*(?:"[^"]*"|“[^”]*”)\S*|\S+')
_ASKING = frozenset("how what when where which who whom whose why".split())
_BEFORE_ASKING = frozenset("at by from in on to".split())
_ARTICLES = frozenset("a an the".split())
_SMALL = _ASKING | _ARTICLES | frozenset(
    "am are as at be been being by can could did do does doing done had has have having he her him his i in is it its "
    "may me might my of on our she should that their them there these they this those was we were will would you your".split()
)
# A question of another language can begin with "was" or "in", and does not go on with these.
_ENGLISH = frozenset("a an and are can could did do does had has have is many much of should the to was were would".split())
# They join two parts of a name: "Lord of the Rings", "Nobel Prize in Physics".
_JOINING = frozenset("a and for in of on the to".split())
_LEFT_AT_THE_END = frozenset("and by for from or to with".split())
_SHORT = 4
# With a smaller share of telling words than this, the small words were the question: "What is it like to be a bat?"
_LEAST_TELLING = 0.4


def _plain(token: str) -> str:
    """The token without the marks around it, and "what" for "what's"."""
    word = token.strip(".,;:!?()")
    base = re.sub(r"['’](?:s|re|d|ll|ve)$", "", word)
    return base if base.lower() in _ASKING else word


def _is_english_question(words: list[str]) -> bool:
    lowered = [word.lower() for word in words]
    first = 1 if lowered[0] in _BEFORE_ASKING else 0
    return lowered[first] in _ASKING and any(word in _ENGLISH for word in words[first + 1 :])


def _names(words: list[str]) -> set[int]:
    """The places of the words that are part of a name, with the small words inside it."""
    capital = [word[:1].isupper() for word in words]
    # The first word has a capital anyway, and "I" is one. A capital beside them makes them a name.
    names = {
        place
        for place, word in enumerate(words)
        if capital[place]
        and (place > 0 or capital[1])
        and (word != "I" or (place > 0 and capital[place - 1]))
    }
    for place in sorted(names):
        after = place + 1
        while after < len(words) and words[after] in _JOINING:
            after += 1
        if after in names:
            names.update(range(place, after))
    return names


def without_asking(question: str) -> str:
    """The words that carry an English question, as they were written and in their order.

    Names, numbers, quoted words and operators such as ``site:`` are kept. A short
    query comes back as it is, and so does one that may be of another language or
    that would lose most of what it says.
    """
    tokens = _TOKEN.findall(question)
    if len(tokens) <= _SHORT:
        return question
    words = [_plain(token) for token in tokens]
    if not _is_english_question(words):
        return question
    names = _names(words)
    kept = []
    for place, word in enumerate(words):
        before = words[place - 1].lower() if place else ""
        after = words[place + 1].lower() if place + 1 < len(words) else ""
        lowered = word.lower()
        small = lowered in _SMALL or (lowered in ("many", "much") and before == "how")
        # "The who" and "a will" are things, whatever else the word can be.
        thing = (before in _ARTICLES and lowered in _SMALL) or (lowered in _ARTICLES and after in _SMALL)
        if place in names or thing or not small:
            kept.append(place)
    while kept and words[kept[-1]] in _LEFT_AT_THE_END:
        kept.pop()
    telling = [place for place in kept if place in names or words[place].lower() not in _ARTICLES | _JOINING | _BEFORE_ASKING]
    said = [word for word in words if word.lower() not in _ARTICLES]
    if len(telling) < max(2, _LEAST_TELLING * len(said)):
        return question
    return " ".join(tokens[place] for place in kept).rstrip("?!., ")
