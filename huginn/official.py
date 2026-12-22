"""Read and search sites through the free APIs they publish for programs.

Stack Exchange and the US National Library of Medicine show a bot check to a
browser like ours, and both offer the same text through an API. Using that door
is allowed and steady. Nothing here tries to pass a bot check.

The hosts are fixed in this file, so no address given by a caller is contacted.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from functools import partial
from html import unescape
from itertools import zip_longest
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import httpx
import markdownify
from bs4 import BeautifulSoup

from . import __version__, _branding
from .page_content import make_links_absolute
from .question import (
    Kind,
    is_about,
    kind_of,
    language_of,
    names_apart,
    names_in,
    names_to_look_up,
    search_words,
    stems,
)
from .web_address import has_default_port, own_words

logger = logging.getLogger(__name__)

_TIMEOUT = 15.0
_STACK_API = "https://api.stackexchange.com/2.3"
_NCBI_API = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_PMC_API = "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json"
# The Wikipedias that are searched, by the start of their address.
_WIKIPEDIAS = {
    "en": "English", "de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pt": "Portuguese", "nl": "Dutch",
}
# How each of them describes a page that lists the meanings of a word. It holds links and no facts.
_LIST_OF_MEANINGS = re.compile(
    "Topics referred to by the same term|Begriffsklärung|homonymie|d[ei]sambigua|doorverwijspagina", re.I
)
_PATH_MARKS = "/:,;@!$&()*+='"  # These may stand in a path as they are.
_MAX_ANSWERS = 5
# One more try after a refusal that can pass. A host that asks for a longer wait
# than this gets it, and the caller is told at once.
_RETRY_PAUSE, _LONGEST_RETRY_PAUSE = 1.0, 5.0
_TOO_MANY_PAUSE = 60.0  # After a second 429 that names no time.
_quiet_until: dict[str, float] = {}
_NCBI_PAUSE = 0.35
_ncbi_next_start = 0.0
# How long to leave Stack Exchange alone after it refuses a request. It says the
# time itself when it only wants a pause.
_STACK_REFUSED_PAUSE = 600.0
_stack_quiet_until = 0.0
_STACK_SITES = {
    "stackoverflow.com": "stackoverflow",
    "serverfault.com": "serverfault",
    "superuser.com": "superuser",
    "askubuntu.com": "askubuntu",
    "mathoverflow.net": "mathoverflow.net",
}


class OfficialSourceError(RuntimeError):
    """The API gave no text, or no search results that can be used."""


class _RefusedError(OfficialSourceError):
    """The API answered with an HTTP status that is no success."""

    def __init__(self, response: httpx.Response):
        # The status alone: the address of a redirect can hold a token.
        super().__init__(f"The API answered HTTP {response.status_code}, not with a whole answer")
        self.response = response
        self.can_pass = response.status_code == 429 or response.status_code >= 500


class NothingToSearchError(OfficialSourceError):
    """The question holds only small words, so no source was asked."""


@dataclass(frozen=True)
class OfficialPage:
    """The text of one page, and which API gave it.

    *notes* say what is missing. They stand apart, because a word in the text
    can be quoted as evidence.
    """

    markdown: str
    title: str
    source: str
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Hit:
    url: str
    title: str
    snippet: str
    description: str = ""  # What the page is about, in the source's own words.
    names: tuple[str, ...] = ()  # What the question names. A page that holds none of it is about something else.


def _user_agent() -> str:
    """The software and its version, which Wikimedia asks for.

    HUGINN_API_CONTACT is a contact for these APIs alone. Without it they get
    HUGINN_CONTACT, which every site gets to see.
    """
    contact = _branding.printable(os.environ.get("HUGINN_API_CONTACT") or os.environ.get("HUGINN_CONTACT", ""))
    about = f"+{_branding.repo_url}" + (f"; {contact}" if contact else "")
    return f"{_branding.name}/{__version__} ({about})"


async def _get(url: str, params: Optional[dict[str, Any]] = None) -> httpx.Response:
    try:
        async with httpx.AsyncClient(headers={"User-Agent": _user_agent()}, timeout=_TIMEOUT, trust_env=False) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise OfficialSourceError(f"The API could not be reached: {type(exc).__name__}") from exc
    if response.status_code != 200:
        raise _RefusedError(response)
    return response


async def _get_with_retry(get: Callable[[], Awaitable[httpx.Response]], host: str) -> httpx.Response:
    """What *get* gives, tried once more after a 429 or a 5xx. Keeps the pause a host asks for."""
    left = _quiet_until.get(host, 0.0) - time.monotonic()
    if left > 0:
        raise OfficialSourceError(f"The API asked for a pause of {math.ceil(left)} more seconds")
    try:
        return await get()
    except _RefusedError as refused:
        if not refused.can_pass:
            raise
        wait = _seconds(refused.response.headers.get("Retry-After", ""))
        if wait > _LONGEST_RETRY_PAUSE:
            _leave_alone(host, wait)
            raise
    await asyncio.sleep(max(wait, _RETRY_PAUSE))
    try:
        return await get()
    except _RefusedError as refused:
        wait = _seconds(refused.response.headers.get("Retry-After", ""))
        if refused.response.status_code == 429 and wait <= 0:
            wait = _TOO_MANY_PAUSE
        _leave_alone(host, wait)
        raise


def _leave_alone(host: str, seconds: float) -> None:
    _quiet_until[host] = max(_quiet_until.get(host, 0.0), time.monotonic() + seconds)


_REQUIRED: Any = object()


def _field(record: Any, name: str, kind: type, default: Any = _REQUIRED) -> Any:
    """One field of an API's answer, when it is what the API promises.

    Every field goes through here, so a wrong shape is a failure of that source.
    It is never an empty result, or text made from a number. A field with a
    *default* may be missing or null.
    """
    if not isinstance(record, dict):
        raise OfficialSourceError("The API gave something else where a record belongs")
    value = record.get(name)
    if value is None and default is not _REQUIRED:
        return default
    if type(value) is not kind:
        raise OfficialSourceError(f"The API gave no usable {name}")
    return value


def _id(record: Any, name: str) -> int:
    """A number that stands in an address, so it must be one."""
    value = _field(record, name, int)
    if value < 1:
        raise OfficialSourceError(f"The API gave no usable {name}")
    return value


# Tags that can stand inside a word. Every other tag ends one.
_INSIDE_A_WORD = frozenset(
    "a abbr b bdi bdo big cite code data del dfn em font i ins kbd mark q s samp small span "
    "strike strong sub sup time tt u var wbr".split()
)


def _plain(html: str) -> str:
    """Text of a title or snippet that arrives as HTML."""
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(
        r"</?([a-z][a-z0-9-]*)\b[^>]*>",
        lambda tag: "" if tag[1].lower() in _INSIDE_A_WORD else " ",
        html,
        flags=re.I,
    )
    return " ".join(unescape(html).split())


# ── Stack Exchange ───────────────────────────────────────────────────────────


def _stack_question(url: str) -> Optional[tuple[str, str]]:
    """(site, question id) of a question address, or None."""
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    site = _STACK_SITES.get(host)
    if not site and host.endswith(".stackexchange.com"):
        site = host.removesuffix(".stackexchange.com")
    # The title and the number of an answer or a user may follow.
    match = re.fullmatch(r"/(?:questions|q)/(\d+)(?:/[^/]*){0,2}/?", parts.path)
    return (site, match[1]) if site and match else None


def _leave_stack_alone(seconds: float) -> None:
    """Send nothing for this long. Never shortens a pause that another answer asked for."""
    global _stack_quiet_until
    _stack_quiet_until = max(_stack_quiet_until, time.monotonic() + seconds)


def _seconds(retry_after: str) -> float:
    """A Retry-After header: a number of seconds, or a date. 0 for anything else."""
    if retry_after.isdecimal():
        return float(retry_after)
    try:
        return parsedate_to_datetime(retry_after).timestamp() - time.time()
    except (TypeError, ValueError):
        return 0.0


def _refused_for_too_many(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    try:
        return response.json().get("error_name") == "throttle_violation"
    except (ValueError, AttributeError):
        return False


async def _get_stack(path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The items of one answer. Keeps the pause that Stack Exchange asks for.

    It blocks an address that goes on asking, so nothing is sent meanwhile.
    """
    if time.monotonic() < _stack_quiet_until:
        raise OfficialSourceError("Stack Exchange asked for a pause")


    async def get() -> httpx.Response:
        try:
            return await _get(f"{_STACK_API}/{path}", params)
        except _RefusedError as exc:
            if _refused_for_too_many(exc.response):
                asked = _seconds(exc.response.headers.get("Retry-After", ""))
                _leave_stack_alone(max(_STACK_REFUSED_PAUSE, asked))
                exc.can_pass = False  # It blocks an address that goes on asking.
            raise

    answer = (await _get_with_retry(get, "stackexchange")).json()
    _leave_stack_alone(_field(answer, "backoff", int, 0))
    if answer.get("quota_remaining") == 0:
        _leave_stack_alone(_STACK_REFUSED_PAUSE)
    return _field(answer, "items", list)


