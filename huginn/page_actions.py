"""Which actions of a scrape can change something, and whether one may have been carried out.

After that the page is not opened again for the same request, in any browser: a
second click can order a second time.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import HuginnRuntimeError

_CHANGING = frozenset({"click", "type", "press", "select"})
_WARNING = "The actions may have been done all the same, and a repeat can do them twice. Look at the page before you do it again."


def action_type(action: dict) -> str:
    """Normalize JSON strings and Pydantic Enum values to the wire action name."""
    value = action.get("type", "")
    value = getattr(value, "value", value)
    return str(value).lower()


def can_change_something(action: dict) -> bool:
    return action_type(action) in _CHANGING


@dataclass
class Progress:
    """How far one request came with its actions."""

    may_have_acted: bool = False


def with_warning(why: str) -> str:
    return f"{why.rstrip('.')}. {_WARNING}"


class ActionsMayBeDoneError(HuginnRuntimeError):
    """The page was not read, and an action before that may have changed something."""

    def __init__(self, why: str, cause: Exception):
        super().__init__(with_warning(why))
        self.cause = cause
