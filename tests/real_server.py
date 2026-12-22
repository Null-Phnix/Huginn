"""The API behind a real socket, because only a socket can hang up."""

import asyncio
from contextlib import asynccontextmanager

import uvicorn
from httpx import AsyncClient


@asynccontextmanager
async def real_server(app):
    """A client of *app*, which runs on a port of its own."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off"))
    running = asyncio.create_task(server.serve())
    async with asyncio.timeout(5):
        while not server.started:
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            yield client
    finally:
        server.should_exit = True
        await running