async def _read_stack_question(site: str, question_id: str, url: str) -> OfficialPage:
    common = {"site": site, "filter": "withbody"}
    question, answers = await asyncio.gather(
        _get_stack(f"questions/{question_id}", common),
        _get_stack(
            f"questions/{question_id}/answers",
            {**common, "sort": "votes", "order": "desc", "pagesize": _MAX_ANSWERS},
        ),
    )
    if not question:
        raise OfficialSourceError("Stack Exchange has no such question")
    asked = question[0]
    if any(_id(post, "question_id") != int(question_id) for post in (asked, *answers)):
        raise OfficialSourceError("Stack Exchange gave another question")
    title = unescape(_field(asked, "title", str))
    texts = [_post_markdown(post, url) for post in (asked, *answers)]
    if not any(texts):
        raise OfficialSourceError("Stack Exchange gave no text for this question")
    parts = [f"# {title}", texts[0]]
    for answer, text in zip(answers, texts[1:]):
        accepted = ", accepted" if _field(answer, "is_accepted", bool) else ""
        if text:
            parts += [f"## Answer ({_field(answer, 'score', int)} votes{accepted})", text]
    notes = []
    if not texts[0]:  # Seen on 2026-12-16 for one much-read question.
        notes.append("Stack Exchange gave the question without its text.")
    hidden = _field(asked, "answer_count", int) - sum(1 for text in texts[1:] if text)
    if hidden > 0:
        notes.append(f"{hidden} more answers are not shown.")
    return OfficialPage("\n\n".join(part for part in parts if part), title, "stackexchange", tuple(notes))


