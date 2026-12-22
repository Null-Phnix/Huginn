"""The only way to the network for Playwright's browser: a proxy that refuses private addresses.

A page can lead the browser on with a redirect, a frame, a script, a worker or a
WebSocket. Playwright shows a route handler only the first step of a redirect, and only
the name of a host. Here each connection passes, whatever asked for it. Its name is
looked up once and checked, and the connection goes to the address that was checked.
A plain HTTP request costs about 15 ms more this way, because each opens a connection.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import re
import secrets
import ssl
from typing import Optional
from urllib.parse import urlsplit

from .errors import HuginnRuntimeError
from .proxy import proxy_server
from .security import UnresolvedHostnameError, resolve_public_url_target, validate_public_url

logger = logging.getLogger(__name__)

_MAX_HEAD_BYTES = 256 * 1024
_CONNECT_SECONDS = 15.0
_NEXT_ADDRESS_SECONDS = 0.3
_HEAD_END = re.compile(rb"\r?\n\r?\n")
_USER = "huginn"
_HOP_HEADERS = (b"connection:", b"proxy-connection:", b"proxy-authorization:", b"keep-alive:")
_Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


class GuardedProxy:
    """An HTTP proxy on this machine, for one browser. *upstream* is the caller's own proxy.

    It has a login, so that no other program on this machine can use it, and the
    caller's proxy through it.
    """

    def __init__(self, upstream: Optional[dict[str, str]] = None):
        self._upstream = {**upstream, "server": proxy_server(upstream)} if upstream else None
        self._password = secrets.token_urlsafe(32)
        self._server: Optional[asyncio.Server] = None
        self._visits: set[asyncio.Task] = set()

    async def start(self) -> dict[str, str]:
        """Listen, and return the proxy setting to give to the browser."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=_MAX_HEAD_BYTES)
        port = self._server.sockets[0].getsockname()[1]
        return {"server": f"http://127.0.0.1:{port}", "username": _USER, "password": self._password}

    async def close(self) -> None:
        if self._server:
            self._server.close()
        for visit in list(self._visits):
            visit.cancel()
        await asyncio.gather(*self._visits, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        visit = asyncio.current_task()
        self._visits.add(visit)
        try:
            await self._pass_on(reader, writer)
        except asyncio.CancelledError:
            pass  # Only close() cancels a visit.
        except (OSError, EOFError, ValueError, asyncio.TimeoutError, asyncio.LimitOverrunError, HuginnRuntimeError) as exc:
            # The browser reports a connection that ends without an answer as a failed one.
            logger.debug("The browser's connection failed: %s", type(exc).__name__)
        finally:
            self._visits.discard(visit)
            writer.close()

    async def _pass_on(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        if not self._knows(head):
            writer.write(
                b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"Huginn\"\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            return
        method, target, _ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        is_tunnel = method == "CONNECT"
        url = f"https://{target}" if is_tunnel else target
        try:
            remote_reader, remote_writer = await asyncio.wait_for(self._open(url, is_tunnel), _CONNECT_SECONDS)
        except UnresolvedHostnameError:
            raise
        except ValueError:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        try:
            if is_tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                remote_writer.write(self._request_head(head, method, target))
            there = _copy(reader, remote_writer) if is_tunnel else _copy_body(head, reader, remote_writer)
            back = _copy(remote_reader, writer) if is_tunnel else _copy_answer(remote_reader, writer)
            ways = [asyncio.ensure_future(there), asyncio.ensure_future(back)]
            try:
                await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for way in ways:
                    way.cancel()
                await asyncio.gather(*ways, return_exceptions=True)
        finally:
            remote_writer.close()

    def _knows(self, head: bytes) -> bool:
        """Does this request have the login that was given to the browser?"""
        name, _, expected = _login_line(_USER, self._password).partition(b": ")
        for line in head.split(b"\r\n"):
            given_name, _, given = line.partition(b":")
            if given_name.lower() == name.lower():
                return hmac.compare_digest(given.strip(), expected)
        return False

    @property
    def _forwards_requests(self) -> bool:
        """An HTTP proxy takes a plain request as it is. Any other way leads to the site itself."""
        return bool(self._upstream) and not self._upstream["server"].lower().startswith("socks")

    def _request_head(self, head: bytes, method: str, target: str) -> bytes:
        """The request for the next server, for one connection that serves nothing else."""
        lines = [line for line in head.split(b"\r\n")[1:] if line and not line.lower().startswith(_HOP_HEADERS)]
        if self._forwards_requests:
            lines += self._login()
        else:
            parts = urlsplit(target)
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return b"\r\n".join([f"{method} {target} HTTP/1.1".encode("latin-1"), *lines, b"Connection: close", b"", b""])

    def _login(self) -> list[bytes]:
        name = (self._upstream or {}).get("username")
        if not name:
            return []
        return [_login_line(name, self._upstream.get("password") or "")]

    async def _open(self, url: str, is_tunnel: bool) -> _Streams:
        """A connection for *url*. Raises ValueError when it leads to an address that is not public."""
        if self._upstream:
            # This proxy looks the name up again by itself, so the address cannot be pinned.
            await validate_public_url(url)
            return await self._open_upstream(url, is_tunnel)
        target = await resolve_public_url_target(url)
        return await _open_first([address for _, address in target.addresses], target.port)

    async def _open_upstream(self, url: str, is_tunnel: bool) -> _Streams:
        proxy, site = urlsplit(self._upstream["server"]), urlsplit(url)
        host = site.hostname or ""
        port = site.port or (443 if site.scheme == "https" else 80)
        tls = ssl.create_default_context() if proxy.scheme == "https" else None
        default = 1080 if proxy.scheme.startswith("socks") else 443 if tls else 80
        reader, writer = await asyncio.open_connection(proxy.hostname, proxy.port or default, ssl=tls)
        try:
            if proxy.scheme.startswith("socks"):
                await self._enter_socks(reader, writer, host, port)
            elif is_tunnel:
                place = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                lines = [f"CONNECT {place} HTTP/1.1".encode(), f"Host: {place}".encode(), *self._login(), b"", b""]
                writer.write(b"\r\n".join(lines))
                answer = await reader.readuntil(b"\r\n\r\n")
                if answer.split(b" ", 2)[1:2] != [b"200"]:
                    raise HuginnRuntimeError("The proxy did not open a connection")
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def _enter_socks(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, port: int
    ) -> None:
        """SOCKS5 as in RFC 1928, with the name and password of RFC 1929 when they are set."""
        name = (self._upstream.get("username") or "").encode()
        password = (self._upstream.get("password") or "").encode()
        method = 2 if name else 0
        writer.write(bytes([5, 1, method]))
        if await reader.readexactly(2) != bytes([5, method]):
            raise HuginnRuntimeError("The proxy refused the way to log in")
        if name:
            writer.write(bytes([1, len(name)]) + name + bytes([len(password)]) + password)
            if (await reader.readexactly(2))[1] != 0:
                raise HuginnRuntimeError("The proxy refused the login")
        place = host.encode("idna")
        writer.write(bytes([5, 1, 0, 3, len(place)]) + place + port.to_bytes(2, "big"))
        _, status, _, kind = await reader.readexactly(4)
        if status != 0:
            raise HuginnRuntimeError("The proxy did not open a connection")
        size = {1: 4, 4: 16}.get(kind) or (await reader.readexactly(1))[0]
        await reader.readexactly(size + 2)


def _login_line(name: str, password: str) -> bytes:
    return b"Proxy-Authorization: Basic " + base64.b64encode(f"{name}:{password}".encode())


async def _open_first(addresses: list[str], port: int) -> _Streams:
    """A connection to the first address that answers. One that is slow or dead does not hold up the next."""
    waiting, tries = list(addresses), set()
    failure: BaseException = OSError("No address to connect to")
    try:
        while waiting or tries:
            if waiting:
                tries.add(asyncio.ensure_future(asyncio.open_connection(waiting.pop(0), port)))
            pause = _NEXT_ADDRESS_SECONDS if waiting else None
            done, _ = await asyncio.wait(tries, timeout=pause, return_when=asyncio.FIRST_COMPLETED)
            for one in done:
                tries.discard(one)
                if one.exception() is None:
                    return one.result()
                failure = one.exception()
        raise failure
    finally:
        for one in tries:
            one.cancel()
            one.add_done_callback(_hang_up)


def _hang_up(late: asyncio.Future) -> None:
    if not late.cancelled() and late.exception() is None:
        late.result()[1].close()


async def _copy_body(head: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass on the body of one request, and nothing after it.

    What follows on the same connection is another request with the guard's login
    in it. The visit ends then, and the browser asks again on a new connection.
    """
    length = re.search(rb"\r\ncontent-length:[ \t]*(\d+)", head, re.IGNORECASE)
    left = int(length.group(1)) if length else 0
    while left and (data := await reader.read(min(left, 64 * 1024))):
        writer.write(data)
        await writer.drain()
        left -= len(data)
    await reader.read(1)


async def _copy_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass on the answer, and tell the browser that the connection ends with it, whatever the site says."""
    data, is_interim = b"", True
    while is_interim:
        while not (end := _HEAD_END.search(data)):
            more = await reader.read(64 * 1024)
            if not more or len(data) > _MAX_HEAD_BYTES:
                raise EOFError("The site gave no HTTP answer")
            data += more
        head, data = data[: end.start()], data[end.end() :]
        is_interim = re.match(rb"HTTP/\S+ 1(?!01)\d\d", head) is not None
        lines = [line for line in re.split(rb"\r?\n", head) if not line.lower().startswith(_HOP_HEADERS)]
        writer.write(b"\r\n".join([*lines, *([] if is_interim else [b"Connection: close"]), b"", b""]))
    writer.write(data)
    await writer.drain()
    await _copy(reader, writer)


async def _copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    while data := await source.read(64 * 1024):
        sink.write(data)
        await sink.drain()
