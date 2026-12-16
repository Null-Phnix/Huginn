"""Fetch a document that the browser cannot show as a page, and read its text.

Chromium opens a PDF in a viewer with no HTML, so the browser path returns an
empty page. This module gets the file itself. Every redirect hop is checked and
pinned to a public address, as webhook delivery does.
"""

from __future__ import annotations

import asyncio
import socket
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
import fitz

from .security import PinnedResolver, resolve_public_url_target

PDF_CONTENT_TYPE = "application/pdf"
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_HEADERS = {
    "User-Agent": "Huginn/Bot (+https://huginn.dev/bot)",
    "Accept": "application/pdf,*/*;q=0.5",
}


class DocumentError(RuntimeError):
    """The address answered, but not with a document that can be read."""


@dataclass(frozen=True)
class FetchedFile:
    url: str
    status: int
    body: bytes

    @property
    def is_pdf(self) -> bool:
        # The header may follow a few stray bytes, so readers search the first 1,024.
        return b"%PDF-" in self.body[:1024]


@dataclass(frozen=True)
class PdfText:
    markdown: str
    title: str
    page_count: int
    pages_without_text: list[int]


def looks_like_pdf_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


async def fetch_file(
    url: str,
    *,
    timeout: float = 30.0,
    allow_private: bool = False,
    max_bytes: int = MAX_DOCUMENT_BYTES,
) -> FetchedFile:
    """Download one file directly. Raises DocumentError when it is too large
    or redirects too often, and ValueError when a hop is not a public address."""
    return await asyncio.wait_for(_follow(url, allow_private, max_bytes), timeout)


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
                        raise DocumentError(
                            f"Document is larger than {max_bytes // (1024 * 1024)} MB"
                        )
                return FetchedFile(url, response.status, bytes(body))
    raise DocumentError(f"More than {MAX_REDIRECTS} redirects")


def read_pdf(body: bytes, url: str) -> PdfText:
    """Return the text of a PDF with a heading for each page, so a caller can cite one.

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
        title = ((document.metadata or {}).get("title") or "").strip()
    empty = [number for number, text in enumerate(pages, 1) if not text]
    if len(empty) == len(pages):
        raise DocumentError(f"PDF has {len(pages)} pages and no text layer (a scan)")
    markdown = "\n\n".join(
        f"## Page {number}\n\n{text}" for number, text in enumerate(pages, 1) if text
    )
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    return PdfText(markdown, title or name, len(pages), empty)


async def fetch_pdf(
    url: str, *, timeout: float = 30.0, allow_private: bool = False
) -> Optional[tuple[FetchedFile, PdfText]]:
    """Fetch and read *url* when it is a PDF. None when it answers with anything else."""
    fetched = await fetch_file(url, timeout=timeout, allow_private=allow_private)
    if fetched.status >= 400 or not fetched.is_pdf:
        return None
    return fetched, await asyncio.to_thread(read_pdf, fetched.body, fetched.url)
