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
from html import unescape
from typing import Any, Optional
from urllib.parse import urlsplit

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
    """The API answered, and it does not have this text."""


@dataclass(frozen=True)
class OfficialPage:
    """The text of one page, and which API gave it."""

    markdown: str
    title: str
    source: str


@dataclass(frozen=True)
class Hit:
    url: str
    title: str
    snippet: str


async def _get(url: str, params: Optional[dict[str, Any]] = None) -> httpx.Response:
    async with httpx.AsyncClient(headers=_HEADERS, timeout=_TIMEOUT, trust_env=False) as client:
        response = await client.get(url, params=params)
    response.raise_for_status()
    return response


def _search_words(query: str) -> str:
    """The question without its small words, which these search engines would require."""
    query = re.sub(r"['’]s\b", "", query)
    small = {word for word in re.findall(r"\w+", query) if not content_words(word)}
    return " ".join(word for word in re.findall(r"[\w.+#-]+", query) if word not in small)


def _plain(html: str) -> str:
    """Text of a title or snippet that arrives as HTML."""
    return " ".join(unescape(re.sub(r"<[^>]+>", "", html)).split())


# ── Stack Exchange ───────────────────────────────────────────────────────────


def _stack_question(url: str) -> Optional[tuple[str, str]]:
    """(site, question id) of a question address, or None."""
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    site = _STACK_SITES.get(host)
    if not site and host.endswith(".stackexchange.com"):
        site = host.removesuffix(".stackexchange.com")
    match = re.match(r"/(?:questions|q)/(\d+)(?:/|$)", parts.path)
    return (site, match[1]) if site and match else None


