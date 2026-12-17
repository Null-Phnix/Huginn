"""What `huginn scrape` may write to disk, decided before it writes anything."""

from __future__ import annotations

import base64
import os
import secrets
from dataclasses import dataclass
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


def picture_bytes(screenshot: Optional[str]) -> Optional[bytes]:
    """The picture in a screenshot field, or None when it is empty, cut off or something else.

    The picture comes from our own browser, which sends PNG. So this looks for an
    accident and not for an attack: it reads the signature, the size in the header
    and the end marker, and it does not unpack the pixels.
    """
    try:
        body = base64.b64decode(screenshot or "", validate=True)
    except ValueError:
        return None
    begins = body.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    has_size = any(body[16:20]) and any(body[20:24])  # Width and height, four bytes each.
    return body if begins and has_size and body.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82") else None


def scrape_problem(
    data: ScrapeData, formats: list[OutputFormat], picture: Optional[bytes], *, needs_picture: bool
) -> Optional[str]:
    """Why this scrape is no success, or None.

    It must have reached the page, hold something of what was asked for, and hold a
    *picture* when *needs_picture*. Metadata comes with every result, so it is
    no answer to a request for something else beside it.
    """
    failure = scrape_failure(data)
    if failure:
        return failure[1]
    error = (data.metadata or {}).get("error")
    if error:
        return str(error)
    if data.screenshot and not picture:
        return "The screenshot is not a picture"
    if needs_picture and not picture:
        return "The page gave no picture"
    content = [fmt for fmt in formats if fmt in _FIELDS]
    # A page without links gives an empty list, and that is an answer.
    if content and all(getattr(data, _FIELDS[fmt]) in (None, "") for fmt in content):
        return f"The page gave nothing of what was asked for: {', '.join(fmt.value for fmt in content)}"
    return None


class TargetError(ValueError):
    """The result cannot go where the command says."""


@dataclass(frozen=True)
class Targets:
    """Where a result goes. Chosen before the scrape, and not looked up again after it."""

    text: Optional[Path]  # None is standard output.
    picture: Optional[Path]


def _is_special(path: Path) -> bool:
    """A pipe or a device such as /dev/stdout. It is written to, and never replaced."""
    return path.exists() and not path.is_file()


def followed(path: str) -> Path:
    """The file that *path* leads to. A special file keeps its name, because it may have no other."""
    named = Path(path)
    return named if _is_special(named) else named.resolve()


def choose_targets(out: str, url: str, *, wants_picture: bool) -> Targets:
    """The files for *out*, with links followed. Raises TargetError when text would land in a picture."""
    text = followed(out) if out not in ("", "-") else None
    if text and (_is_picture_name(out) or _is_picture_name(text.name)):
        if not wants_picture:
            raise TargetError(f"{out} is a picture. Add screenshot to -f, or use another name")
        return Targets(None, text)
    if not wants_picture:
        return Targets(text, None)
    picture = followed(picture_name(url))
    if text and (text == picture or (text.exists() and picture.exists() and text.samefile(picture))):
        raise TargetError(f"The picture goes to {picture_name(url)}, and that is the same file as {out}")
    return Targets(text, picture)


def write_text(target: Path, text: str) -> None:
    """Write to a file that choose_targets() gave."""
    # It followed every link to a file, so one in this place now was put there during the scrape.
    # A pipe such as /dev/stdout may still be reached by a link.
    no_link = 0 if target.is_symlink() and not target.is_file() else getattr(os, "O_NOFOLLOW", 0)
    with open(target, "w", encoding="utf-8", opener=lambda path, flags: os.open(path, flags | no_link, 0o666)) as file:
        file.write(text)


def replace_picture(target: Path, body: bytes) -> None:
    """Put a new picture in the place of the old one in one step. After a failure the old one is as it was."""
    if _is_special(target):
        target.write_bytes(body)
        return
    old_mode = target.stat().st_mode & 0o777 if target.exists() else None
    if old_mode is not None and not os.access(target, os.W_OK):
        # Moving a file here needs no right to write the old one, so it is asked for.
        raise PermissionError(f"{target} is read-only")
    beside = target.with_name(f".{secrets.token_hex(8)}.part")
    # Never open to more people than the picture will be. A new one gets the rights of any new file.
    handle = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if old_mode is None else old_mode)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
            if old_mode is not None:
                os.fchmod(file.fileno(), old_mode)  # The umask may have taken some away.
        os.replace(beside, target)
    except BaseException:
        beside.unlink(missing_ok=True)
        raise


def picture_name(url: str) -> str:
    """The file for a picture that got no name. Never a user name or password."""
    parts = web_parts(url)
    if parts is None:
        return "screenshot.png"
    host = (parts.hostname or "").replace(":", "_")
    return f"{host}_{parts.port}.png" if parts.port else f"{host}.png"
