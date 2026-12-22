"""Fetch a document that the browser cannot show as a page, and read its text.

Chromium opens a PDF in a viewer with no HTML, so the browser path returns an
empty page. This module gets the file itself. Every redirect hop is checked and
pinned to a public address, as webhook delivery does.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

import aiohttp
from anyio import CapacityLimiter, fail_after
from anyio.lowlevel import RunVar
from bs4.dammit import EncodingDetector

from ._branding import ua
from .page_content import absolute_link
from .proxy import proxy_server
from .security import (
    PinnedResolver,
    UnresolvedHostnameError,
    refuse_credentials,
    resolve_public_url_target,
    validate_public_url,
)
from .web_address import origin, own_words, parts_of, resolve, shown

PDF_CONTENT_TYPE = "application/pdf"
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 5
# Each PDF is read in a process of its own, this many at a time.
MAX_READERS = 2
# The memory that one of them may take, in MB. A book of 400 pages and 48 MB takes 360.
READER_MEMORY_MB = 768
_READER = Path(__file__).with_name("pdf_reader.py")
_reader_limit: RunVar[CapacityLimiter] = RunVar("pdf_reader_limit")
# How a complete PDF ends. An HTML page that quotes one still has tags to close.
_PDF_END = re.compile(rb"startxref\s+\d+\s+%%EOF[^<]*\Z")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_ACCEPT = "application/pdf,*/*;q=0.5"


class DocumentError(RuntimeError):
    """The address answered, but not with a document that can be read."""


class DocumentFetchError(DocumentError):
    """The file did not arrive, so nothing is known about what the address holds.

    *status* is the HTTP status when the host answered, and not with a file.
    *url* is the address that gave it, after redirects.
    """

    def __init__(self, message: str, status: Optional[int] = None, url: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.url = url


class UnsupportedDocumentFormatError(DocumentError):
    """The address is a document, and no format asked for can be made from one."""


class UnsupportedDocumentOptionError(DocumentError):
    """The address is a document, and the request wants to click or select in it."""


@dataclass(frozen=True)
class FetchedFile:
    url: str
    status: int
    body: bytes
    content_type: str = ""

    @property
    def text(self) -> str:
        """The body as text, in the encoding that the server or the page names."""
        named = re.search(r"charset=[\"']?([\w.:-]+)", self.content_type, re.IGNORECASE)
        encoding = named[1] if named else EncodingDetector.find_declared_encoding(self.body, is_html=True)
        try:
            return self.body.decode(encoding or "utf-8", "replace")
        except (LookupError, UnicodeError):  # No encoding has this name, or it is none for a page.
            return self.body.decode("utf-8", "replace")

    @property
    def is_pdf(self) -> bool:
        if self.body.startswith(b"%PDF-"):
            return True
        # Readers accept stray bytes before the header. A page that only mentions
        # the header does not end the way a PDF does.
        return b"%PDF-" in self.body[:1024] and bool(_PDF_END.search(self.body[-1024:]))


@dataclass(frozen=True)
class PdfText:
    markdown: str
    title: str
    page_count: int
    pages_without_text: list[int]
    links: list[str]


def looks_like_pdf_url(url: str) -> bool:
    return parts_of(url).path.lower().endswith(".pdf")


def _is_whole_file(status: int) -> bool:
    """206 is a part that nobody asked for. It can look like a complete, older PDF."""
    return 200 <= status < 300 and status != 206


async def fetch_file(
    url: str,
    *,
    timeout: float = 30.0,
    allow_private: bool = False,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    headers: Optional[dict[str, str]] = None,
    callers_headers: Optional[dict[str, str]] = None,
    proxy: Optional[dict[str, str]] = None,
    with_error_pages: bool = False,
    skip_tls_verification: bool = False,
) -> FetchedFile:
    """Download one file directly, or through an HTTP *proxy*.

    *headers* go to every site on the way. *callers_headers* can hold a secret
    under any name, so a redirect to another site does not get them.
    The body of an HTTP error is left out, unless *with_error_pages* asks for it.
    *skip_tls_verification* takes any certificate, also after a redirect, as a browser does.
    Raises DocumentFetchError when it does not arrive, DocumentError when it is
    a PDF over the size limit, and ValueError when a hop is not a public address.
    """
    try:
        visit = _follow(
            url, allow_private, max_bytes, headers or {"User-Agent": ua(), "Accept": _ACCEPT}, callers_headers or {}, proxy, with_error_pages,
            skip_tls_verification,
        )
        return await asyncio.wait_for(visit, timeout)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, UnresolvedHostnameError) as exc:
        raise DocumentFetchError(f"Could not download {shown(url)}: {own_words(exc)}") from exc


async def _connector_for(url: str, allow_private: bool, proxied: bool) -> aiohttp.TCPConnector:
    """A connector that goes only where the rules allow.

    A proxy looks the name up again by itself, so its address cannot be pinned.
    """
    if proxied:
        await validate_public_url(url, allow_private=allow_private)
        return aiohttp.TCPConnector()
    target = await resolve_public_url_target(url, allow_private=allow_private)
    return aiohttp.TCPConnector(resolver=PinnedResolver(target), family=socket.AF_UNSPEC)


async def _follow(
    url: str,
    allow_private: bool,
    max_bytes: int,
    headers: dict[str, str],
    callers_headers: dict[str, str],
    proxy: Optional[dict[str, str]],
    with_error_pages: bool,
    skip_tls_verification: bool,
) -> FetchedFile:
    through: dict[str, Any] = {"ssl": False} if skip_tls_verification else {}
    if proxy:
        through["proxy"] = proxy_server(proxy)
        if proxy.get("username"):
            through["proxy_auth"] = aiohttp.BasicAuth(proxy["username"], proxy.get("password") or "")
    for _ in range(MAX_REDIRECTS + 1):
        refuse_credentials(url)  # A redirect can bring them too.
        connector = await _connector_for(url, allow_private, bool(proxy))
        async with aiohttp.ClientSession(connector=connector, trust_env=False) as client:
            sent = {**headers, **callers_headers}
            async with client.get(url, headers=sent, allow_redirects=False, **through) as response:
                location = response.headers.get("Location")
                if response.status in _REDIRECT_STATUSES and location:
                    try:
                        before, url = url, resolve(location, url)
                    except ValueError as exc:
                        raise DocumentFetchError("The site redirects to an address that cannot be read") from exc
                    if origin(before) != origin(url):
                        callers_headers = {}
                    continue
                content_type = response.headers.get("Content-Type", "")
                if not (_is_whole_file(response.status) or with_error_pages):
                    # The status says enough. Reading on could only hide it.
                    return FetchedFile(url, response.status, b"", content_type)
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body += chunk
                    if len(body) > max_bytes:
                        problem = DocumentError if body.startswith(b"%PDF-") else DocumentFetchError
                        raise problem(f"Document is larger than {max_bytes // (1024 * 1024)} MB")
                return FetchedFile(url, response.status, bytes(body), content_type)
    raise DocumentFetchError(f"More than {MAX_REDIRECTS} redirects")


def _readers() -> CapacityLimiter:
    """The shared limit on worker processes, one for each event loop."""
    try:
        return _reader_limit.get()
    except LookupError:
        _reader_limit.set(CapacityLimiter(MAX_READERS))
        return _reader_limit.get()


async def _run_reader(body: bytes, timeout: float) -> dict[str, Any]:
    """Give the file to pdf_reader.py and return its answer.

    Waiting for a free reader counts toward the time limit too.
    """
    readers = _readers()
    started = time.monotonic()
    try:
        with fail_after(timeout):
            await readers.acquire()
    except TimeoutError as exc:
        raise DocumentError(f"No PDF reader was free within {timeout:.0f} seconds") from exc
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(_READER),
            str(READER_MEMORY_MB),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            answer, _ = await asyncio.wait_for(process.communicate(body), timeout - (time.monotonic() - started))
        except asyncio.TimeoutError as exc:
            raise DocumentError(f"PDF could not be read in {timeout:.0f} seconds") from exc
        finally:
            if process.returncode is None:
                process.kill()
                # wait() alone can hang: it needs the pipe to end, and nobody reads it now.
                await process.communicate()
    finally:
        readers.release()
    if process.returncode:
        raise DocumentError("The PDF reader stopped while it read this file")
    try:
        found = json.loads(answer)
    except ValueError:
        found = None
    if isinstance(found, dict):
        links, error = found.get("links"), found.get("error")
        if isinstance(error, str) and error:
            return found
        if (
            "error" not in found
            and isinstance(found.get("title"), str)
            and isinstance(links, list)
            and all(isinstance(link, str) for link in links)
        ):
            return found
    raise DocumentError("The PDF reader gave an answer of another shape")


async def read_pdf(body: bytes, url: str, *, timeout: float = 30.0) -> PdfText:
    """Return the text of a PDF with a heading for each page, so a caller can cite one.

    Raises DocumentError for a damaged or locked file, for one that needs too
    much memory, and for a scan with no text layer: an empty result would look
    like an empty document.
    """
    answer = await _run_reader(body, timeout)
    if "error" in answer:
        raise DocumentError(answer["error"])
    pages = answer.get("pages")
    if not isinstance(pages, list) or not all(isinstance(text, str) for text in pages):
        raise DocumentError("The PDF reader gave an answer of another shape")
    if not any(text.strip() for text in pages):
        raise DocumentError("The PDF reader found no text")
    markdown = "\n\n".join(
        f"## Page {number}\n\n{text or '[No text on this page]'}" for number, text in enumerate(pages, 1)
    )
    name = unquote(parts_of(url).path.rsplit("/", 1)[-1])
    links = [link for link in answer["links"] if absolute_link(link, "")]
    empty = [number for number, text in enumerate(pages, 1) if not text]
    return PdfText(markdown, answer["title"] or name, len(pages), empty, links)


async def fetch_pdf(
    url: str, *, timeout: float = 30.0, allow_private: bool = False, skip_tls_verification: bool = False
) -> Optional[tuple[FetchedFile, PdfText]]:
    """Fetch and read *url* when it is a PDF. None when it answers with anything else.

    An HTTP error is a DocumentFetchError. It does not say what the file is.
    """
    fetched = await fetch_file(
        url, timeout=timeout, allow_private=allow_private, skip_tls_verification=skip_tls_verification
    )
    if not _is_whole_file(fetched.status):
        raise DocumentFetchError(
            f"Could not download {shown(fetched.url)}: HTTP {fetched.status}", fetched.status, fetched.url
        )
    if not fetched.is_pdf:
        return None
    return fetched, await read_pdf(fetched.body, fetched.url, timeout=timeout)
