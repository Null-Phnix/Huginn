"""Stop the work of a request when its caller hangs up. The server itself lets it run to the end."""

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

from fastapi import Request, Response

from ..errors import HuginnRuntimeError

T = TypeVar("T")

_LOOK_FOR_CALLER_S = 0.5


class CallerLeftError(HuginnRuntimeError):
    """Nobody waits for the answer any more."""

    def __init__(self) -> None:
        super().__init__("The caller left before the answer was there")


async def while_caller_waits(request: Request, work: Coroutine[Any, Any, T]) -> T:
    """What *work* gives. Raises CallerLeftError when the caller hangs up, so no site is asked for nobody."""
    task = asyncio.ensure_future(work)
    try:
        while True:
            if await request.is_disconnected():
                raise CallerLeftError()
            if (await asyncio.wait({task}, timeout=_LOOK_FOR_CALLER_S))[0]:
                return task.result()
    finally:
        task.cancel()


async def answer_nobody(request: Request, left: Exception) -> Response:
    """For the log alone: 499 is what web servers write when the client closed the connection."""
    return Response(status_code=499)