def _post_markdown(post: dict[str, Any], url: str) -> str:
    soup = BeautifulSoup(_field(post, "body", str, ""), "html.parser")
    make_links_absolute(soup, url)
    return markdownify.markdownify(str(soup), heading_style="ATX", bullets="-").strip()


async def _search_stack(site: str, host: str, query: str, limit: int) -> list[Hit]:
    found = await _get_stack(
        "search/excerpts",
        {"site": site, "q": query, "sort": "relevance", "order": "desc", "pagesize": limit},
    )
    return [
        Hit(
            f"https://{host}/q/{_id(item, 'question_id')}",
            unescape(_field(item, "title", str)),
            _plain(_field(item, "body", str)),
        )
        for item in found
    ]


# ── National Library of Medicine ─────────────────────────────────────────────


def _library_id(url: str, page: str) -> Optional[str]:
    """The number in an address that is *page* itself, and not a figure or a file below it."""
    parts = urlsplit(url)
    match = re.fullmatch(page + "/?", f"{parts.hostname}{parts.path}")
    return match[1] if match else None


def _pubmed_id(url: str) -> Optional[str]:
    return _library_id(url, r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)")


def _pmc_id(url: str) -> Optional[str]:
    return _library_id(url, r"(?:pmc\.ncbi\.nlm\.nih\.gov|www\.ncbi\.nlm\.nih\.gov/pmc)/articles/(PMC\d+)")


