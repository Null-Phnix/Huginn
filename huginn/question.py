"""What a question is about: the words worth searching for, and who would know.

Plain word lists and no model. The official sources need this, because each one
answers any words with something, and Wikipedia wants a page to hold all of them.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from .reading import content_words

# Words that ask, and do not say what about. reading.py holds the smallest ones.
_ASKING = frozenset(
    "about after all also am any anyone because been before being between both but came come comes could "
    "did does doing done during each else ever exactly far gave get gets give given go goes going gone got had happen happened happens has "
    "have having he her him his into its just kind let long many may me might more most much must my need no not "
    "now often our out over please she should so some somebody someone something sort such take takes tell than "
    "their them then there these they thing things those too took under until us use used uses using "
    "very want we went were while whom whose would yes yet your".split()
)
# What was done with a thing. The page about the thing says when and by whom, and
# with "built" in the search, "Eiffel Tower" is the fourth page and not the first.
_DONE = frozenset(
    "born built closed completed constructed created designed die died established founded headquartered located made "
    "opened published released signed situated".split()
)
# The words of a question in another language that do not say what it is about: the small
# ones, the ones that ask, and what was done with a thing. They also tell the language.
_SMALL_WORDS = {
    language: frozenset(words.split())
    for language, words in {
        "de": "ab aber alle als am an auf aus bei bis da damit das dass dem den denn der des die diese dieser dieses doch du "
        "durch ein eine einem einen einer eines er es für gab ging gibt habe haben hat hatte hatten ich ihr ihre im in ist ja "
        "kann können kein keine man mehr mein mit nach nicht noch nur ob oder ohne sehr sein seine seit sich sie sind so "
        "soll über um und uns unter vom von vor wann war waren warum was weil welche welchem welchen welcher welches wenn wer "
        "werden wem wen wessen wie wieso wird wo woher wohin wofür womit wurde wurden zu zum zur zwischen "
        "alt breit fertiggestellt gebaut geboren gegründet gemacht geschrieben gestorben groß hoch lang lange schwer starb tief viel viele weit",
        "fr": "a à ai alors après au aux avant avec c ce ces cet cette combien comment d dans de depuis des deux donc du elle elles en "
        "entre es est et eté été était étaient être eu fait faut il ils j je l la là le les leur lui m mais me même moi n ne nous on ont "
        "ou où par pas pendant peut plus pour pourquoi qu quand que quel quelle quelles quels qui quoi s sa sans se ses si son sont sous "
        "sur t tu un une vers vous y "
        "a-t-elle a-t-il a-t-on est-ce est-elle est-il an ans année années construit construite date écrit écrite fondé fondée grand grande haut haute jour long longue mesure mort morte né née peint",
        "es": "a al antes aún como cómo con cuál cuáles cuando cuándo cuánta cuántas cuánto cuántos de del desde donde dónde dos e el "
        "él ella ellos en entre era eran es esa ese eso esta está este esto fue fueron ha hace hacia han hasta hay la las le les lo los "
        "más me mi mide muy ni no nos o para pero por porque puede qué que quien quién quiénes se ser si sí sin sobre son su sus también "
        "tiene tienen un una uno y ya "
        "año años alta alto construida construido construyó día escribió escrito fecha fundada fundado grande larga largo murió nació pintó",
        "it": "a ad agli ai al alla alle allo anche c che chi ci come con cosa cui da dal dalla dei del della delle dello di dopo dov dove due e è ed "
        "era erano essere fa fra fu furono gli ha hanno i il in io l la le lo loro ma mi ne nei nel nella nelle non o ogni per perché "
        "più prima può quale quali quando quanta quante quanti quanto questa questo qui se si sia sono stata stato su sua sul sulla suo "
        "tra un una uno "
        "alta alto anni anno costruita costruito data dipinto fondata fondato giorno grande lunga lungo misura morì morto nacque nato nata scritto scrisse",
        "pt": "a à ao aos antes após as às até com como da das de dela dele depois desde do dos duas e é ela ele em entre era eram essa "
        "esse esta está este eu foi foram há isso isto já lhe mais mas me muito na não nas nem no nos num numa o onde os ou para pela "
        "pelo pode por porque qual quais quando quanta quantas quanto quantos que quê quem se sem ser seu são sob sobre sua são também "
        "tem têm um uma "
        "alta alto ano anos construída construído data dia escreveu escrito fundada fundado grande longa longo mede morreu nasceu pintou",
        "nl": "aan al als bij dan dat de deze die dit door dus een en er had hadden heb hebben heeft het hij hoe hoeveel ik in is ja je kan "
        "kunnen maar me meer met mijn na naar niet nog nu om omdat onder ons ook op over sinds te tegen tot tussen uit van veel "
        "voor waar waarom waren was wat wanneer welk welke werd werden wie wij worden wordt zal ze zich zij zijn zo zonder "
        "bouwde datum dag gebouwd geboren geschreven gesticht groot hoog jaar lang opgericht oud overleden schreef stierf ver zwaar",
    }.items()
}
# "Tour de France" is no French question, and "Rio de Janeiro" no Portuguese one.
_ENOUGH_SMALL_WORDS = 2
# These join two parts of one name: "Bank of England", "Nobel Prize in Physics".
_INSIDE_A_NAME = re.compile(r"\s+(?:(?:of|the|in|de|del|della|di|da|do|du|der|von|van|la)\s+)*", re.I)
_MOST_NAMES = 3
# "The" and "I" are written with a capital for no reason of meaning. "Go" is a language.
_CAPITAL_SAYS_NOTHING = frozenset("a an and i of or the".split())

# How a question asks for one fact, and the word a page about it would have.
_WORDINGS = [
    (r"^how much (?:does|do|did) (.+?) weigh\b", r"\1"),
    (r"how many (people|inhabitants) (live|are there|does|do)\b", "population"),
    (r"how old\b", "age"),
    (r"how (far|distant)\b", "distance"),
    (r"how fast\b", "speed"),
    (r"how (tall|high|deep|wide|big|large|long|heavy|hot|cold|much|many|often|soon|late)\b", ""),
    (r"\b(on |in |at )?(what|which) (exact )?(date|day|month|year|century|time)\b", ""),
    (r"\bwhat (is|was) the (exact )?(date|day|year) (of|when|that|on which|in which)\b", ""),
    (r"^how (?:does|do|did) (.+?) works?\b", r"\1"),
    (r"^what (?:does|do|did) (.+?) (?:stand for|mean)\b", r"\1"),
    (r"\b(in the (whole |entire )?world|on earth|of all time)\b", ""),
    (r"\bwhat (is|was|are|were) the (full |real )?names? of\b", ""),
    # German writes the year with a capital, like a name.
    (r"\b(in |an )?welche[mnrs]? (genauen? )?(datum|jahr|jahrhundert|monat|tag|uhrzeit)\b", ""),
]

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


class Kind(Enum):
    GENERAL = "general"
    PROGRAMMING = "programming"
    MEDICAL = "medical"


# One word of the first list is enough, or two of the second.
_PROGRAMMING = (
    "algorithm api apt async awk bash cli cmake compiler cron css debian docker dockerfile django ffmpeg flask gcc git "
    "github grep html http https iptables javascript journalctl json jvm kotlin kubectl kubernetes linux localhost makefile "
    "mongodb mysql nginx nodejs npm numpy oauth pandas perl php pip postgres postgresql powershell pytest regex "
    "repo runtime sed segfault sql sqlite ssh stacktrace stderr stdin stdout subprocess sudo symlink "
    "systemctl systemd tmux typescript ubuntu unittest unix utf8 vim webpack xml yaml zsh",
    "argument array branch buffer c cache class code command commit compile component container cpu crash database debug decorator "
    "dict dictionary directory driver error exception execute file firewall folder framework go install "
    "integer iterate java kernel library list log loop memory merge method module mount object package parse "
    "partition password path permission pointer port process program python query queue react recursion render ruby rust "
    "script server service shell socket software sort stack string swift syntax terminal thread timeout "
    "tuple variable version",
)
_MEDICAL = (
    "allergy alzheimer antibiotic antibody antidepressant antiviral aspirin asthma autism bacteria biomarker "
    "biopsy caffeine cancer cardiovascular chemotherapy cholesterol chronic clinical contraceptive cortisol creatine "
    "dementia depression diabetes diagnosis diet disease dna dosage dose drug enzyme epilepsy estrogen fever gene "
    "genetic genome hiv hormone hypertension ibuprofen immune immunity infection inflammation influenza insulin "
    "ketamine kidney liver lung lupus malaria medication medicine melatonin metabolism metformin migraine "
    "mitochondria mortality mrna mutation nausea neuron nutrition obesity opioid paracetamol parkinson patient "
    "placebo pregnancy pregnant protein psychiatric receptor schizophrenia statin steroid stroke surgery "
    "symptom syndrome testosterone therapy tumor tumour vaccination vaccine virus vitamin",
    "acid adult anxiety blood body bone brain cell child effect effective exercise heart improve infant muscle "
    "nerve pain prevent pressure reduce risk skin sleep stress study supplement treat treatment trial weight",
)
_MEDICAL_ENDINGS = re.compile(r"\w{3,}(itis|emia|aemia|osis|ectomy|cillin|mycin|opathy)")
_CODE = re.compile(r"\w\(\)|\w_\w|(^|\s)--?\w|\b[cC](\+\+|#)|\.(py|js|ts|sh|rs|cpp|java|json|yml)\b|::|=>")
# Who did it, when, and how many there are is in an encyclopedia, whatever the field.
_FOR_AN_ENCYCLOPEDIA = re.compile(
    r"\W*(who\b|when (was|were|did|is|will)\b|where (was|were|is|are)\b"
    r"|(in |on )?(what|which) (year|date|day|country|city)\b"
    r"|how many\b|what (is|are|was) the \w+est\b|what (does|do) .+ (stand for|mean)\b)",
    re.I,
)


@dataclass(frozen=True)
class _Word:
    text: str
    kept: bool  # In quotation marks, or with a capital that means something.
    start: int
    end: int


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


def _words(question: str) -> list[_Word]:
    quoted = [match.span() for match in re.finditer(r'"[^"]+"|“[^”]+”', question)]
    question = re.sub(r"['’]s\b", lambda found: " " * len(found[0]), question)
    found = list(re.finditer(r"\w[\w.+#-]*", question))
    has_small_letters = any(match[0][0].islower() for match in found)
    words = []
    for position, match in enumerate(found):
        text = match[0].rstrip(".-")
        # In a title or a shout every word has a capital, so it means nothing there.
        named = has_small_letters and position > 0 and text[0].isupper() and text.lower() not in _CAPITAL_SAYS_NOTHING
        if text == "I" and position > 1 and words[-1].kept:
            named = True  # The number in "World War I".
        kept = named or any(start < match.start() < end for start, end in quoted)
        words.append(_Word(text, kept, match.start(), match.start() + len(text)))
    return words


def language_of(question: str) -> str:
    """The language of a question, as in the address of its Wikipedia. "en" when in doubt.

    A word with a capital inside the question can be part of a foreign name, so it does not count.
    """
    words = [word.text.lower() for word in _words(question) if not word.kept]
    counts = {language: sum(word in small for word in words) for language, small in _SMALL_WORDS.items()}
    best = max(counts, key=counts.__getitem__)
    english = [word for word in words if _is_small(word) or word in _DONE]
    if english and words[0] == english[0] and words[0] not in _SMALL_WORDS[best]:
        return "en"  # "Who wrote Cien años de soledad?" asks in English, whatever the title holds.
    return best if counts[best] >= _ENOUGH_SMALL_WORDS and counts[best] > len(english) else "en"


def _without_wordings(question: str) -> str:
    for wording, noun in _WORDINGS:
        question = re.sub(wording, noun, question, flags=re.I)
    return question


def _telling_words(question: str) -> list[_Word]:
    small = _SMALL_WORDS.get(language_of(question), frozenset())
    words = _words(_without_wordings(question))
    given = [word for word in words if word.kept or not (_is_small(word.text) or word.text.lower() in small)]
    return [word for word in given if word.kept or word.text.lower() not in _DONE] or given


def search_words(question: str) -> list[str]:
    """The words to send, in their order. Empty when the question holds only small words."""
    return [word.text for word in _telling_words(question)]


def _is_small(word: str) -> bool:
    return word.lower() in _ASKING or not content_words(word)


def names_in(question: str) -> list[str]:
    """The words of the question that name something, and its numbers."""
    given = search_words(question)
    if all(word[0].isupper() for word in given):
        return given
    return [word for word in given if len(word) > 1 and (word[0].isupper() or word[0].isdecimal())]


def names_apart(question: str) -> list[str]:
    """Each thing the question names: "Marie Curie" and "Albert Einstein".

    Empty when every word has a capital, because then none of them tells a name.
    """
    text = _without_wordings(question)
    if not any(word.text[0].islower() for word in _words(text)):
        return []
    names: list[tuple[int, int]] = []
    for word in _telling_words(question):
        if not (word.text[0].isdecimal() or any(letter.isupper() for letter in word.text)):
            continue
        if names and _INSIDE_A_NAME.fullmatch(text, names[-1][1], word.start):
            names[-1] = (names[-1][0], word.end)
        else:
            names.append((word.start, word.end))
    found = [text[start:end] for start, end in names]
    return [name for name in dict.fromkeys(found) if any(letter.isupper() for letter in name)]


def names_to_look_up(question: str) -> list[str]:
    """The names that each need a page of their own. Empty when there are fewer than two.

    German writes every noun with a capital, so only names of several words count there.
    """
    names = names_apart(question)
    if language_of(question) == "de":
        names = [name for name in names if " " in name]
    return names[:_MOST_NAMES] if len(names) > 1 else []


def is_named_in(names: Sequence[str], text: str) -> bool:
    """Whether the text holds a word of any of these names, whatever its accents.

    True when there is nothing to look for. An abbreviation counts as nothing to look
    for: a page about the US can say "United States" all the way.
    """
    words = [word for name in names for word in re.findall(r"\w+", name) if not word.isdecimal()]
    if not words or any(len(word) > 1 and word.isupper() for word in words):
        return True
    return bool(stems(_plain_letters(" ".join(words))) & stems(_plain_letters(text)))


def _plain_letters(text: str) -> str:
    return "".join(letter for letter in unicodedata.normalize("NFKD", text) if not unicodedata.combining(letter))


def stems(text: str) -> set[str]:
    return {stem(word) for word in re.findall(r"\w+", text)}


def is_about(words: list[str], title: str, text: str, description: str = "") -> bool:
    """Whether a search result fits these words of a question.

    Half of the words have to be there, and one of them in the headline. A page
    about something else can still answer, so all of the words are enough too,
    and so is a title that says nothing but words of the question.
    """
    wanted = stems(" ".join(words))
    shared = wanted & stems(f"{title} {description} {text}")
    years = _years(" ".join(words))
    if years and _years(title) - years:
        return False  # The same event, of another year.
    if shared == wanted or (title and stems(title) <= wanted):
        return True
    half = max(2, math.ceil(len(wanted) / 2))
    return len(shared) >= half and bool(wanted & stems(f"{title} {description}"))


def _years(text: str) -> set[str]:
    return set(re.findall(r"\b[12]\d{3}\b", text))


def _score(words: set[str], lists: tuple[str, str]) -> int:
    strong, weak = ({stem(word) for word in listed.split()} for listed in lists)
    return 2 * len(words & strong) + len(words & weak)


def kind_of(question: str) -> Kind:
    """The field whose own source would know. GENERAL when in doubt."""
    if _FOR_AN_ENCYCLOPEDIA.match(question):
        return Kind.GENERAL
    plain = re.findall(r"\w+", question.lower())
    words = stems(question)
    programming = _score(words, _PROGRAMMING) + 2 * bool(_CODE.search(question))
    medical = _score(words, _MEDICAL) + 2 * any(map(_MEDICAL_ENDINGS.fullmatch, plain))
    if max(programming, medical) < 2 or programming == medical:
        return Kind.GENERAL
    return Kind.PROGRAMMING if programming > medical else Kind.MEDICAL