async def _get_stack(path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The items of one answer. Keeps the pause that Stack Exchange asks for.

    It blocks an address that goes on asking, so nothing is sent meanwhile.
    """
    global _stack_quiet_until
    if time.monotonic() < _stack_quiet_until:
        raise OfficialSourceError("Stack Exchange asked for a pause")
    try:
        answer = (await _get(f"{_STACK_API}/{path}", params)).json()
    except httpx.HTTPStatusError as exc:
        if "throttle_violation" in exc.response.text or exc.response.status_code == 429:
            _stack_quiet_until = time.monotonic() + _STACK_REFUSED_PAUSE
        raise
    pause = answer.get("backoff") or (_STACK_REFUSED_PAUSE if answer.get("quota_remaining") == 0 else 0)
    _stack_quiet_until = max(_stack_quiet_until, time.monotonic() + pause)
    return answer["items"]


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
    title = unescape(asked["title"])
    parts = [f"# {title}", _post_markdown(asked, url)]
    for answer in answers:
        accepted = ", accepted" if answer["is_accepted"] else ""
        parts += [f"## Answer ({answer['score']} votes{accepted})", _post_markdown(answer, url)]
    if asked["answer_count"] > _MAX_ANSWERS:
        parts.append(f"({asked['answer_count'] - _MAX_ANSWERS} more answers are not shown.)")
    return OfficialPage("\n\n".join(parts), title, "stackexchange")


def _post_markdown(post: dict[str, Any], url: str) -> str:
    if not post.get("body"):  # Seen on 2026-12-16 for one much-read question.
        return "(Stack Exchange gave this post without its text.)"
    soup = BeautifulSoup(post["body"], "html.parser")
    make_links_absolute(soup, url)
    return markdownify.markdownify(str(soup), heading_style="ATX", bullets="-").strip()


async def _search_stack(site: str, host: str, query: str, limit: int) -> list[Hit]:
    found = await _get_stack(
        "search/excerpts",
        {"site": site, "q": _search_words(query), "sort": "relevance", "order": "desc", "pagesize": limit},
    )
    # A question and its answers are separate results with one address.
    hits = {
        item["question_id"]: Hit(
            f"https://{host}/q/{item['question_id']}", unescape(item["title"]), _plain(item["body"])
        )
        for item in found
    }
    return list(hits.values())


# ── National Library of Medicine ─────────────────────────────────────────────


def _pubmed_id(url: str) -> Optional[str]:
    match = re.match(r"https?://pubmed\.ncbi\.nlm\.nih\.gov/(\d+)(?:[/?#]|$)", url)
    return match[1] if match else None


def _pmc_id(url: str) -> Optional[str]:
    match = re.match(
        r"https?://(?:pmc\.ncbi\.nlm\.nih\.gov|www\.ncbi\.nlm\.nih\.gov/pmc)/articles/(PMC\d+)(?:[/?#]|$)", url
    )
    return match[1] if match else None


async def _get_ncbi(url: str, params: Optional[dict[str, Any]] = None) -> httpx.Response:
    """Spaced out, because NCBI allows three requests a second without a key."""
    global _ncbi_next_start
    start = max(time.monotonic(), _ncbi_next_start)
    _ncbi_next_start = start + _NCBI_PAUSE
    await asyncio.sleep(start - time.monotonic())
    return await _get(url, params)


async def _read_pubmed(pubmed_id: str) -> OfficialPage:
    response = await _get_ncbi(
        f"{_NCBI_API}/efetch.fcgi",
        {"db": "pubmed", "id": pubmed_id, "rettype": "abstract", "retmode": "text", "tool": "huginn"},
    )
    blocks = [" ".join(block.split()) for block in response.text.strip().split("\n\n") if block.strip()]
    if len(blocks) < 2:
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
    title, parts = "", []
    for passage in collection["documents"][0]["passages"]:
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
    return OfficialPage("\n\n".join(parts), title, "pmc")


async def _search_pubmed(query: str, limit: int) -> list[Hit]:
    found = await _get_ncbi(
        f"{_NCBI_API}/esearch.fcgi",
        {"db": "pubmed", "term": _search_words(query), "retmax": limit, "sort": "relevance", "retmode": "json", "tool": "huginn"},
    )
    ids = found.json()["esearchresult"].get("idlist", [])
    if not ids:
        return []
    summary = await _get_ncbi(
        f"{_NCBI_API}/esummary.fcgi",
        {"db": "pubmed", "id": ",".join(ids), "retmode": "json", "tool": "huginn"},
    )
    records = summary.json()["result"]
    return [
        Hit(f"https://pubmed.ncbi.nlm.nih.gov/{i}/", _plain(records[i]["title"]), records[i].get("source", ""))
        for i in ids
        if i in records
    ]


# ── Wikipedia ────────────────────────────────────────────────────────────────


async def _search_wikipedia(query: str, limit: int) -> list[Hit]:
    found = await _get(_WIKIPEDIA_API, {"q": _search_words(query), "limit": limit})
    return [
        Hit(
            f"https://en.wikipedia.org/wiki/{page['key']}",
            page["title"],
            f"{_plain(page['excerpt'])} {page.get('description') or ''}".strip(),
        )
        for page in found.json()["pages"]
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
    if question := _stack_question(url):
        return lambda: _checked(_read_stack_question(*question, url))
    if pubmed_id := _pubmed_id(url):
        return lambda: _checked(_read_pubmed(pubmed_id))
    if pmc_id := _pmc_id(url):
        return lambda: _checked(_read_pmc(pmc_id))
    return None


async def search(query: str, limit: int = 5) -> list[Hit]:
    """Search the official sources side by side, best fit first.

    A source that fails is left out. Only results that hold a fair part of the
    question's words are returned, because each source knows one field and
    answers any question with something.
    """
    words = content_words(query)
    if not words:
        return []
    answers = await asyncio.gather(
        _search_wikipedia(query, limit),
        _search_pubmed(query, limit),
        *(_search_stack(site, host, query, limit) for site, host in _STACK_SEARCH_SITES.items()),
        return_exceptions=True,
    )
    hits = []
    for answer in answers:
        if isinstance(answer, BaseException):
            logger.warning("An official source failed: %s", type(answer).__name__)
        else:
            hits.extend(answer)
    needed = fair_share(words)
    shared = {hit: len(words & content_words(f"{hit.title} {hit.snippet}")) for hit in hits}
    fitting = [hit for hit in hits if shared[hit] >= needed]
    return sorted(fitting, key=lambda hit: -shared[hit])[:limit]