async def _get_ncbi(url: str, params: Optional[dict[str, Any]] = None) -> httpx.Response:
    """Spaced out, because NCBI allows three requests a second without a key."""


    async def get() -> httpx.Response:
        global _ncbi_next_start
        # Looked at again after each sleep, because several callers can wake together.
        while (wait := _ncbi_next_start - time.monotonic()) > 0:
            await asyncio.sleep(wait)
        _ncbi_next_start = time.monotonic() + _NCBI_PAUSE
        return await _get(url, params)

    return await _get_with_retry(get, "ncbi")


async def _read_pubmed(pubmed_id: str) -> OfficialPage:
    response = await _get_ncbi(
        f"{_NCBI_API}/efetch.fcgi",
        {"db": "pubmed", "id": pubmed_id, "rettype": "abstract", "retmode": "text", "tool": "huginn"},
    )
    text = response.text.replace("\r\n", "\n").strip()
    blocks = [" ".join(block.split()) for block in text.split("\n\n") if block.strip()]
    # Each record ends with its own number, after a citation and a title. A page
    # about an error does not, and a second record would be another article.
    if len(blocks) < 3 or set(re.findall(r"^PMID: (\d+)", text, re.MULTILINE)) != {pubmed_id}:
        raise OfficialSourceError("PubMed has no such record")
    # The first block is the citation and the second the title.
    title = blocks[1]
    return OfficialPage("\n\n".join([f"# {title}", blocks[0], *blocks[2:]]), title, "pubmed")


async def _read_pmc(pmc_id: str) -> OfficialPage:
    response = await _get_ncbi(f"{_PMC_API}/{pmc_id}/unicode")
    try:
        collection = response.json()
    except ValueError as exc:  # Answers with a sentence when the licence forbids reuse.
        raise OfficialSourceError("PMC does not offer this article's text to programs") from exc
    if isinstance(collection, list):
        collection = collection[0]
    title, parts, has_text = "", [], False
    document = collection["documents"][0]
    if str(document["id"]).removeprefix("PMC") != pmc_id.removeprefix("PMC"):
        raise OfficialSourceError("PMC gave another article")
    for passage in _field(document, "passages", list):
        about = _field(passage, "infons", dict)
        kind, text = _field(about, "type", str, ""), _field(passage, "text", str).strip()
        if about.get("section_type") == "REF" or not text:
            continue
        if kind == "front":
            title = text
            parts.append(f"# {text}")
        elif "title" in kind and "caption" not in kind:
            parts.append(f"## {text}")
        else:
            parts.append(text)
            has_text = True
    if not has_text:
        raise OfficialSourceError("PMC gave only headings")
    return OfficialPage("\n\n".join(parts), title, "pmc")


async def _search_pubmed(query: str, limit: int) -> list[Hit]:
    found = await _get_ncbi(
        f"{_NCBI_API}/esearch.fcgi",
        {"db": "pubmed", "term": query, "retmax": limit, "sort": "relevance", "retmode": "json", "tool": "huginn"},
    )
    answer = _field(found.json(), "esearchresult", dict)
    if "ERROR" in answer:
        raise OfficialSourceError("PubMed could not search for this")
    ids, count = _field(answer, "idlist", list), _field(answer, "count", str)
    if not all(isinstance(i, str) and i.isdecimal() for i in ids):
        raise OfficialSourceError("PubMed gave a record without a number")
    if not count.isdecimal() or (int(count) > 0 and not ids):
        raise OfficialSourceError("PubMed counted records and gave none of them")
    if not ids:
        return []
    summary = await _get_ncbi(
        f"{_NCBI_API}/esummary.fcgi",
        {"db": "pubmed", "id": ",".join(ids), "retmode": "json", "tool": "huginn"},
    )
    records = _field(summary.json(), "result", dict)
    given = {i: _field(records, i, dict, {}) for i in ids}
    # A withdrawn record has an error in place of its title.
    hits = [
        Hit(
            f"https://pubmed.ncbi.nlm.nih.gov/{i}/",
            _plain(_field(record, "title", str)),
            _field(record, "source", str, ""),
        )
        for i, record in given.items()
        if "title" in record and record.get("uid", i) == i
    ]
    if not hits:
        raise OfficialSourceError("PubMed found records and gave none of them")
    return hits


