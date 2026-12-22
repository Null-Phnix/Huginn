"""A public page cannot lead Huginn to a private address, on any path that StarSearch does not guard.

``public.example`` is 127.0.0.2 here, and that one address counts as public.
"""

import asyncio
import base64
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from huginn import guarded_proxy, security
from huginn.browser import BrowserManager
from huginn.circuit_breaker import CircuitBreaker
from huginn.documents import fetch_file
from huginn.errors import HuginnRuntimeError
from huginn.guarded_proxy import GuardedProxy
from huginn.models import OutputFormat
from huginn.scraper import Scraper

PUBLIC, PRIVATE, DEAD = "127.0.0.2", "127.0.0.1", "127.0.0.3"


@pytest.fixture
async def sites(monkeypatch):
    """Two servers: one that the rules allow, and one that they do not."""
    seen, headers, asked = [], [], []

    async def private(request):
        seen.append(request.path)
        headers.append(request.headers)
        return web.Response(text="<main><p>Secret of the house</p></main>", content_type="text/html")

    async def public(request):
        where = {"/direct": inner, "/twice": f"{outer}/direct", "/file.pdf": inner, "/stays": f"{outer}/page"}
        headers.append(request.headers)
        asked.append(request.path)
        if request.path in where:
            raise web.HTTPFound(where[request.path])
        if request.path == "/public-worker.js":
            return web.Response(text="fetch('/reached')", content_type="text/javascript")
        if request.path == "/worker.js":
            return web.Response(text=f"fetch('{inner}', {{mode: 'no-cors'}}).catch(() => 0)", content_type="text/javascript")
        if request.path[1:] in scripts:
            done = "document.querySelector('b').textContent = 'done'"
            text = f"<main><p>For everyone</p><p>script: <b></b></p></main><script>{scripts[request.path[1:]]}; {done}</script>"
            return web.Response(text=text, content_type="text/html")
        return web.Response(text="<main><p>For everyone</p></main>", content_type="text/html")

    runners = []

    async def serve(handler, host, port=0):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        runners.append(runner)
        return runner.addresses[0][1]

    port = await serve(private, PRIVATE)
    await serve(public, PUBLIC, port)  # The same port, for a name that leads to both.
    inner = f"http://127.0.0.1:{port}/secret"
    outer = f"http://public.example:{port}"
    scripts = {
        "moves": f"setTimeout(() => location.href = '{inner}', 100)",
        "frame": f"document.body.append(Object.assign(document.createElement('iframe'), {{src: '{inner}'}}))",
        "asks": f"fetch('{inner}', {{mode: 'no-cors'}}).catch(() => 0)",
        "asks-by-redirect": "fetch('/direct', {mode: 'no-cors'}).catch(() => 0)",
        "picture": f"new Image().src = '{inner}'",
        "socket": f"new WebSocket('{inner.replace('http', 'ws')}')",
        "worker": "new Worker('/worker.js')",
        "asks-public": "fetch('/reached')",
        "socket-public": "new WebSocket(location.origin.replace('http', 'ws') + '/reached')",
        "worker-public": "new Worker('/public-worker.js')",
    }
    look_up, require_global = socket.getaddrinfo, security._require_global_ip

    names = {"public.example": [PUBLIC], "both.example": [PUBLIC, PRIVATE], "half-dead.example": [DEAD, PUBLIC]}
    turns = []  # What turning.example leads to at each lookup, and then for good to the private address.

    def stand_in(host, *args, **kwargs):
        host = host.decode() if isinstance(host, bytes) else host
        found = [turns.pop(0) if turns else PRIVATE] if host == "turning.example" else names.get(host, [host])
        return [answer for address in found for answer in look_up(address, *args, **kwargs)]

    monkeypatch.setattr(socket, "getaddrinfo", stand_in)
    monkeypatch.setattr(security, "_require_global_ip", lambda ip: None if ip in (PUBLIC, DEAD) else require_global(ip))
    yield SimpleNamespace(outer=outer, inner=inner, port=port, seen=seen, headers=headers, asked=asked, turns=turns)
    for runner in runners:
        await runner.cleanup()


