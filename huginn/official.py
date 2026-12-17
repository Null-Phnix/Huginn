"""Read and search sites through the free APIs they publish for programs.

Stack Exchange and the US National Library of Medicine show a bot check to a
browser like ours, and both offer the same text through an API. Using that door
is allowed and steady. Nothing here tries to pass a bot check.

The hosts are fixed in this file, so no address given by a caller is contacted.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import httpx
import markdownify
from bs4 import BeautifulSoup

from .page_content import make_links_absolute
from .reading import content_words, fair_share

logger = logging.getLogger(__name__)

_HEADERS = {"User-Agent": "Huginn/1.3 (+https://github.com/Null-Phnix/Huginn)"}
_TIMEOUT = 15.0
_STACK_API = "https://api.stackexchange.com/2.3"
_NCBI_API = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_PMC_API = "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json"
_WIKIPEDIA_API = "https://en.wikipedia.org/w/rest.php/v1/search/page"
_PATH_MARKS = "/:,;@!$&()*+='"  # These may stand in a path as they are.
_MAX_ANSWERS = 5
_NCBI_PAUSE = 0.35
_ncbi_next_start = 0.0
# How long to leave Stack Exchange alone after it refuses a request. It says the
# time itself when it only wants a pause.
_STACK_REFUSED_PAUSE = 600.0
_stack_quiet_until = 0.0
# An address without a key may ask Stack Exchange 300 times a day, so a search
# asks only the sites that hold most answers.
_STACK_SEARCH_SITES = {"stackoverflow": "stackoverflow.com", "unix": "unix.stackexchange.com"}
_STACK_SITES = {
    "stackoverflow.com": "stackoverflow",
    "serverfault.com": "serverfault",
    "superuser.com": "superuser",
    "askubuntu.com": "askubuntu",
    "mathoverflow.net": "mathoverflow.net",
}


class OfficialSourceError(RuntimeError):
    """The API gave no text, or no search results that can be used."""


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

    def __post_init__(self) -> None:
        # Raised inside the search of one source, so the other sources are kept.
        if not all(isinstance(value, str) for value in (self.url, self.title, self.snippet)):
            raise TypeError("A search result holds something that is not text")


async def _get(url: str, params: Optional[dict[str, Any]] = None) -> httpx.Response:
    async with httpx.AsyncClient(headers=_HEADERS, timeout=_TIMEOUT, trust_env=False) as client:
        response = await client.get(url, params=params)
    response.raise_for_status()
    if response.status_code != 200:
        raise OfficialSourceError(f"The API answered HTTP {response.status_code}, not with a whole answer")
    return response


def _search_words(query: str) -> str:
    """The question without its small words, which these search engines would require."""
    query = re.sub(r"['’]s\b", "", query)
    small = {word for word in re.findall(r"\w+", query) if not content_words(word)}
    return " ".join(word for word in re.findall(r"[\w.+#-]+", query) if word not in small)


def _plain(html: str) -> str:
    """Text of a title or snippet that arrives as HTML."""
    # A block or a line break ends a word. Bold inside a word does not.
    html = re.sub(r"</?(?:p|br|div|li|ul|ol|pre|blockquote|h[1-6]|tr|td|th|hr)\b[^>]*>", " ", html, flags=re.I)
    return " ".join(unescape(re.sub(r"<[^>]+>", "", html)).split())


def _list(value: Any) -> list[Any]:
    """The list an API promised. An empty text or object is no empty list of results."""
    if not isinstance(value, list):
        raise OfficialSourceError("The API gave something else where a list belongs")
    return value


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
    try:
        answer = (await _get(f"{_STACK_API}/{path}", params)).json()
    except httpx.HTTPStatusError as exc:
        if _refused_for_too_many(exc.response):
            asked = _seconds(exc.response.headers.get("Retry-After", ""))
            _leave_stack_alone(max(_STACK_REFUSED_PAUSE, asked))
        raise
    _leave_stack_alone(answer.get("backoff") or 0)
    if answer.get("quota_remaining") == 0:
        _leave_stack_alone(_STACK_REFUSED_PAUSE)
    return _list(answer["items"])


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
    numbers = [post.get("question_id") for post in (asked, *answers)]
    if any(type(number) is not int or number != int(question_id) for number in numbers):
        raise OfficialSourceError("Stack Exchange gave another question")
    title = unescape(asked["title"])
    texts = [_post_markdown(post, url) for post in (asked, *answers)]
    if not any(texts):
        raise OfficialSourceError("Stack Exchange gave no text for this question")
    parts = [f"# {title}", texts[0]]
    for answer, text in zip(answers, texts[1:]):
        accepted = ", accepted" if answer["is_accepted"] is True else ""
        if text:
            parts += [f"## Answer ({answer['score']} votes{accepted})", text]
    notes = []
    if not texts[0]:  # Seen on 2026-12-16 for one much-read question.
        notes.append("Stack Exchange gave the question without its text.")
    hidden = asked["answer_count"] - sum(1 for text in texts[1:] if text)
    if hidden > 0:
        notes.append(f"{hidden} more answers are not shown.")
    return OfficialPage("\n\n".join(part for part in parts if part), title, "stackexchange", tuple(notes))


def _post_markdown(post: dict[str, Any], url: str) -> str:
    soup = BeautifulSoup(post.get("body") or "", "html.parser")
    make_links_absolute(soup, url)
    return markdownify.markdownify(str(soup), heading_style="ATX", bullets="-").strip()


async def _search_stack(site: str, host: str, query: str, limit: int) -> list[Hit]:
    found = await _get_stack(
        "search/excerpts",
        {"site": site, "q": _search_words(query), "sort": "relevance", "order": "desc", "pagesize": limit},
    )
    if not all(type(item["question_id"]) is int and item["question_id"] > 0 for item in found):
        raise OfficialSourceError("Stack Exchange gave a question without a number")
    return [
        Hit(f"https://{host}/q/{item['question_id']}", unescape(item["title"]), _plain(item["body"]))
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
    global _ncbi_next_start
    # Looked at again after each sleep, because several callers can wake together.
    while (wait := _ncbi_next_start - time.monotonic()) > 0:
        await asyncio.sleep(wait)
    _ncbi_next_start = time.monotonic() + _NCBI_PAUSE
    return await _get(url, params)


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
    for passage in document["passages"]:
        kind, text = passage["infons"].get("type", ""), passage["text"].strip()
        if passage["infons"].get("section_type") == "REF" or not text:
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
        {"db": "pubmed", "term": _search_words(query), "retmax": limit, "sort": "relevance", "retmode": "json", "tool": "huginn"},
    )
    answer = found.json()["esearchresult"]
    if "ERROR" in answer:
        raise OfficialSourceError(f"PubMed could not search: {answer['ERROR']}")
    ids = _list(answer["idlist"])
    if not all(isinstance(i, str) and i.isdecimal() for i in ids):
        raise OfficialSourceError("PubMed gave a record without a number")
    if not ids:
        return []
    summary = await _get_ncbi(
        f"{_NCBI_API}/esummary.fcgi",
        {"db": "pubmed", "id": ",".join(ids), "retmode": "json", "tool": "huginn"},
    )
    records = summary.json()["result"]
    hits = [
        Hit(f"https://pubmed.ncbi.nlm.nih.gov/{i}/", _plain(records[i]["title"]), records[i].get("source", ""))
        for i in ids
        if "title" in records.get(i, {}) and records[i].get("uid", i) == i
    ]
    if not hits:
        raise OfficialSourceError("PubMed found records and gave none of them")
    return hits


# ── Wikipedia ────────────────────────────────────────────────────────────────


async def _search_wikipedia(query: str, limit: int) -> list[Hit]:
    found = await _get(_WIKIPEDIA_API, {"q": _search_words(query), "limit": limit})
    return [
        Hit(
            # A title may hold a question mark or a percent sign.
            f"https://en.wikipedia.org/wiki/{quote(page['key'], safe=_PATH_MARKS)}",
            page["title"],
            f"{_plain(page['excerpt'])} {page.get('description') or ''}".strip(),
        )
        for page in _list(found.json()["pages"])
        if page["key"]
    ]


# ── Public functions ─────────────────────────────────────────────────────────


async def _checked(reading: Awaitable[OfficialPage]) -> OfficialPage:
    """The page, or OfficialSourceError when the answer has another shape or no text."""
    try:
        page = await reading
    except (LookupError, TypeError, ValueError, AttributeError) as exc:
        raise OfficialSourceError(f"The API gave an answer of another shape: {exc!r}") from exc
    if not page.markdown.strip():
        raise OfficialSourceError("The API gave no text")
    return page


def reader_for(url: str) -> Optional[Callable[[], Awaitable[OfficialPage]]]:
    """A function that reads *url* through its site's API, or None when there is none.

    It raises OfficialSourceError or httpx.HTTPError when the API has no text.
    """
    parts = urlsplit(url)
    if "@" in parts.netloc or parts.port not in (None, 80, 443):
        return None  # Another port is another site.
    if question := _stack_question(url):
        return lambda: _checked(_read_stack_question(*question, url))
    if pubmed_id := _pubmed_id(url):
        return lambda: _checked(_read_pubmed(pubmed_id))
    if pmc_id := _pmc_id(url):
        return lambda: _checked(_read_pmc(pmc_id))
    return None


async def search(query: str, limit: int = 5) -> list[Hit]:
    """Search the official sources side by side, best fit first.

    A source that fails is left out, and when all of them fail this raises
    OfficialSourceError. A question of small words raises NothingToSearchError. Only results that hold a fair part of the question's
    words are returned, because each source knows one field and answers any
    question with something.
    """
    words = content_words(query)
    if not words:
        raise NothingToSearchError("The question has no word to search the official sources for")
    answers = await asyncio.gather(
        _search_wikipedia(query, limit),
        _search_pubmed(query, limit),
        *(_search_stack(site, host, query, limit) for site, host in _STACK_SEARCH_SITES.items()),
        return_exceptions=True,
    )
    if all(isinstance(answer, BaseException) for answer in answers):
        reasons = ", ".join(type(answer).__name__ for answer in answers)
        raise OfficialSourceError(f"Every official source failed ({reasons})")
    hits = []
    for answer in answers:
        if isinstance(answer, BaseException):
            logger.warning("An official source failed: %s", type(answer).__name__)
        else:
            hits.extend(answer)
    needed = fair_share(words)
    shared = {hit: len(words & content_words(f"{hit.title} {hit.snippet}")) for hit in hits}
    fitting = sorted((hit for hit in hits if shared[hit] >= needed), key=lambda hit: -shared[hit])
    # A question and its answers are separate results with one address. The best is kept.
    best: dict[str, Hit] = {}
    for hit in fitting:
        best.setdefault(hit.url, hit)
    return list(best.values())[:limit]
