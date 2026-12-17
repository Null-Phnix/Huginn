"""What `huginn scrape` may write to disk, decided before it writes anything."""

from __future__ import annotations

import base64
import contextlib
import os
import secrets
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Optional

from .models import OutputFormat, ScrapeData
from .utils import scrape_failure
from .web_address import web_parts

_FIELDS = {
    OutputFormat.MARKDOWN: "markdown",
    OutputFormat.HTML: "html",
    OutputFormat.RAW_HTML: "raw_html",
    OutputFormat.LINKS: "links",
    OutputFormat.SCREENSHOT: "screenshot",
}


def _is_picture_name(path: str) -> bool:
    return path.lower().endswith((".png", ".jpg", ".jpeg"))


def _is_whole_png(body: bytes) -> bool:
    """Every block is there, its checksum fits, and the pixels can be unpacked."""
    place, kinds, pixels = 8, [], []
    while place < len(body):
        size = int.from_bytes(body[place : place + 4], "big")
        block = body[place + 4 : place + 8 + size]
        check = body[place + 8 + size : place + 12 + size]
        if len(check) != 4 or zlib.crc32(block) != int.from_bytes(check, "big"):
            return False
        kinds.append(block[:4])
        if block[:4] == b"IDAT":
            pixels.append(block[4:])
        place += 12 + size
    if not kinds or kinds[0] != b"IHDR" or kinds[-1] != b"IEND":
        return False
    try:
        return bool(zlib.decompress(b"".join(pixels)))
    except zlib.error:
        return False


def picture_bytes(screenshot: Optional[str]) -> Optional[bytes]:
    """The picture in a screenshot field, or None when it holds no whole PNG.

    StarSearch and Playwright both send PNG.
    """
    try:
        body = base64.b64decode(screenshot or "", validate=True)
    except ValueError:
        return None
    return body if body.startswith(b"\x89PNG\r\n\x1a\n") and _is_whole_png(body) else None


def scrape_problem(data: ScrapeData, formats: list[OutputFormat], *, needs_picture: bool) -> Optional[str]:
    """Why this scrape is no success, or None.

    It must have reached the page, hold something of what was asked for, and hold a
    real picture when *needs_picture*. Metadata comes with every result, so it is
    no answer to a request for something else beside it.
    """
    failure = scrape_failure(data)
    if failure:
        return failure[1]
    error = (data.metadata or {}).get("error")
    if error:
        return str(error)
    if data.screenshot and picture_bytes(data.screenshot) is None:
        return "The screenshot is not a picture"
    if needs_picture and not data.screenshot:
        return "The page gave no picture"
    content = [fmt for fmt in formats if fmt in _FIELDS]
    # A page without links gives an empty list, and that is an answer.
    if content and all(getattr(data, _FIELDS[fmt]) in (None, "") for fmt in content):
        return f"The page gave nothing of what was asked for: {', '.join(fmt.value for fmt in content)}"
    return None


@contextlib.contextmanager
def replacement(path: str, body: bytes) -> Iterator[None]:
    """Put *body* in the place of the file at *path* when the block ends well.

    The whole new file is written beside the old one first. After any failure, in
    here or in the block, the old file is as it was.
    """
    target = Path(path).resolve()  # A link keeps pointing at the file.
    old = target.exists()
    if old and not target.is_file():
        yield
        target.write_bytes(body)  # /dev/stdout and the like cannot be replaced.
        return
    if old and not os.access(target, os.W_OK):
        # Moving a file here needs no right to write the old one, so it is asked for.
        raise PermissionError(f"{target} is read-only")
    beside = target.with_name(f".{secrets.token_hex(8)}.part")
    # A new file gets the rights that every new file gets.
    handle = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
            if old:
                os.fchmod(file.fileno(), target.stat().st_mode & 0o777)
        yield
        os.replace(beside, target)
    except BaseException:
        beside.unlink(missing_ok=True)
        raise


def is_picture_target(path: str) -> bool:
    """Does *path* name a picture, or is it a link to a file that does?"""
    if path in ("", "-"):
        return False
    return _is_picture_name(path) or _is_picture_name(str(Path(path).resolve()))


def picture_name(url: str) -> str:
    """The file for a picture that got no name. Never a user name or password."""
    parts = web_parts(url)
    if parts is None:
        return "screenshot.png"
    host = (parts.hostname or "").replace(":", "_")
    return f"{host}_{parts.port}.png" if parts.port else f"{host}.png"