def scraper_with(page):
    """A scraper whose browser shows *page*."""
    browser = SimpleNamespace(
        allow_private_network=False,
        last_status_code=200,
        last_url=None,
        new_context=AsyncMock(return_value=AsyncMock()),
        new_page=AsyncMock(return_value=page),
        navigate=AsyncMock(return_value=True),
        extract_content=AsyncMock(return_value={"url": "http://public.example/", "title": "Viewer"}),
        to_markdown=AsyncMock(return_value="An empty viewer"),
    )
    return Scraper(browser, CircuitBreaker())


@pytest.mark.parametrize("path", ["direct", "twice"])
async def test_light_mode_refuses_a_redirect_to_a_private_address(sites, path):
    with pytest.raises(ValueError, match="SSRF blocked non-public address: 127.0.0.1"):
        await scraper_with(None).scrape(f"{sites.outer}/{path}", render_mode="light", max_retries=0)
    assert sites.seen == []


async def test_light_mode_follows_a_redirect_to_a_public_address(sites):
    page = await scraper_with(None).scrape(f"{sites.outer}/stays", render_mode="light")
    assert page.markdown == "For everyone"
    assert page.metadata["url"] == f"{sites.outer}/page"


async def test_pdf_behind_the_browser_refuses_a_redirect_to_a_private_address(sites, monkeypatch):
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    page = AsyncMock()
    page.evaluate.return_value = "application/pdf"
    page.set_default_timeout = lambda timeout: None
    with pytest.raises(ValueError, match="SSRF blocked non-public address: 127.0.0.1"):
        # The cookie keeps the request in the browser.
        await scraper_with(page).scrape(
            f"{sites.outer}/file.pdf", [OutputFormat.MARKDOWN], cookies={"a": "b"}, max_retries=0
        )
    assert sites.seen == []


@pytest.fixture
async def browser(monkeypatch):
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    manager = BrowserManager()
    try:
        await manager.start()
    except HuginnRuntimeError as missing:
        if "has no Chromium here" not in str(missing):
            raise
        pytest.skip(str(missing))
    yield manager
    await manager.stop()


async def read(browser, url, **options):
    scraper = Scraper(browser, CircuitBreaker())
    return await scraper.scrape(url, render_mode="full", wait_for=700, max_retries=0, **options)


@pytest.mark.integration
@pytest.mark.parametrize("path", ["direct", "twice", "moves"])
async def test_browser_refuses_a_page_that_leads_to_a_private_address(sites, browser, path):
    with pytest.raises(ValueError, match="SSRF blocked non-public address: 127.0.0.1"):
        await read(browser, f"{sites.outer}/{path}")
    assert sites.seen == []


@pytest.mark.integration
@pytest.mark.parametrize("path", ["frame", "asks", "asks-by-redirect", "picture", "socket", "worker"])
async def test_page_in_the_browser_cannot_reach_a_private_address(sites, browser, path):
    page = await read(browser, f"{sites.outer}/{path}")
    assert "For everyone" in page.markdown
    assert "script: **done**" in page.markdown  # So the request was tried.
    assert sites.seen == []


@pytest.mark.integration
async def test_browser_follows_a_redirect_to_a_public_address(sites, browser):
    page = await read(browser, f"{sites.outer}/stays")
    assert "For everyone" in page.markdown
    assert page.metadata["url"] == f"{sites.outer}/page"


@pytest.mark.integration
async def test_webrtc_does_not_pass_by_the_guard(sites, browser):
    heard = []

    class Listener(asyncio.DatagramProtocol):
        def datagram_received(self, data, address):
            heard.append(data)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Listener, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    context = await browser.new_context()
    page = await browser.new_page(context)
    await browser.navigate(page, f"{sites.outer}/page")
    await page.evaluate(
        """async port => {
            const peer = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.1:${port}`}]});
            peer.createDataChannel('x');
            await peer.setLocalDescription(await peer.createOffer());
            await new Promise(done => setTimeout(done, 1500));
        }""",
        port,
    )
    transport.close()
    assert heard == []


@pytest.mark.integration
async def test_service_that_allows_private_addresses_reaches_them(sites, browser):
    browser.allow_private_network = True
    page = await read(browser, sites.inner)
    assert "Secret of the house" in page.markdown
    assert "Secret of the house" in (await Scraper(browser).scrape(f"{sites.outer}/direct", render_mode="light")).markdown


