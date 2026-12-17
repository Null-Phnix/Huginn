"""Errors whose text Huginn wrote itself.

A caller, a job record and a webhook get only such a text. See own_words() in
web_address.py: for any other error they get its kind and the site. So a new
``raise`` with words for the caller uses a class from here, or one of its own.
"""

from __future__ import annotations

import re
from typing import Any

_KIND = re.compile(r"[A-Za-z]+(?=:|$)")


class HuginnValueError(ValueError):
    """Something given to Huginn cannot be used."""


class HuginnRuntimeError(RuntimeError):
    """Huginn could not do what was asked."""


class StarSearchError(HuginnRuntimeError):
    """The daemon refused a command.

    The whole text is for decisions inside Huginn. The daemon puts addresses and
    browser messages in it, so a caller gets *public*: the command and the kind.
    """

    def __init__(self, command: str, error: Any, detail: Any = None):
        error = str(error or "unknown daemon error")
        super().__init__(f"StarSearch {command} failed: {error}" + (f": {detail}" if detail else ""))
        kind = _KIND.match(error)
        self.public = f"StarSearch {command} failed: {kind[0] if kind else 'no kind given'}"
