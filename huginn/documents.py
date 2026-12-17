"""Fetch a document that the browser cannot show as a page, and read its text.

Chromium opens a PDF in a viewer with no HTML, so the browser path returns an
empty page. This module gets the file itself. Every redirect hop is checked and
pinned to a public address, as webhook delivery does.
"""

from __future__ import annotations

import asyncio
import re
import socket
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
import fitz
from anyio import BrokenWorkerProcess, CapacityLimiter, to_process
from anyio.lowlevel import RunVar

from .security import PinnedResolver, UnresolvedHostnameError, resolve_public_url_target

PDF_CONTENT_TYPE = "application/pdf"
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 5
# PyMuPDF must not run on two threads of one process, and a broken file can
# crash it. So each PDF is read in a worker process, this many at a time.
MAX_READERS = 2
_reader_limit: RunVar[CapacityLimiter] = RunVar("pdf_reader_limit")
# How a complete PDF ends. An HTML page that quotes one still has tags to close.
_PDF_END = re.compile(rb"startxref\s+\d+\s+%%EOF[^<]*\Z")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_HEADERS = {
    "User-Agent": "Huginn/Bot (+https://huginn.dev/bot)",
    "Accept": "application/pdf,*/*;q=0.5",
}


class DocumentError(RuntimeError):
    """The address answered, but not with a document that can be read."""


class DocumentFetchError(DocumentError):
    """The file did not arrive, so nothing is known about what the address holds."""


class UnsupportedDocumentFormatError(DocumentError):
    """The address is a document, and no format asked for can be made from one."""


@dataclass(frozen=True)
class FetchedFile:
    url: str
    status: int
    body: bytes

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
    return urlparse(url).path.lower().endswith(".pdf")


async def fetch_file(
    url: str,
    *,
    timeout: float = 30.0,
    allow_private: bool = False,
    max_bytes: int = MAX_DOCUMENT_BYTES,
) -> FetchedFile:
    """Download one file directly.

    Raises DocumentFetchError when it does not arrive, DocumentError when it is
    a PDF over the size limit, and ValueError when a hop is not a public address.
    """
    try:
        return await asyncio.wait_for(_follow(url, allow_private, max_bytes), timeout)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, UnresolvedHostnameError) as exc:
        raise DocumentFetchError(f"Could not download {url}: {type(exc).__name__}: {exc}") from exc


async def _follow(url: str, allow_private: bool, max_bytes: int) -> FetchedFile:
    for _ in range(MAX_REDIRECTS + 1):
        target = await resolve_public_url_target(url, allow_private=allow_private)
        connector = aiohttp.TCPConnector(
            resolver=PinnedResolver(target), family=socket.AF_UNSPEC
        )
        async with aiohttp.ClientSession(connector=connector, trust_env=False) as client:
            async with client.get(url, headers=_HEADERS, allow_redirects=False) as response:
                location = response.headers.get("Location")
                if response.status in _REDIRECT_STATUSES and location:
                    url = urljoin(url, location)
                    continue
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body += chunk
                    if len(body) > max_bytes:
                        problem = DocumentError if body.startswith(b"%PDF-") else DocumentFetchError
                        raise problem(f"Document is larger than {max_bytes // (1024 * 1024)} MB")
                return FetchedFile(url, response.status, bytes(body))
    raise DocumentFetchError(f"More than {MAX_REDIRECTS} redirects")


def read_pdf(body: bytes, url: str) -> PdfText:
    """Return the text of a PDF with a heading for each page, so a caller can cite one.

    Call it through fetch_pdf: PyMuPDF must not run on two threads of one process.

    Raises DocumentError for a damaged or locked file, and for a scan with no
    text layer: an empty result would look like an empty document.
    """
    try:
        document = fitz.open(stream=body, filetype="pdf")
    except (RuntimeError, ValueError) as exc:
        raise DocumentError("PDF is damaged and cannot be opened") from exc
    with document:
        if document.needs_pass:
            raise DocumentError("PDF is locked with a password")
        flags = fitz.TEXTFLAGS_TEXT | fitz.TEXT_DEHYPHENATE
        pages = [page.get_text("text", flags=flags).strip() for page in document]
        addresses = (link.get("uri") or "" for page in document for link in page.get_links())
        links = list(dict.fromkeys(a for a in addresses if a.startswith(("http://", "https://", "mailto:"))))
        title = ((document.metadata or {}).get("title") or "").strip()
    empty = [number for number, text in enumerate(pages, 1) if not text]
    if len(empty) == len(pages):
        raise DocumentError(f"PDF has {len(pages)} pages and no text layer (a scan)")
    markdown = "\n\n".join(
        f"## Page {number}\n\n{text or '[No text on this page]'}" for number, text in enumerate(pages, 1)
    )
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    return PdfText(markdown, title or name, len(pages), empty, links)


def _readers() -> CapacityLimiter:
    """The shared limit on worker processes, one for each event loop."""
    try:
        return _reader_limit.get()
    except LookupError:
        _reader_limit.set(CapacityLimiter(MAX_READERS))
        return _reader_limit.get()


async def _read_apart(body: bytes, url: str, timeout: float) -> PdfText:
    """Run read_pdf in a worker process, and stop that process at the time limit."""
    try:
        return await asyncio.wait_for(
            to_process.run_sync(read_pdf, body, url, cancellable=True, limiter=_readers()), timeout
        )
    except asyncio.TimeoutError as exc:
        raise DocumentError(f"PDF could not be read in {timeout:.0f} seconds") from exc
    except BrokenWorkerProcess as exc:
        raise DocumentError("The PDF reader stopped while it read this file") from exc


async def fetch_pdf(
    url: str, *, timeout: float = 30.0, allow_private: bool = False
) -> Optional[tuple[FetchedFile, PdfText]]:
    """Fetch and read *url* when it is a PDF. None when it answers with anything else."""
    fetched = await fetch_file(url, timeout=timeout, allow_private=allow_private)
    if fetched.status >= 400 or not fetched.is_pdf:
        return None
    return fetched, await _read_apart(fetched.body, fetched.url, timeout)