# ── Wikipedia ────────────────────────────────────────────────────────────────


async def _search_wikipedia(language: str, query: str, limit: int) -> list[Hit]:
    site = f"https://{language}.wikipedia.org"
    search = f"{site}/w/rest.php/v1/search/page"
    found = await _get_with_retry(lambda: _get(search, {"q": query, "limit": limit}), "wikipedia")
    hits = [
        Hit(
            # A title may hold a question mark or a percent sign.
            f"{site}/wiki/{quote(_page_key(page), safe=_PATH_MARKS)}",
            _field(page, "title", str),
            _plain(_field(page, "excerpt", str, "")),
            _field(page, "description", str, ""),
        )
        for page in _field(found.json(), "pages", list)
    ]
    return [hit for hit in hits if not _LIST_OF_MEANINGS.search(hit.description)]


def _page_key(page: Any) -> str:
    key = _field(page, "key", str)
    if not key.strip():
        raise OfficialSourceError("Wikipedia gave a page without a name")
    return key


# ── Public functions ─────────────────────────────────────────────────────────


async def _checked(reading: Awaitable[OfficialPage]) -> OfficialPage:
    """The page, or OfficialSourceError when the answer has another shape or no text."""
    try:
        page = await reading
    except (LookupError, TypeError, ValueError, AttributeError) as exc:
        raise OfficialSourceError(f"The API gave an answer of another shape ({type(exc).__name__})") from exc
    if not page.markdown.strip():
        raise OfficialSourceError("The API gave no text")
    return page


def reader_for(url: str) -> Optional[Callable[[], Awaitable[OfficialPage]]]:
    """A function that reads *url* through its site's API, or None when there is none.

    It raises OfficialSourceError when the API has no text.
    """
    if not has_default_port(url) or "@" in urlsplit(url).netloc:
        return None
    if question := _stack_question(url):
        return lambda: _checked(_read_stack_question(*question, url))
    if pubmed_id := _pubmed_id(url):
        return lambda: _checked(_read_pubmed(pubmed_id))
    if pmc_id := _pmc_id(url):
        return lambda: _checked(_read_pmc(pmc_id))
    return None


@dataclass(frozen=True)
class Found:
    """What the official sources have, and which of them could not say."""

    hits: list[Hit]
    failed: tuple[str, ...] = ()  # The name of each source that failed, with the reason.
    searched: tuple[str, ...] = ()  # The name of each source that was asked.
    names: tuple[str, ...] = ()  # The things a question is about, when there are several.


@dataclass(frozen=True)
class _Source:
    name: str
    search: Callable[[str, int], Awaitable[list[Hit]]]
    knows_names: bool = False  # It has a page for each thing, so a name alone finds the right one.


_PUBMED = _Source("PubMed", _search_pubmed)
# An address without a key may ask Stack Exchange 300 times a day, so a search
# asks only the sites that hold most answers.
_STACK_SOURCES = [
    _Source("Stack Overflow", partial(_search_stack, "stackoverflow", "stackoverflow.com")),
    _Source("Unix & Linux Stack Exchange", partial(_search_stack, "unix", "unix.stackexchange.com")),
]

# Questions that a study answers better than an encyclopedia.
_ASKS_FOR_A_STUDY = re.compile(r"\W*(do|does|can|could|is|are|will|should)\b|.*\b(effects?|risks?|trials?|versus|vs)\b", re.I)
_ABOUT_A_UNIX_SYSTEM = re.compile(
    r"\b(linux|unix|bash|zsh|awk|sed|grep|systemd|systemctl|journalctl|cron|sudo|ssh|mount|apt|kernel|tmux|iptables|debian)\b",
    re.I,
)


