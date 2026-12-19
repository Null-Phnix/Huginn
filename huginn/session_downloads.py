"""Files a StarSearch browser session downloaded, read in checked pieces.

StarSearch keeps a session's downloads in a folder of the session's own, each
under the id Chromium gave the download, and hands them out in base64 pieces
of at most 8 MB (`get_download`). Huginn streams them to the caller one piece
at a time, so it never holds a whole file. Every piece is checked against the
first one, because a piece that does not fit would put wrong bytes in the
middle of a file that still looks whole.

A download is named by its id, here and in StarSearch. The file name a page
suggested comes only with the answer to the visit that began the download
(`download.began`). It is data from a page: Huginn passes it on as JSON and
never puts it in a path or in a header.
"""

from __future__ import annotations

import base64
import re
from typing import Any

from .errors import HuginnValueError, text_of

# StarSearch's own limit for one piece (`PIECE_BYTES` in daemon/src/downloads.rs).
PIECE_BYTES = 8 * 1024 * 1024

# The first StarSearch whose downloads are named by id and listed by `began`.
STARSEARCH_DOWNLOADS_VERSION = "StarSearch commit 307c10d (forge change 991)"

# An id as Chromium makes one for a download, and as StarSearch checks it.
_DOWNLOAD_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# StarSearch cuts a suggested file name to 255 bytes of UTF-8.
_SUGGESTED_NAME_BYTES = 255


class PieceError(ValueError):
    """A piece of a download that does not fit the file it belongs to."""


# `_response_error` in starsearch_scrape writes "StarSearch <cmd> failed: <Category>[: detail]".
_DAEMON_CATEGORY = re.compile(r"StarSearch \S+ failed: ([A-Za-z]+)(?::|$)")


def daemon_category(error: Exception) -> str | None:
    """The daemon's error category, read from the start of its message only.

    The detail after it can hold a URL or a file name from a page, so it is
    never searched. None when the error did not come from the daemon.
    """
    match = _DAEMON_CATEGORY.match(text_of(error))
    return match.group(1) if match else None


def is_unknown_command(error: Exception) -> bool:
    """True when the daemon did not know the command: it is older than downloads.

    An older daemon fails to parse the command and answers
    ``ParseError: unknown variant `list_downloads```.
    """
    return daemon_category(error) == "ParseError" and "unknown variant" in text_of(error)


def is_download_id(value: object) -> bool:
    """True when `value` is a download id: nothing before it and nothing after."""
    return isinstance(value, str) and _DOWNLOAD_ID.fullmatch(value) is not None


def checked_id(download_id: str) -> str:
    """The id, if it is one. Raises ValueError if not.

    StarSearch checks the id again; this refuses what can never name a
    download there, before a browser is asked.
    """
    if not is_download_id(download_id):
        raise HuginnValueError("download_id must be an id from the session's download list")
    return download_id


def checked_downloads(result: Any) -> list[dict[str, Any]]:
    """The downloads of a `list_downloads` answer. Raises ValueError on any other shape."""
    downloads = result.get("downloads") if isinstance(result, dict) else None
    if not isinstance(downloads, list):
        raise HuginnValueError("StarSearch list_downloads returned no list of downloads")
    checked = []
    for entry in downloads:
        if (
            not isinstance(entry, dict)
            or not is_download_id(entry.get("id"))
            or type(entry.get("size")) is not int
            or entry["size"] < 0
            or not isinstance(entry.get("complete"), bool)
        ):
            raise HuginnValueError("StarSearch list_downloads returned an invalid download")
        checked.append({"id": entry["id"], "size": entry["size"], "complete": entry["complete"]})
    return checked


def checked_began(result: Any) -> None:
    """Check the downloads a visit lists as begun. Raises ValueError on any other shape.

    A `navigate` that became a download answers with `download.began`: the
    downloads that began in the tab right after the visit, each with its id
    and the file name a page suggested. A result with no `download` is a
    page's, and is not looked at.
    """
    if not isinstance(result, dict) or "download" not in result:
        return
    download = result["download"]
    began = download.get("began") if isinstance(download, dict) else None
    if not isinstance(began, list):
        raise HuginnValueError("StarSearch navigate returned a download with no list of what began")
    for entry in began:
        if (
            not isinstance(entry, dict)
            or not _is_suggested_name(entry.get("suggested_filename"))
            or not is_download_id(entry.get("id"))
        ):
            raise HuginnValueError("StarSearch navigate returned an invalid begun download")


def _is_suggested_name(value: object) -> bool:
    """Whether this is a suggested file name as StarSearch gives one: text of at most 255 bytes."""
    if not isinstance(value, str):
        return False
    try:
        return len(value.encode("utf-8")) <= _SUGGESTED_NAME_BYTES
    except UnicodeEncodeError:
        # Half of a surrogate pair. StarSearch cannot send one, and it cannot go into an answer.
        return False


def checked_piece(
    piece: Any, *, download_id: str, offset: int, size: int | None
) -> tuple[bytes, int, bool]:
    """The bytes of one `get_download` piece, with the file's size and whether it is the last.

    `size` is the size the first piece gave, or None for the first piece.
    Raises PieceError when the piece is of another download or another
    offset, when the size changed, or when the bytes and the `last` flag
    disagree with the size. StarSearch sends no piece of a download that is
    not complete: it answers `DownloadNotComplete`.
    """
    if not isinstance(piece, dict):
        raise PieceError("StarSearch get_download returned no piece")
    # `type(...) is int`: False and 0.0 are equal to 0, and True to 1.
    same_offset = type(piece.get("offset")) is int and piece["offset"] == offset
    if piece.get("id") != download_id or not same_offset:
        raise PieceError("the piece is of another download or another offset")
    piece_size = piece.get("size")
    if type(piece_size) is not int or piece_size < 0:
        raise PieceError("the piece has no valid file size")
    if size is not None and piece_size != size:
        raise PieceError(f"the file changed size while it was read: {size} then {piece_size}")
    data = piece.get("data")
    if not isinstance(data, str):
        raise PieceError("the piece has no data")
    try:
        chunk = base64.b64decode(data, validate=True)
    except ValueError as exc:  # binascii.Error, and ValueError for non-ASCII text
        raise PieceError("the piece is not valid base64") from exc
    end = offset + len(chunk)
    if len(chunk) > PIECE_BYTES or end > piece_size:
        raise PieceError(f"the piece runs to byte {end}, past the file's {piece_size} bytes")
    is_last = piece.get("last")
    if is_last is not (end == piece_size):
        raise PieceError(f"the piece ends at byte {end} of {piece_size}, and its last flag does not fit that")
    if not chunk and not is_last:
        # The reader would ask for the same offset forever.
        raise PieceError(f"the piece at byte {offset} is empty before the end of the file")
    return chunk, piece_size, is_last


def content_disposition(download_id: str) -> str:
    """An attachment header that names the file by its download id.

    The id is checked first, so the header holds hex digits and dashes and
    nothing a page wrote.
    """
    return f'attachment; filename="{checked_id(download_id)}"'
