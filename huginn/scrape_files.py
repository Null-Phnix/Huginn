"""What `huginn scrape` may write to disk, decided before it writes anything."""

from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path
from typing import Optional

from .models import OutputFormat, ScrapeData
from .utils import scrape_failure

_FIELDS = {
    OutputFormat.MARKDOWN: "markdown",
    OutputFormat.HTML: "html",
    OutputFormat.RAW_HTML: "raw_html",
    OutputFormat.LINKS: "links",
    OutputFormat.SCREENSHOT: "screenshot",
}
# How a whole picture file begins and ends.
_PICTURES = ((b"\x89PNG\r\n\x1a\n", b"IEND\xaeB`\x82"), (b"\xff\xd8\xff", b"\xff\xd9"))


def is_picture_name(path: str) -> bool:
    return path.lower().endswith((".png", ".jpg", ".jpeg"))


def picture_bytes(screenshot: Optional[str]) -> Optional[bytes]:
    """The picture in a screenshot field, or None when it holds no whole PNG or JPEG."""
    try:
        body = base64.b64decode(screenshot or "", validate=True)
    except ValueError:
        return None
    whole = any(body.startswith(start) and body.endswith(end) for start, end in _PICTURES)
    return body if whole else None


def scrape_problem(data: ScrapeData, formats: list[OutputFormat], *, needs_picture: bool) -> Optional[str]:
    """Why this scrape is no success, or None.

    It must have reached the page, hold something of what was asked for, and hold a
    real picture when *needs_picture*.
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


def replace_file(path: str, body: bytes) -> None:
    """Write a file beside *path* and move it there, so the old one stays until the new one is whole."""
    target = Path(path).resolve()  # A link keeps pointing at the file.
    if target.exists() and not target.is_file():
        target.write_bytes(body)  # /dev/stdout and the like cannot be replaced.
        return
    handle, beside = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
        if target.exists():
            mode = target.stat().st_mode & 0o777
        else:
            os.umask(umask := os.umask(0))
            mode = 0o666 & ~umask  # What an ordinary new file gets.
        os.chmod(beside, mode)
        os.replace(beside, target)
    except BaseException:
        os.unlink(beside)
        raise