async def _visit(browser, url, mode):
    """Whatever comes of it. The test looks at who was asked."""
    try:
        return await Scraper(browser, CircuitBreaker()).scrape(url, render_mode=mode, max_retries=0)
    except ValueError as refused:
        assert "SSRF blocked non-public address" in str(refused)


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["light", "full"])
@pytest.mark.parametrize("lookups", [1, 2, 3])
async def test_name_that_changes_its_address_leads_to_no_private_one(sites, browser, mode, lookups):
    sites.turns += [PUBLIC] * lookups
    await _visit(browser, f"http://turning.example:{sites.port}/page", mode)
    assert sites.seen == []
    assert ("/page" in sites.asked) == (lookups > 1)  # The first lookup is a check before any visit.


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["light", "full"])
async def test_name_with_one_private_address_is_refused(sites, browser, mode):
    assert await _visit(browser, f"http://both.example:{sites.port}/page", mode) is None
    assert sites.seen == sites.asked == []


@pytest.mark.integration
async def test_dead_address_of_a_site_does_not_hold_up_the_other_one(sites, browser):
    with socket.socket() as dead:
        dead.bind((DEAD, sites.port))
        dead.listen(0)
        waiting = [socket.socket() for _ in range(4)]  # They fill its queue, so nobody else gets an answer.
        for one in waiting:
            one.setblocking(False)
            one.connect_ex((DEAD, sites.port))
        page = await asyncio.wait_for(read(browser, f"http://half-dead.example:{sites.port}/page"), 10)
        for one in waiting:
            one.close()
    assert "For everyone" in page.markdown


