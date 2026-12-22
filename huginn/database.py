"""The one SQLite file of the job store and the replay log. The command line opens it too, from another process.

Each write is one statement and is stored at once. A read takes all its rows in one step, with `execute_fetchall()`:
a read that is still open keeps the other connections from writing.
"""

import logging
import os
import sqlite3
from typing import Sequence, Tuple

import aiosqlite

from .errors import HuginnRuntimeError
from .private_files import keep_private, make_folder
from .web_address import own_words

logger = logging.getLogger(__name__)

# A table, a column that an older version does not have, and its kind.
NewColumn = Tuple[str, str, str]


async def open_database(path: str, schema: str, new_columns: Sequence[NewColumn]) -> aiosqlite.Connection:
    """Open the file for its owner only, make its tables, and bring one of an older version up to date.

    That version can still use it afterwards.
    """
    make_folder(os.path.dirname(path))
    checked = keep_private(path)
    db = await aiosqlite.connect(path, isolation_level=None)
    try:
        if keep_private(path) != checked:
            raise HuginnRuntimeError(f"The database {path} was replaced while Huginn opened it. Start again")
        db.row_factory = aiosqlite.Row
        db.text_factory = _text  # Or one text that is no UTF-8 would end the reading of all rows.
        await db.execute("PRAGMA secure_delete = ON")  # Or a masked address stays in the free parts of the file.
        await db.executescript(schema)
        for table, name, kind in new_columns:
            columns = await db.execute_fetchall(f"PRAGMA table_info({table})")
            if name not in [column["name"] for column in columns]:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    except BaseException:
        await db.close()  # An open one keeps the process alive.
        raise
    return db


def _text(stored: bytes) -> str:
    return stored.decode(errors="replace")


async def note_old_secrets(db: aiosqlite.Connection) -> None:
    """Call this before the secrets are taken out of the rows of an older version, for forget_old_secrets()."""
    await db.execute("PRAGMA user_version = 0")


async def forget_old_secrets(db: aiosqlite.Connection) -> None:
    """Write the file anew, because an older version leaves what it deletes or changes in the free parts of the file.

    Once for each database, and again after an older version used it. A start that is cut off before the end leaves it to the next one.
    """
    [(done,)] = await db.execute_fetchall("PRAGMA user_version")
    if done:
        return
    try:
        await db.execute("VACUUM")
        await db.execute("PRAGMA user_version = 1")
    except sqlite3.Error as exc:  # Such as a disk that has no room for a copy.
        logger.warning("The free parts of the database can still hold secrets of old jobs. The next start tries again (%s)",
                       getattr(exc, "sqlite_errorname", None) or own_words(exc))