def _sources_for(question: str) -> list[_Source]:
    """The sources whose field the question is in, the best one first.

    Each source answers anything with something: Stack Overflow has a post that
    holds "tall" and "mount".
    """
    kind, wikipedia = kind_of(question), _wikipedia_for(question)
    if kind is Kind.PROGRAMMING:
        sites = _STACK_SOURCES[::-1] if _ABOUT_A_UNIX_SYSTEM.search(question) else _STACK_SOURCES
        return [*sites, wikipedia]
    if kind is Kind.MEDICAL:
        both = [wikipedia, _PUBMED]
        return both[::-1] if _ASKS_FOR_A_STUDY.match(question) else both
    return [wikipedia]


def _wikipedia_for(question: str) -> _Source:
    language = language_of(question)
    name = f"{_WIKIPEDIAS[language]} Wikipedia"
    # "Go" and "Python" name too much to say which page a programmer needs.
    knows_names = kind_of(question) is not Kind.PROGRAMMING
    return _Source(name, partial(_search_wikipedia, language), knows_names)


async def _fitting(source: _Source, words: list[str], limit: int) -> list[Hit]:
    """What one source has about these words, in its own order."""
    hits = await source.search(" ".join(words), limit)
    return [hit for hit in hits if is_about(words, hit.title, hit.snippet, hit.description)]


async def _ask(source: _Source, question: str, limit: int) -> Found:
    """What one source has about a question. The best page is first, then one for each of several names."""
    words, names = search_words(question), names_in(question)
    hits = await _fitting(source, words, limit)
    if not source.knows_names:
        return Found(hits)
    if not hits and names not in ([], words):
        # Wikipedia wants a page to hold every word. The names say which page it is.
        hits = await _fitting(source, names, limit)
    hits = [replace(hit, names=tuple(names_apart(question))) for hit in hits]
    several = names_to_look_up(question)
    if not several:
        return Found(hits)
    pages, failed = await _page_for_each(several, hits, source, limit)
    return Found([*hits[:1], *pages, *hits[1:]], failed, names=tuple(several))


async def _page_for_each(
    names: list[str], hits: list[Hit], source: _Source, limit: int
) -> tuple[list[Hit], tuple[str, ...]]:
    """A page about each of these names: one of *hits* with that title, or else the best from a search for it."""
    pages: list[Hit] = []
    failed: list[str] = []
    for name in names:
        titled = [hit for hit in hits if stems(name) == stems(hit.title)]
        try:
            pages += (titled or await _fitting(source, name.split(), limit))[:1]
        except OfficialSourceError as exc:  # The pages about the other names still help.
            failed.append(f"{source.name}, asked for {name}: {own_words(exc)}")
    return pages, tuple(failed)


async def search(query: str, limit: int = 5) -> Found:
    """Search the official sources that know the field of the question.

    The results of each source stay in its own order, and the sources take turns,
    the best one first. Results that do not fit the question are left out.

    No hits means that every source answered and has nothing. When a source
    failed and the others have nothing, this raises OfficialSourceError with its
    name. A question of small words raises NothingToSearchError.
    """
    if not search_words(query):
        raise NothingToSearchError("The question has no word to search the official sources for")
    sources = _sources_for(query)
    answers = await asyncio.gather(*(_ask(source, query, limit) for source in sources), return_exceptions=True)
    given = [answer for answer in answers if not isinstance(answer, BaseException)]
    failed = [
        f"{source.name}: {own_words(answer)}" for source, answer in zip(sources, answers) if isinstance(answer, BaseException)
    ]
    failed += [failure for answer in given for failure in answer.failed]
    if failed:
        logger.warning("Official sources failed: %s", "; ".join(failed))
    if failed and not any(answer.hits for answer in given):
        who = "The other official sources have nothing that fits, and these failed" if given else "Every official source failed"
        raise OfficialSourceError(f"{who} ({'; '.join(failed)})")
    best: dict[str, Hit] = {}
    for hit in (hit for turn in zip_longest(*(answer.hits for answer in given)) for hit in turn if hit):
        # A question and its answers are separate results with one address. The first keeps its place.
        best.setdefault(hit.url, hit)
    return Found(
        list(best.values())[:limit],
        tuple(failed),
        searched=tuple(source.name for source in sources),
        names=tuple(name for answer in given for name in answer.names),
    )
