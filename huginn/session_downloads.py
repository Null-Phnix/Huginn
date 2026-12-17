"""Files a StarSearch browser session downloaded, read in checked pieces.

StarSearch keeps a session's downloads in the session's profile and hands them
out in base64 pieces of at most 8 MB (`get_download`). Huginn streams them to
the caller one piece at a time, so it never holds a whole file. Every piece is
checked against the first one, because a piece that does not fit would put
wrong bytes in the middle of a file that still looks whole.

The file names come from web pages. They are data: never a path here, and only
sent in a header after encoding.
"""

from __future__ import annotations

import base64
import binascii
import re
import urllib.parse
from typing import Any

# StarSearch's own limit for one piece (`PIECE_BYTES` in daemon/src/downloads.rs).
PIECE_BYTES = 8 * 1024 * 1024

# The first StarSearch with list_downloads and get_download.
STARSEARCH_DOWNLOADS_VERSION = "StarSearch commit 5e83fc3 (forge change 949)"

_UNSAFE_IN_QUOTED_NAME = re.compile(r"[^A-Za-z0-9._ ()-]")
_FALLBACK_NAME_CHARS = 150


class PieceError(ValueError):
    """A piece of a download that does not fit the file it belongs to."""


class DownloadIncompleteError(PieceError):
    """The browser is still writing the file."""


def is_unknown_command(error: Exception) -> bool:
    """True when the daemon did not know the command: it is older than downloads.

    An older daemon fails to parse the command and answers
    ``ParseError: unknown variant `list_downloads```.
    """
    message = str(error)
    return "ParseError" in message and "unknown variant" in message


def checked_name(name: str) -> str:
    """The name, if it can be one plain file name. Raises ValueError if not.

    StarSearch checks the name again; this only refuses what can never be a
    file there, before a browser is asked.
    """
    if not name or name in {".", ".."} or "/" in name or "\0" in name:
        raise ValueError("name must be one file name from the session's download list")
    return name


def checked_files(result: Any) -> list[dict[str, Any]]:
    """The file list of a `list_downloads` answer. Raises ValueError on any other shape."""
    files = result.get("files") if isinstance(result, dict) else None
    if not isinstance(files, list):
        raise ValueError("StarSearch list_downloads returned no file list")
    checked = []
    for entry in files:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or type(entry.get("size")) is not int
            or entry["size"] < 0
            or not isinstance(entry.get("complete"), bool)
        ):
            raise ValueError("StarSearch list_downloads returned an invalid file entry")
        checked.append(
            {"name": entry["name"], "size": entry["size"], "complete": entry["complete"]}
        )
    return checked


def checked_piece(piece: Any, *, name: str, offset: int, size: int | None) -> tuple[bytes, int, bool]:
    """The bytes of one `get_download` piece, with the file's size and whether it is the last.

    `size` is the size the first piece gave, or None for the first piece.
    Raises PieceError when the piece is for another file or another offset,
    when the size changed, when the file is not finished, or when the bytes
    and the `last` flag disagree with the size.
    """
    if not isinstance(piece, dict):
        raise PieceError("StarSearch get_download returned no piece")
    if piece.get("name") != name or piece.get("offset") != offset:
        raise PieceError(
            f"asked for {name!r} at offset {offset}, "
            f"got {piece.get('name')!r} at offset {piece.get('offset')!r}"
        )
    piece_size = piece.get("size")
    if type(piece_size) is not int or piece_size < 0:
        raise PieceError("the piece has no valid file size")
    if size is not None and piece_size != size:
        raise PieceError(f"the file changed size while it was read: {size} then {piece_size}")
    if piece.get("complete") is not True:
        raise DownloadIncompleteError("the file is still downloading")
    data = piece.get("data")
    if not isinstance(data, str):
        raise PieceError("the piece has no data")
    try:
        chunk = base64.b64decode(data, validate=True)
    except binascii.Error as exc:
        raise PieceError(f"the piece is not valid base64: {exc}") from exc
    end = offset + len(chunk)
    if len(chunk) > PIECE_BYTES or end > piece_size:
        raise PieceError(f"the piece runs to byte {end}, past the file's {piece_size} bytes")
    is_last = piece.get("last")
    if is_last is not (end == piece_size):
        raise PieceError(f"the piece ends at byte {end} of {piece_size} and says last={is_last!r}")
    if not chunk and not is_last:
        # The reader would ask for the same offset forever.
        raise PieceError(f"the piece at byte {offset} is empty before the end of the file")
    return chunk, piece_size, is_last


def content_disposition(name: str) -> str:
    """An attachment header that carries a page's file name safely.

    The quoted name keeps only plain ASCII letters, digits and a few marks, so
    no quote, backslash, line break or path survives in it. The full name goes
    in `filename*`, percent-encoded as RFC 6266 and RFC 8187 ask.
    """
    fallback = _UNSAFE_IN_QUOTED_NAME.sub("_", name)[:_FALLBACK_NAME_CHARS].strip(" .")
    encoded = urllib.parse.quote(name, safe="", errors="replace")
    return f"attachment; filename=\"{fallback or 'download'}\"; filename*=UTF-8''{encoded}"
