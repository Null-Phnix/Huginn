"""Waits that end, so that a test whose program stands still fails and says why, in place of hanging."""

import asyncio

import pytest

_SECONDS = 10


async def soon(awaitable):
    return await asyncio.wait_for(awaitable, _SECONDS)


async def happens(event, *tasks):
    """Wait for an event that one of *tasks* brings about. A task that ends before it shows its own failure."""
    waiting = asyncio.create_task(event.wait())
    try:
        done, _ = await asyncio.wait({waiting, *tasks}, timeout=_SECONDS, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiting.cancel()
    if event.is_set():
        return
    for task in done:
        task.result()
    pytest.fail("The task ended before it came to this point" if done else f"Nothing came to this point within {_SECONDS} seconds")


async def ends(*tasks):
    """Cancel the tasks of a test that is over, whatever became of them."""
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks, timeout=_SECONDS)
