"""Wait for a free browser session, and never blame a site for a full browser.

StarSearch runs a fixed number of sessions and answers CapacityExceeded when all
are taken. Nothing was sent to any site then, so this is a matter of waiting.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional, TypeVar

from .errors import HuginnRuntimeError
from .session_downloads import daemon_category

T = TypeVar("T")

_FIRST_PAUSE, _LONGEST_PAUSE = 0.5, 3.0
# Pages read at once for evidence when the daemon does not say how many it can take.
_PLACES_WHEN_UNKNOWN = 4
_LOOK_AGAIN = 0.5
_ONE_LOOK = 1.0  # Time for a single question to the daemon when there is none left to wait.


class BrowserBusyError(HuginnRuntimeError):
    """Every browser session stayed taken. No site was asked."""

    retry_after = 5

    def __init__(self) -> None:
        super().__init__("Every session of Huginn's own browser is taken, so the page was not asked for. Try again soon")


def is_browser_full(error: Exception) -> bool:
    return isinstance(error, BrowserBusyError) or daemon_category(error) == "CapacityExceeded"


async def when_free(visit: Callable[[], Awaitable[T]], until: float) -> T:
    """What *visit* gives, tried again while the browser is full.

    Raises BrowserBusyError when it is still full at *until* (time.monotonic).
    """
    pause = _FIRST_PAUSE
    while True:
        try:
            return await visit()
        except Exception as exc:
            if not is_browser_full(exc):
                raise
            left = until - time.monotonic()
            if left <= 0:
                raise BrowserBusyError() from exc
        await asyncio.sleep(min(pause, left))
        pause = min(pause * 1.5, _LONGEST_PAUSE)


@dataclass(eq=False)
class _Place:
    opened: bool = False  # The daemon counts its session from then on.


@dataclass
class PageReader:
    """One request whose pages share the places with all other such requests."""

    refused: bool = False  # A page got no place in time, so the next ones do not wait as long again.


_reader: ContextVar[Optional[PageReader]] = ContextVar("page_reader", default=None)
_place: ContextVar[Optional[_Place]] = ContextVar("browser_place", default=None)


@contextmanager
def shared_places() -> Iterator[PageReader]:
    """Pages read in here open no more sessions at once than the browser has free."""
    token = _reader.set(PageReader())
    try:
        yield _reader.get()
    finally:
        _reader.reset(token)


def session_opened() -> None:
    """The daemon gave a session to the page that is being read here."""
    if place := _place.get():
        place.opened = True


class PagePlaces:
    def __init__(self) -> None:
        self._held: set[_Place] = set()
        self._door = asyncio.Lock()  # One looks at a time, in the order of asking.

    @asynccontextmanager
    async def page(self, until: float) -> AsyncIterator[None]:
        """Room for one page. Free for all but the requests in shared_places()."""
        reader = _reader.get()
        if reader is None:
            yield
            return
        place = _Place()
        left = 0.0 if reader.refused else until - time.monotonic()
        try:
            await asyncio.wait_for(self._enter(place), max(left, _ONE_LOOK))
        except asyncio.TimeoutError as exc:
            self._held.discard(place)
            reader.refused = True
            raise BrowserBusyError() from exc
        token = _place.set(place)
        try:
            yield
        except BrowserBusyError:
            reader.refused = True
            raise
        finally:
            _place.reset(token)
            self._held.discard(place)

    async def _enter(self, place: _Place) -> None:
        async with self._door:
            # Counted before the daemon is asked. One that opens meanwhile then
            # counts twice, which costs a moment, and is never left out.
            while await self._free_after(sum(not held.opened for held in self._held)) <= 0:
                await asyncio.sleep(_LOOK_AGAIN)
            self._held.add(place)

    async def _free_after(self, on_their_way: int) -> int:
        """Sessions left once the pages that have a place have opened theirs."""
        from .starsearch_scrape import daemon_status

        free = (await daemon_status(timeout=_ONE_LOOK)).get("available")
        if type(free) is not int:
            return _PLACES_WHEN_UNKNOWN - len(self._held)
        return free - on_their_way


PAGE_PLACES = PagePlaces()
