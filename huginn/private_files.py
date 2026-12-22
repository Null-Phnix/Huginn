"""The data folder and the database, kept for the user who runs Huginn.

Schedules hold headers and cookies as they were given, because each run sends them.
"""

import contextlib
import logging
import os
import re
import shlex
import stat
from typing import Optional, Tuple, Union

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


def keep_private(db_path: str) -> Optional[Tuple[int, int]]:
    """Make the database when it is missing, and let only its owner read it. Returns which file it is.

    Raises HuginnRuntimeError when it is anything but a regular file of this user. This does not stop somebody who can
    write to the folder: that is what the closed folder is for.
    """
    if db_path == ":memory:":
        return None
    try:
        os.close(os.open(db_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    for beside in ("-wal", "-shm", "-journal"):  # SQLite gives them the permissions of the database.
        with contextlib.suppress(FileNotFoundError):
            _close_to_others(f"{db_path}{beside}")
    return _close_to_others(db_path)


def _close_to_others(path: str) -> Tuple[int, int]:
    found = os.lstat(path)
    if not stat.S_ISREG(found.st_mode):
        what = "a link" if stat.S_ISLNK(found.st_mode) else "no regular file"
        raise HuginnRuntimeError(f"{path} is {what}. Huginn keeps its data only in a file of its own")
    if found.st_nlink > 1:  # Each name has a lock of its own, so two servers could use the one file.
        raise HuginnRuntimeError(
            f"{path} has {found.st_nlink} names (hard links), and each could be used by another server. "
            "Copy it, and put the copy in its place"
        )
    if os.name != "nt":  # Windows has no such owner and permissions.
        if found.st_uid != os.geteuid():
            raise HuginnRuntimeError(
                f"{path} belongs to the user with the number {found.st_uid}, and Huginn runs as {os.geteuid()}. "
                "Run it as that user, or give the file to this one with chown"
            )
        if found.st_mode & 0o077:
            try:
                os.chmod(path, 0o600)
            except OSError as exc:  # Some drives have no permissions.
                logger.warning("Other users of this machine may read %s, and its permissions could not be changed (%s)", path, type(exc).__name__)
    return found.st_dev, found.st_ino
