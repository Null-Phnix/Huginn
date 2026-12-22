"""The one SQLite file of the job store and the replay log. The command line opens it too, from another process.

Each write is one statement and is stored at once. A read takes all its rows in one step, with `execute_fetchall()`:
a read that is still open keeps the other connections from writing.
"""

import os
from typing import Sequence, Tuple

import aiosqlite

from .private_files import keep_private, make_folder

# A table, a column that an older version does not have, and its kind.
NewColumn = Tuple[str, str, str]


async def open_database(path: str, schema: str, new_columns: Sequence[NewColumn]) -> aiosqlite.Connection:
    """Open the file for its owner only, make its tables, and bring one of an older version up to date.

    That version can still use it afterwards.
    """
    make_folder(os.path.dirname(path))
    keep_private(path)
    db = await aiosqlite.connect(path, isolation_level=None)
    try:
        db.row_factory = aiosqlite.Row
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
