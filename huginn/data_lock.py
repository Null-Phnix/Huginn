"""One server for each database.

A server that starts ends the jobs that a crash cut off. With a second server on
the same database those would be the jobs that the first one runs right now.
"""

import logging
import os
import stat
from typing import Optional

from .errors import HuginnRuntimeError
from .private_files import make_folder

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

logger = logging.getLogger(__name__)


def lock_database(db_path: str) -> Optional[int]:
    """Keep other servers off this database until the returned file is closed, or this process ends.

    Raises HuginnRuntimeError when another server has it. None where files cannot be locked.
    The command line does not ask for the lock: it may read beside a server.
    """
    path = f"{db_path}.lock"
    make_folder(os.path.dirname(path))
    # Reading is enough for a lock, so a file made by another user, such as root in a container, will do.
    # Without blocking, because opening a pipe would wait for its other end.
    file = os.open(path, os.O_RDONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o644)
    if not stat.S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        raise HuginnRuntimeError(f"{path} is no regular file, so it cannot lock the database. Remove it")
    try:
        if fcntl is None:
            raise OSError("this system has no flock")
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return file
    except (BlockingIOError, PermissionError) as exc:
        os.close(file)
        raise HuginnRuntimeError(
            f"Another Huginn runs with the database {db_path}. Stop it first, or give this one its own HUGINN_DATA_DIR"
        ) from exc
    except OSError:
        os.close(file)
        logger.warning("The drive of %s has no file locks. Make sure that only one Huginn uses it", db_path)
        return None