@pytest.mark.integration
async def test_login_of_the_guard_never_reaches_a_site(sites, browser):
    """The site keeps each connection open, although it was told that nothing follows."""
    heard = []

    async def serve(reader, writer):
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                heard.append(head)
                body = b"<main><p>Kept open</p></main>" + b"".join(
                    b"<script>fetch('/%d', {method: 'POST', body: 'word'})</script>" % n for n in range(8) if b"GET /page" in head
                )
                if b"POST" in head:
                    heard.append(await reader.readexactly(4))
                writer.write(b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nConnection: keep-alive\r\n")
                writer.write(b"Content-Type: text/html\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        except asyncio.IncompleteReadError:
            writer.close()

    server = await asyncio.start_server(serve, PUBLIC, 0)
    page = await read(browser, f"http://public.example:{server.sockets[0].getsockname()[1]}/page")
    server.close()
    assert "Kept open" in page.markdown
    assert heard.count(b"word") == 8
    assert not any(b"proxy-" in part.lower() for part in heard)


@pytest.mark.integration
async def test_one_connection_to_the_guard_carries_one_request(browser, sites):
    """Also when the site keeps it open. The second request has the login in it, for the guard alone."""
    heard = []

    async def keep_open(reader, writer):
        while part := await reader.read(1000):
            if not heard:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            heard.append(part)
        writer.close()

    server = await asyncio.start_server(keep_open, PUBLIC, 0)
    site = f"http://public.example:{server.sockets[0].getsockname()[1]}"
    setting = await browser._guard(None)
    login = base64.b64encode(f"{setting['username']}:{setting['password']}".encode()).decode()
    asked = f"Host: public.example\r\nProxy-Authorization: Basic {login}\r\n"
    reader, writer = await asyncio.open_connection("127.0.0.1", int(setting["server"].rsplit(":", 1)[1]))
    writer.write(f"POST {site}/one HTTP/1.1\r\n{asked}Content-Length: 4\r\n\r\nword".encode())
    answer = await reader.readuntil(b"\r\n\r\n")
    assert b"connection: close" in answer.lower()
    writer.write(f"GET {site}/two HTTP/1.1\r\n{asked}\r\n".encode())
    await asyncio.wait_for(reader.read(), 5)
    writer.close()
    server.close()
    sent = b"".join(heard)
    assert sent.startswith(b"POST /one ") and sent.endswith(b"\r\n\r\nword")
    assert b"Proxy-Authorization" not in sent


@pytest.mark.parametrize("moment", ["after the actions", "while it is read", "and away again"])
async def test_page_that_moves_on_to_a_private_address_is_given_to_nobody(sites, monkeypatch, moment):
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    page = AsyncMock(url=f"{sites.outer}/page")
    page.evaluate.return_value = "text/html"
    page.set_default_timeout = lambda timeout: None
    scraper = scraper_with(page)

    async def move_on(*_):
        page.url = sites.inner
        return "Secret of the house"

    scraper.browser.execute_actions = move_on if moment == "after the actions" else AsyncMock()
    scraper.browser.to_markdown.side_effect = move_on if moment == "while it is read" else None
    if moment == "and away again":
        scraper.browser.extract_content.return_value = {"url": sites.inner, "text": "Secret of the house"}
    with pytest.raises(ValueError, match="SSRF blocked non-public address: 127.0.0.1"):
        await scraper.scrape(f"{sites.outer}/page", actions=[{"type": "wait"}], max_retries=0)
    assert scraper.browser.extract_content.called == (moment != "after the actions")


@pytest.fixture
async def own_proxy():
    """The caller's proxy, as HTTP and SOCKS5 in one. It answers each request itself."""
    asked = []

    async def serve(reader, writer):
        first = await reader.readexactly(1)
        if first == b"\x05":
            methods = await reader.readexactly((await reader.readexactly(1))[0])
            writer.write(b"\x05" + methods[:1])
            if methods == b"\x02":
                name = await reader.readexactly((await reader.readexactly(2))[1])
                asked.append(name + b":" + await reader.readexactly((await reader.readexactly(1))[0]))
                writer.write(b"\x01\x00")
            size = (await reader.readexactly(5))[4]
            asked.append(b"socks " + (await reader.readexactly(size + 2))[:-2])
            writer.write(b"\x05\x00\x00\x01" + bytes(6))
            first = b""
        asked.append(first + await reader.readuntil(b"\r\n\r\n"))
        body = b"<main><p>Through the proxy</p><img src=http://192.168.7.7/picture></main>"
        if b"/direct" in asked[-1]:
            writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://192.168.7.7/direct\r\nContent-Length: 0\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    yield SimpleNamespace(port=server.sockets[0].getsockname()[1], asked=asked)
    server.close()


@pytest.mark.integration
@pytest.mark.parametrize("scheme", ["http", "socks5"])
async def test_browser_still_goes_through_the_proxy_of_the_caller(sites, browser, own_proxy, scheme):
    proxy = {"server": f"{scheme}://127.0.0.1:{own_proxy.port}", "username": "ann", "password": "word"}
    page = await read(browser, "http://site.invalid/page?a=1", proxy=proxy, headers={"X-Api-Key": "1"})
    assert "Through the proxy" in page.markdown
    sent = b"\n".join(own_proxy.asked)
    assert b"X-Api-Key: 1" in sent
    if scheme == "http":
        assert b"GET http://site.invalid/page?a=1 HTTP/1.1" in sent
        assert b"Proxy-Authorization: Basic " + base64.b64encode(b"ann:word") in sent
    else:
        assert b"ann:word" in sent and b"socks site.invalid" in sent
        assert b"GET /page?a=1 HTTP/1.1" in sent
    asked = len(own_proxy.asked)
    with pytest.raises(ValueError, match="SSRF blocked"):
        await read(browser, "http://127.0.0.1:9/", proxy=proxy)
    assert len(own_proxy.asked) == asked
    assert b"192.168.7.7" not in sent  # The picture on the page.


async def test_light_mode_asks_the_proxy_of_the_caller_for_no_private_address(sites, own_proxy):
    proxy = {"server": f"http://127.0.0.1:{own_proxy.port}"}
    with pytest.raises(ValueError, match="SSRF blocked non-public address: 192.168.7.7"):
        await scraper_with(None).scrape("http://public.example/direct", render_mode="light", proxy=proxy, max_retries=0)
    assert len(own_proxy.asked) == 1


@pytest.mark.integration
async def test_headers_of_the_caller_reach_the_site_through_the_gateway(sites, browser):
    page = await read(browser, f"{sites.outer}/page", headers={"X-Api-Key": "1"})
    assert "For everyone" in page.markdown
    assert sites.headers[0]["X-Api-Key"] == "1"


@pytest.mark.integration
async def test_other_programs_cannot_use_the_way_of_the_browser(sites, browser):
    setting = await browser._guard(None)
    answers = []
    for login in ("", "Proxy-Authorization: Basic aHVnaW5uOndyb25n\r\n"):
        reader, writer = await asyncio.open_connection("127.0.0.1", int(setting["server"].rsplit(":", 1)[1]))
        writer.write(f"GET {sites.outer}/page HTTP/1.1\r\nHost: public.example\r\n{login}\r\n".encode())
        answers.append(await reader.read())
        writer.close()
    assert all(answer.startswith(b"HTTP/1.1 407 ") for answer in answers)
    assert sites.headers == []


@pytest.mark.integration
@pytest.mark.parametrize("path", ["asks-public", "socket-public", "worker-public"])
async def test_requests_of_a_page_still_reach_public_addresses(sites, browser, path):
    await read(browser, f"{sites.outer}/{path}")
    assert "/reached" in sites.asked


@pytest.mark.integration
async def test_first_page_over_https_gets_through_the_login(sites, browser):
    heard = asyncio.get_running_loop().create_future()

    async def greet(reader, writer):
        if not heard.done():
            heard.set_result(await reader.read(1))
        writer.close()

    server = await asyncio.start_server(greet, PUBLIC, 0)
    page = await browser.new_page()
    await browser.navigate(page, f"https://public.example:{server.sockets[0].getsockname()[1]}/")
    server.close()
    assert await asyncio.wait_for(heard, 5) == b"\x16"  # The start of a TLS handshake.


async def test_secrets_of_the_caller_stay_with_the_first_site(sites, monkeypatch):
    monkeypatch.setattr(security, "_require_global_ip", lambda ip: None)  # So the second site is allowed too.
    page = await scraper_with(None).scrape(
        f"{sites.outer}/direct", render_mode="light", headers={"Authorization": "Bearer x", "X-Api-Key": "1"}
    )
    assert "Secret of the house" in page.markdown
    first, headers = sites.headers
    assert first["X-Api-Key"] == "1"
    assert "Authorization" not in headers and "X-Api-Key" not in headers
    assert headers["User-Agent"].startswith("Huginn")


async def test_pdf_behind_the_browser_is_asked_for_as_the_page_was(sites, monkeypatch):
    monkeypatch.delenv("HUGINN_STARSEARCH_TCP", raising=False)
    monkeypatch.setattr(security, "_require_global_ip", lambda ip: None)  # So the second site is allowed too.
    page = AsyncMock()
    page.evaluate.return_value = "application/pdf"
    page.set_default_timeout = lambda timeout: None
    scraper = scraper_with(page)
    scraper.browser.send_headers_to_one_site = AsyncMock()
    await scraper.scrape(f"{sites.outer}/file.pdf", cookies={"a": "b", "c": "d"}, headers={"X-Api-Key": "1"}, max_retries=0)
    first, second = sites.headers
    assert (first["Cookie"], first["X-Api-Key"]) == ("a=b; c=d", "1")
    assert "Cookie" not in second and "X-Api-Key" not in second


async def test_proxy_without_a_scheme_is_an_http_proxy(sites, own_proxy):
    proxy = {"server": f"127.0.0.1:{own_proxy.port}"}
    page = await scraper_with(None).scrape("http://public.example/page", render_mode="light", proxy=proxy, max_retries=0)
    assert "Through the proxy" in page.markdown


@pytest.mark.parametrize("server", ["", "http://", "http://:8080", "ftp://proxy.example:21", "http://[", "http://proxy.example:0"])
async def test_proxy_without_a_host_leads_nowhere(server):
    """A connection to no host would go to this machine."""
    with pytest.raises(HuginnRuntimeError, match="The proxy needs an address"):
        GuardedProxy({"server": server})
    with pytest.raises(HuginnRuntimeError, match="The proxy needs an address"):
        await fetch_file("http://public.example/", proxy={"server": server})


async def test_guard_goes_through_a_proxy_without_a_scheme(own_proxy, monkeypatch):
    monkeypatch.setattr(guarded_proxy, "validate_public_url", AsyncMock())
    guard = GuardedProxy({"server": f"127.0.0.1:{own_proxy.port}"})
    way = await guard.start()
    try:
        async with aiohttp.ClientSession() as client:
            login = aiohttp.BasicAuth(way["username"], way["password"])
            async with client.get("http://site.invalid/page", proxy=way["server"], proxy_auth=login) as answer:
                assert "Through the proxy" in await answer.text()
    finally:
        await guard.close()
