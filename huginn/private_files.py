"""The data folder and the database, kept for the user who runs Huginn.

Schedules hold headers and cookies as they were given, because each run sends them.
"""

import logging
import os
import re
import shlex
import stat
from typing import Optional, Union

from .errors import HuginnRuntimeError

logger = logging.getLogger(__name__)

# Folders that programs and other users need, on Linux and on macOS. To close one can stop the system.
_SYSTEM_FOLDER = re.compile(
    r"/|(/private)?(/(usr|etc|bin|sbin|lib\w*|boot|dev|proc|sys|System|Library|Applications)(/.*)?"
    r"|/(tmp|var|run|home|opt|srv|mnt|media|private|Users|Volumes)|/var/[^/]+)"
)


def make_folder(path: Union[str, "os.PathLike[str]"]) -> None:
    """Make a folder that only its owner can open, and the same for each one above it that is missing. One that exists stays as it is."""
    path = os.fspath(path)
    if not path or os.path.isdir(path):
        return
    make_folder(os.path.dirname(path.rstrip("/")))
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        if not os.path.isdir(path):  # Else another process was faster, or the path ends with "/.".
            raise


def make_own_folder(path: Union[str, "os.PathLike[str]"]) -> None:
    """Make a folder for Huginn's data. One that exists can hold more than that, so it is not changed, and the log says who can open it."""
    make_folder(path)
    if os.name == "nt":
        return
    folder = os.path.realpath(path)
    found = os.stat(folder)
    if not found.st_mode & 0o077:
        return
    if found.st_uid != os.geteuid() or found.st_mode & stat.S_ISVTX or _SYSTEM_FOLDER.fullmatch(folder):
        logger.warning(
            "Other users of this machine can open the folder %s, and it is not Huginn's alone. "
            "Give Huginn a folder of its own with HUGINN_DATA_DIR", folder,
        )
        return
    # The command has a line of its own with nothing behind it, because people copy it.
    logger.warning(
        "Other users of this machine can open the folder %s. If others need it, give Huginn a folder of its own with "
        "HUGINN_DATA_DIR. If only Huginn uses it, close it with this command:\nchmod 700 %s", folder, shlex.quote(folder),
    )


def keep_private(db_path: str) -> None:
    """Let only the owner read a database. SQLite gives the files that it makes beside it the same permissions."""
    if db_path == ":memory:":
        return
    try:
        os.close(os.open(db_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        return
    except FileExistsError:
        if not os.path.exists(db_path):
            raise HuginnRuntimeError(f"The database {db_path} is a link to a file that does not exist. Remove the link, or make that file") from None
    for path in (db_path, f"{db_path}-wal", f"{db_path}-shm", f"{db_path}-journal"):
        _close_to_others(path)


def _close_to_others(path: str) -> None:
    """Take the access of other users away from a file of ours. Any other stays as it is, and the log says so."""
    if os.name == "nt":  # It has no such permissions.
        return
    try:
        if not stat.S_IMODE(os.stat(path).st_mode) & 0o077:
            return  # Also so that it is not opened: closing it would end the locks that SQLite has on it.
        why = _change_ours(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        why = type(exc).__name__
    if why:
        logger.warning("Other users of this machine may read %s, and its permissions could not be changed (%s)", path, why)


def _change_ours(path: str) -> Optional[str]:
    """Close a file that belongs to this user. Otherwise returns why not.

    What is looked at is what is changed, also when somebody puts a link in its place meanwhile.
    """
    if os.path.islink(path):
        return "it is a link"
    opened = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        found = os.fstat(opened)
        if not stat.S_ISREG(found.st_mode):
            return "it is no regular file"
        if found.st_uid != os.geteuid():
            return "it belongs to another user"
        os.fchmod(opened, 0o600)
        return None
    finally:
        os.close(opened)
