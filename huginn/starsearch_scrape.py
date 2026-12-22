"""
Fetch pages through the StarSearch anti-detect browser daemon (over TCP) instead
of Huginn's own Playwright. StarSearch drives a real stealth Chromium, so it gets
past bot walls that block plain HTTP — keyless, no paid anti-bot service.

Enabled by setting HUGINN_STARSEARCH_TCP=host:port (e.g. 127.0.0.1:7676). The
Huginn container reaches the host daemon over TCP because it runs network_mode:
host. This bridge reports StarSearch failures to its caller; production does
not silently fall through to Playwright. Compatibility fallback is a separate,
explicit BrowserManager setting and image variant.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import time
import urllib.parse
from dataclasses import dataclass
from functools import partial
from typing import Any, Dict, List, Optional, get_args

import markdownify
import soupsieve
from bs4 import BeautifulSoup, Tag

from . import browser_places
from .browser_places import BrowserBusyError, is_browser_full, when_free
from .config import read_secret_file
from .documents import PDF_CONTENT_TYPE
from .errors import (
    CertificateInvalidError,
    HuginnRuntimeError,
    HuginnValueError,
    StarSearchError,
    daemon_error,
)
from .models import NamedKey, OutputFormat, ScrapeData
from .page_actions import Progress, action_type
from .page_content import (
    absolute_links,
    bot_wall,
    has_elements,
    make_links_absolute,
    page_base_url,
    shows_nothing,
    unwrap_layout_tables,
)
from .proxy import ProxyEndpoint
from .session_downloads import daemon_category
from .web_address import own_words, resolve, shown, web_parts, without_credentials

logger = logging.getLogger(__name__)

_NOISE_CLASS_WORDS = frozenset({
    "ad", "ads", "advert", "advertisement", "adsbygoogle", "sponsored",
    "sidebar", "nav", "navbar", "navigation",
    "cookie", "cookies", "popup", "modal",
})


def is_noise_class(css_class: Optional[str]) -> bool:
    """True when a CSS class names page chrome (ads, nav, cookie banners, modals).

    Matches whole words of the class name (split on ``-`` and ``_``), not
    substrings. The old substring check treated "ad" inside "header",
    "lead", "shadow", "padding", "download" or "product-grid-loaded" as an
    ad and deleted real content, sometimes the whole main column.
    """
    if not css_class:
        return False
    for word in re.split(r"[-_\s]+", css_class.lower()):
        if word in _NOISE_CLASS_WORDS or word.endswith(("sidenav", "subnav", "topnav")):
            return True
    return False


# Wait before re-reading a page that came back with nothing to see.
EMPTY_CONTENT_RETRY_DELAY_S = 1.0
EMPTY_CONTENT_RETRIES = 2
# How often to take the picture again when the page changed under it.
PICTURE_ATTEMPTS = 2
READS_OF_A_MOVING_PAGE = 3

# What the browser knows about the document it shows. A daemon older than the
# one that reports a status from navigate can still answer this.
_DOCUMENT_STATE_SCRIPT = (
    "JSON.stringify({type: document.contentType, url: location.href, "
    "status: (performance.getEntriesByType('navigation')[0] || {}).responseStatus || null})"
)


# The daemon has no command for a key, so the page gets the key events from a script. A
# browser does nothing of its own with those, so Enter is carried out here as the HTML
# standard says: a link or button is clicked, and a field sends its form through the first
# submit button, or without one when it is the only text field.
_PRESS_SCRIPT = r"""((selector, key) => {
  const target = selector ? document.querySelector(selector) : (document.activeElement || document.body);
  if (!target) return 'missing';
  if (selector) target.focus();
  const codes = {Enter: 13, Tab: 9, Escape: 27, Backspace: 8, Delete: 46, ' ': 32,
    ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40, Home: 36, End: 35, PageUp: 33, PageDown: 34};
  const letter = key.length === 1;
  const keyCode = codes[key] || (letter ? key.toUpperCase().charCodeAt(0) : 0);
  const code = key === ' ' ? 'Space' : /^[a-z]$/i.test(key) ? 'Key' + key.toUpperCase() : /^[0-9]$/.test(key) ? 'Digit' + key : key;
  const send = (type) => target.dispatchEvent(new KeyboardEvent(type,
    {key, code, keyCode, which: keyCode, bubbles: true, cancelable: true, composed: true}));
  const enter = () => {
    if (target.matches('a[href], button, summary, input[type=submit], input[type=image], input[type=button], input[type=reset]')) {
      target.click();
      return 'clicked';
    }
    const form = target.matches('input') && target.form;
    if (!form) return 'events';
    // Not form.elements: a field can have that name, and then it is the field.
    const fields = [...document.querySelectorAll('button, input')].filter((one) => one.form === form);
    const button = fields.find((one) => one.type === 'submit' || one.type === 'image');
    const texts = fields.filter((one) => one.matches('input')
      && !['hidden', 'checkbox', 'radio', 'range', 'color', 'file', 'button', 'reset', 'submit', 'image'].includes(one.type));
    if (button) button.click();
    else if (texts.length < 2) HTMLFormElement.prototype.requestSubmit.call(form);
    return 'events';
  };
  let outcome = 'answered';
  if (send('keydown') && (!(letter || key === 'Enter') || send('keypress'))) {
    outcome = key === 'Enter' ? enter() : 'events';
  }
  send('keyup');
  return outcome;
})"""
# The keys that the daemon's press_key knows.
_REAL_KEYS = frozenset(get_args(NamedKey))
# Before a key: keep the events it leads to. Seen on their way down, because a page can stop them on their way up.
_WATCH_KEY_SCRIPT = """(() => {
  const seen = window[Symbol.for('press')] = {};
  for (const type of ['keydown', 'keypress']) window.addEventListener(type, (event) => { seen.key = event; }, {capture: true, once: true});
  window.addEventListener('submit', (event) => { seen.form = event; }, {capture: true, once: true});
})()"""
# After it: what came of the key. Enter in a field of a form sends the form, unless the page
# answers the key itself or the form cannot be sent. Chromium holds this back while another
# page is on its way, and then there is no answer.
_KEY_OUTCOME_SCRIPT = """(() => {
  const seen = window[Symbol.for('press')];
  if (!seen) return null;
  if (seen.form) return seen.form.defaultPrevented ? 'answered' : 'sent';
  const sends = seen.key && seen.key.key === 'Enter' && !seen.key.defaultPrevented
    && seen.key.target.matches('input:not([type=button], [type=reset])') && seen.key.target.form;
  return sends ? 'refused' : 'pressed';
})()"""
_PRESS_NOTES = {
    "events": "The press action gave the page its key events from a script. The browser itself did nothing with "
    "the key, such as write a letter or move to the next field.",
    "refused": "The press action did not send the form: a field is not valid, or the form cannot be sent with Enter.",
    "stayed": "The press action sent a form or began to open another page, and no new page had opened after some seconds.",
}
# How long the answer to a sent form may take to replace the page.
_FORM_ANSWER_LOOKS, _FORM_ANSWER_LOOK_S = 25, 0.2
_LEAVING_LOOKS = 2  # A page can stop the form and send it by itself a moment later.


class StarSearchClosedError(ConnectionError):
    """The daemon hung up before it answered."""


class StarSearchProtocolError(RuntimeError):
    """The daemon answered, but not in a shape that says what happened."""


class SearchBlockedError(RuntimeError):
    """A search engine refused: a bot check, or too many requests. It is not asked again."""


class LinksHiddenError(HuginnRuntimeError):
    """A search engine showed results without the addresses of their pages."""


def _http_status(value: Any) -> Optional[int]:
    """Check a reported HTTP status. None means the browser did not know it.

    Sites do use codes past 599: LinkedIn refuses robots with 999.
    """
    if value is None:
        return None
    if type(value) is not int or not 100 <= value <= 999:
        raise StarSearchProtocolError(
            f"StarSearch reported an invalid HTTP status ({type(value).__name__}). It must be 100 to 999"
        )
    return value


def _result_object(response: dict, command: str) -> dict[str, Any]:
    result = response.get("result")
    if result is None:
        return {}
    if not isinstance(result, dict):
        raise StarSearchProtocolError(f"StarSearch {command} returned no result object")
    return result


def _page_content(response: dict) -> tuple[str, Optional[str]]:
    """The HTML and address in a get_content reply. A reply with no HTML field is no blank page."""
    result = response.get("result")
    if isinstance(result, str):
        return result, None
    if not isinstance(result, dict) or not isinstance(result.get("html"), str):
        raise StarSearchProtocolError("StarSearch get_content returned no HTML")
    return result["html"], _reported_address(result, "get_content")


def _reported_address(result: dict[str, Any], command: str) -> Optional[str]:
    """Where a reply says the browser is. None when it does not say, as older daemons do not."""
    value = result.get("url")
    if value is not None and not isinstance(value, str):
        raise StarSearchProtocolError(f"StarSearch {command} returned an address that is not text")
    return _web_address(value)


@dataclass(frozen=True)
class _DocumentState:
    """What the page says about itself. Every field may be unknown."""

    content_type: Optional[str] = None
    url: Optional[str] = None
    status: Optional[int] = None
    moved: bool = False  # The browser was already on another page when this was read.


def _document_state(response: dict) -> _DocumentState:
    """Read the reply to _DOCUMENT_STATE_SCRIPT.

    The page can be read without it, so a malformed field is logged and counts
    as unknown. The other fields still count: a refusal must not get lost.
    """
    result = response.get("result")
    value = result.get("value") if isinstance(result, dict) else None
    if not response.get("ok") or value is None:
        return _DocumentState()
    try:
        state = json.loads(value)
    except (TypeError, ValueError):
        state = None
    if not isinstance(state, dict):
        logger.warning("StarSearch gave a document state that is no record")
        return _DocumentState()
    content_type, url = state.get("type"), state.get("url")
    for name, field in (("type", content_type), ("url", url)):
        if field is not None and not isinstance(field, str):
            logger.warning("StarSearch gave a document state with a malformed %s", name)
    try:
        status = _http_status(state.get("status"))
    except StarSearchProtocolError as exc:
        logger.warning("%s", exc)
        status = None
    return _DocumentState(content_type if isinstance(content_type, str) else None, _web_address(url), status)


def _web_address(value: Any) -> Optional[str]:
    """A reported address when it is one of the web, without a password. None for about:blank."""
    address = without_credentials(value) if isinstance(value, str) else None
    return address if web_parts(address) else None


def _same_answer(one: _DocumentState, other: _DocumentState) -> bool:
    """False when a page reloaded into another answer, such as a refusal, at one address."""
    pairs = ((one.status, other.status), (one.content_type, other.content_type))
    return all(a is None or b is None or a == b for a, b in pairs)


def _needs_another_look(html: str) -> bool:
    """A page between documents, or one whose script has not drawn it yet.

    A bot check can look blank too. Waiting there would let the browser answer
    it, so the first read stands and the caller reports the wall.
    """
    if not html:
        return True
    soup = BeautifulSoup(html, "html.parser")
    return shows_nothing(soup) and not bot_wall(html, soup)


class StarSearchEmptyPageError(RuntimeError):
    """StarSearch navigated fine but the page had no HTML.

    Carries where the browser ended up, so a delisted product that redirects
    to a category page doesn't surface as a bare "no usable content".
    """

    def __init__(self, url: str, final_url: Optional[str], status: Optional[int], *, reader: str = "StarSearch"):
        self.url = url
        self.final_url = final_url or url
        self.status = status
        where = f"loaded {shown(final_url)}" if final_url else f"opened {shown(url)} and did not say where it ended"
        if self.final_url != url:
            where += f" (redirected from {shown(url)})"
        if status is not None:
            where += f", HTTP {status}"
        super().__init__(f"{reader} {where}, but the page had no content to read")


# What the daemon answers when a visit became a download and not a page.
# DownloadRefused: the session has downloads off, as every scrape's session has.
# AmbiguousDownload: the session has downloads on and the daemon could not read
# which downloads began. Either way there is no page.
_DOWNLOAD_CATEGORIES = frozenset({"DownloadRefused", "AmbiguousDownload"})


class FileDownloadError(HuginnRuntimeError):
    """The address is a file the browser would save, not a page to read.

    The daemon said so with one of _DOWNLOAD_CATEGORIES. Any other browser
    would be offered the same file, so this is final. *own_download* is the
    direct download Huginn tried first, when it tried one and it failed.
    """

    def __init__(self, url: str, own_download: Optional[BaseException] = None):
        self.url = url
        text = (
            f"{shown(url)} is a file download, not a page, so a scrape has nothing to read. "
            "To get the file, open a browser session with allow_downloads=true and go to the address, "
            "or download it directly"
        )
        if own_download is not None:
            text += f". Huginn's own download of it failed: {own_words(own_download)}"
        super().__init__(text)


def _handshake(client_version: str) -> dict:
    payload = {"starsearch": "1.0", "client_version": client_version}
    token = os.environ.get("HUGINN_STARSEARCH_TOKEN")
    token_file = os.environ.get("HUGINN_STARSEARCH_TOKEN_FILE")
    if token_file:
        token = read_secret_file(
            token_file,
            "HUGINN_STARSEARCH_TOKEN_FILE",
            "HUGINN_SECRET_OWNER_UID",
        )
    if token:
        payload["auth_token"] = token
    return payload


def tcp_addr() -> Optional[str]:
    return os.environ.get("HUGINN_STARSEARCH_TCP") or None


async def daemon_status(timeout: float = 2.0) -> dict:
    """Return live daemon capacity without allocating a browser session."""
    addr = tcp_addr()
    if not addr:
        return {"configured": False, "reachable": False}
    host, _, port = addr.partition(":")
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port or 7676)), timeout=timeout
        )

        async def exchange(payload: dict) -> dict:
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line:
                raise StarSearchClosedError("StarSearch closed the connection")
            return json.loads(line.decode())

        handshake = await exchange(_handshake("huginn-health"))
        if not handshake.get("compatible"):
            raise StarSearchError("handshake", handshake.get("error") or "IncompatibleProtocol")
        response = await exchange({"v": 1, "cmd": "status"})
        if not response.get("ok"):
            raise _response_error(response, "status")
        return {
            "configured": True,
            "reachable": True,
            "address": addr,
            **(response.get("result") or {}),
        }
    except Exception as exc:
        return {
            "configured": True,
            "reachable": False,
            "address": addr,
            "error": own_words(exc),
        }
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def daemon_command(payload: dict, timeout: float = 30.0) -> dict:
    """Send one authenticated command over a short-lived TCP connection."""
    addr = tcp_addr()
    if not addr:
        raise HuginnRuntimeError("StarSearch TCP is not configured")
    host, _, port = addr.partition(":")
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port or 7676), limit=16 * 1024 * 1024),
            timeout=min(timeout, 10.0),
        )

        async def exchange(message: dict) -> dict:
            writer.write((json.dumps(message) + "\n").encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line:
                raise StarSearchClosedError("StarSearch closed the connection")
            return json.loads(line.decode())

        handshake = await exchange(_handshake("huginn-session-api"))
        if not handshake.get("compatible"):
            raise StarSearchError("handshake", handshake.get("error") or "IncompatibleProtocol")
        response = await exchange(payload)
        if not response.get("ok"):
            raise _response_error(response, str(payload.get("cmd", "command")))
        return response
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class StarSearchTimeoutError(StarSearchError):
    """The browser waited as long as it may for a page or an element."""


class InvalidSelectorError(HuginnRuntimeError):
    """A selector of the caller is no CSS. Another visit cannot change that."""

    def __init__(self, where: str):
        super().__init__(f"{where} is not a valid CSS selector")


def check_picked_elements(**options: Optional[List[str]]) -> None:
    """Raise InvalidSelectorError for a selector that the page's HTML cannot be searched with."""
    for name, selectors in options.items():
        for selector in selectors or []:
            try:
                soupsieve.compile(selector)
            except (soupsieve.SelectorSyntaxError, NotImplementedError) as exc:
                raise InvalidSelectorError(f"An entry of {name}") from exc


_TIMEOUT_CATEGORIES = frozenset({"NavigationTimeout", "WaitForTimeout", "WaitForNavigationTimeout"})


def _response_error(response: dict, command: str) -> HuginnRuntimeError:
    error = daemon_error(command, response.get("error"), response.get("detail"))
    if daemon_category(error) in _TIMEOUT_CATEGORIES:
        return StarSearchTimeoutError(command, response.get("error"), response.get("detail"))
    return error


def validate_egress_descriptor(
    raw: Any,
    *,
    proxy_configured: bool,
    expected_upstream_identity: Optional[str] = None,
) -> dict[str, Any]:
    """Validate StarSearch's authoritative socket-egress contract.

    Huginn must not infer enforcement from the proxy options it sent.  A daemon
    missing this descriptor is an older/unsafe runtime and is rejected before
    navigation, rather than silently degrading to Chromium-managed networking.
    """
    if not isinstance(raw, dict):
        raise HuginnValueError("StarSearch session is missing its egress descriptor")
    expected_mode = "upstream" if proxy_configured else "direct"
    allowed_schemes = {"http", "https", "socks5"}
    if raw.get("gateway_enforced") is not True:
        raise HuginnValueError("StarSearch did not confirm socket-enforced egress")
    if raw.get("mode") != expected_mode:
        raise HuginnValueError(
            f"StarSearch egress has another mode than {expected_mode}"
        )
    if raw.get("resolution") != "local_frozen":
        raise HuginnValueError("StarSearch did not confirm locally frozen destination resolution")
    scheme = raw.get("upstream_scheme")
    identity = raw.get("upstream_identity")
    if proxy_configured:
        if scheme not in allowed_schemes:
            raise HuginnValueError("StarSearch returned an invalid upstream proxy scheme")
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise HuginnValueError("StarSearch returned an invalid upstream routing identity")
        if identity != expected_upstream_identity:
            raise HuginnValueError("StarSearch upstream routing identity does not match its proxy lease")
    elif scheme is not None or identity is not None:
        raise HuginnValueError("StarSearch direct egress unexpectedly reported an upstream proxy")
    return {
        "gateway_enforced": True,
        "mode": expected_mode,
        "upstream_scheme": scheme,
        "upstream_identity": identity,
        "resolution": "local_frozen",
    }


# Names a caller can give for wait_for in place of a selector. navigate waits for the page to load.
_LOAD_STATES = frozenset({"load", "domcontentloaded", "networkidle", "network-idle", "network_idle"})


_LEAST_IDLE_S = 120
_TIME_TO_SAY_SO_S = 0.1
_LEAST_TRY_S = 1.0  # Another try with less time than this only bothers the site.


async def _fetch_page(
    addr: str,
    url: str,
    *,
    timeout: float = 45.0,
    actions: Optional[List[dict]] = None,
    wait_for: Optional[Any] = None,
    scroll: bool = False,
    screenshot: bool = False,
    cookies: Optional[Dict[str, str]] = None,
    proxy: Optional[Dict[str, str]] = None,
    locale: str = "en-US",
    allow_private_network: bool = False,
    navigation: Optional[dict[str, Any]] = None,
    queue_until: float = 0.0,
    progress: Optional[Progress] = None,
) -> tuple[str, Optional[str], dict[str, Any]]:
    """Execute a complete scrape session over StarSearch's JSON-lines protocol.

    Every command response is checked.  The former bridge ignored navigation
    errors and then returned an empty/old document as a successful scrape.

    While the browser is full, the daemon keeps a place in its line until
    *queue_until* (time.monotonic).

    When *navigation* is a dict it is filled with what is known about the
    document that was read: ``final_url`` (after redirects), ``status`` (its
    own HTTP status), ``is_pdf``, and ``blank`` (a visitor sees nothing).
    ``asked`` is set just before the site is contacted. The first two are None when neither the daemon nor the page reports them.
    """
    until = time.monotonic() + timeout
    progress = progress or Progress()

    def seconds_left(at_most: float = timeout) -> int:
        """Whole seconds, so that the daemon gives up first and says why."""
        return max(1, int(min(at_most, until - time.monotonic())))

    host, _, port = addr.partition(":")
    # limit= raises asyncio's 64 KB readline cap so large SERPs/pages don't throw
    # "Separator is not found, and chunk exceed the limit".
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, int(port or 7676), limit=16 * 1024 * 1024),
        timeout=10.0,
    )

    answers_due = 0

    async def send(obj: dict, *, expect_ok: bool = False) -> dict:
        nonlocal answers_due
        answers_due += 1
        writer.write((json.dumps(obj) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout + 15)
        answers_due -= 1
        if not line:
            raise HuginnRuntimeError("StarSearch daemon closed the connection")
        response = json.loads(line.decode())
        if expect_ok and not response.get("ok"):
            raise _response_error(response, str(obj.get("cmd", "command")))
        return response

    async def command(name: str, **kwargs: Any) -> dict:
        return await send(
            {"v": 1, "cmd": name, "sid": sid, **kwargs},
            expect_ok=True,
        )

    async def act(name: str, **kwargs: Any) -> dict:
        """Send a command that can change something. It may have done so whenever it fails, but not without its element."""
        acted_before, progress.may_have_acted = progress.may_have_acted, True
        try:
            reply = await command(name, **kwargs)
            if (reply.get("result") or {}).get("value") == "missing":
                raise StarSearchError(name, "ElementNotFound")
            return reply
        except StarSearchError as exc:
            if daemon_category(exc) == "ElementNotFound":
                progress.may_have_acted = acted_before
            raise

    async def knows(feature: str) -> bool:
        status = await send({"v": 1, "cmd": "status"})
        return feature in ((status.get("result") or {}).get("features") or [])

    async def check_selector(where: str, selector: str) -> None:
        """Ask the browser, which knows more CSS than Huginn. The daemon would wait in vain for a bad one."""
        script = (
            "(() => { try { document.createDocumentFragment().querySelector("
            f"{json.dumps(selector)}); return true; }} catch {{ return false; }} }})()"
        )
        if (await command("evaluate", script=script)).get("result", {}).get("value") is False:
            raise InvalidSelectorError(where)

    async def wait_for_element(selector: str, at_most: float = timeout) -> None:
        """The daemon counts whole seconds, so the last part of one is counted here.

        The page did come, and an error that says so keeps the blame off its site.
        """
        waiting = command("wait_for", selector=selector, timeout_s=seconds_left(at_most))
        try:
            await asyncio.wait_for(waiting, max(0.0, until - time.monotonic() - _TIME_TO_SAY_SO_S))
        except asyncio.TimeoutError as exc:
            raise StarSearchTimeoutError("wait_for", "WaitForTimeout") from exc

    async def page_birth() -> Any:
        """When the page in the browser began. None while it moves to another one."""
        reply = await send({"v": 1, "cmd": "evaluate", "sid": sid, "script": "performance.timeOrigin"})
        return (reply.get("result") or {}).get("value") if reply.get("ok") else None

    async def key_outcome() -> str:
        """What a key press led to. "leaving" when the page makes way for another one, or already did."""
        for look in range(_LEAVING_LOOKS):
            if look:
                await asyncio.sleep(_FORM_ANSWER_LOOK_S)
            reply = await send({"v": 1, "cmd": "evaluate", "sid": sid, "script": _KEY_OUTCOME_SCRIPT})
            outcome = (reply.get("result") or {}).get("value") or "leaving"
            if outcome in ("leaving", "sent"):
                break
        return outcome

    async def press(selector: Optional[str], key: str) -> None:
        before = await page_birth()
        await command("evaluate", script=_WATCH_KEY_SCRIPT)
        by_script = None
        if key in _REAL_KEYS and await knows("press_key"):
            await act("press_key", key=key, **({"selector": selector} if selector else {}))
        else:  # An older daemon, or a key that press_key does not have.
            reply = await act("evaluate", script=f"{_PRESS_SCRIPT}({json.dumps(selector)}, {json.dumps(key)})")
            by_script = (reply.get("result") or {}).get("value")
        outcome = await key_outcome()
        if outcome == "pressed":
            outcome = by_script
        if outcome in ("leaving", "sent"):
            for _ in range(_FORM_ANSWER_LOOKS):
                if await page_birth() not in (None, before):
                    break
                await asyncio.sleep(_FORM_ANSWER_LOOK_S)
            else:
                outcome = "stayed"
        if navigation is not None and outcome in _PRESS_NOTES:
            navigation.setdefault("notes", []).append(_PRESS_NOTES[outcome])

    async def execute_action(action: dict) -> Optional[str]:
        kind = action_type(action)
        selector = action.get("selector")
        # The daemon takes more than CSS for a click and for typing.
        if selector and kind in ("wait_for_selector", "press", "select"):
            await check_selector(f"The selector of the {kind} action", selector)
        if kind == "click" and selector:
            await act("click", selector=selector, human=True)
        elif kind == "type" and selector:
            await act(
                "type", selector=selector, text=str(action.get("text") or ""), human=True
            )
        elif kind == "scroll":
            await command(
                "scroll",
                direction=str(action.get("direction") or "down"),
                amount=int(action.get("amount") or 500),
            )
        elif kind == "hover" and selector:
            await command("hover", selector=selector)
        elif kind == "wait_for_selector" and selector:
            timeout_ms = int(action.get("timeout") or 10_000)
            await wait_for_element(selector, timeout_ms / 1000)
        elif kind == "wait":
            await asyncio.sleep(max(0, int(action.get("amount") or 1000)) / 1000)
        elif kind == "press":
            await press(selector or None, str(action.get("key") or "Enter"))
        elif kind == "select" and selector:
            values = action.get("values") or []
            await act(
                "evaluate",
                script=(
                    "(() => { const el = document.querySelector("
                    f"{json.dumps(selector)}); if (!el) return 'missing';"
                    f" const wanted = new Set({json.dumps(values)});"
                    " for (const option of el.options) option.selected = wanted.has(option.value);"
                    " el.dispatchEvent(new Event('input', {bubbles:true}));"
                    " el.dispatchEvent(new Event('change', {bubbles:true})); return true; })()"
                ),
            )
        elif kind == "screenshot":
            response = await command("screenshot")
            return (response.get("result") or {}).get("data")
        elif kind:
            raise HuginnValueError("StarSearch does not know this kind of action")
        return None

    sid = None
    try:
        hs = await send(_handshake("huginn"))
        if not hs.get("compatible"):
            raise StarSearchError("handshake", hs.get("error") or "IncompatibleProtocol")
        proxy_options: Any = proxy if proxy else None
        r = await send(
            {
                "v": 1,
                "cmd": "new_session",
                "sid": None,
                "wait_s": max(0, int(queue_until - time.monotonic())),
                "opts": {
                    "proxy": proxy_options,
                    "locale": locale,
                    "human_level": 1,
                    "capabilities": {
                        "navigate": True,
                        "form_submit": True,
                        "block_internal_network": True,
                        "allow_internal_network": allow_private_network,
                        # A Huginn that dies holds the session this long. A wait
                        # among the actions is idle time too.
                        "max_idle_s": max(_LEAST_IDLE_S, int(timeout) + 30),
                    },
                },
            },
            expect_ok=True,
        )
        sid = r.get("sid")
        if not sid:
            raise HuginnRuntimeError("StarSearch new_session returned no session id")
        browser_places.session_opened()
        egress = validate_egress_descriptor(
            (r.get("result") or {}).get("egress"),
            proxy_configured=bool(proxy),
            expected_upstream_identity=(
                ProxyEndpoint.parse(
                    proxy["server"],
                    username=proxy.get("username"),
                    password=proxy.get("password"),
                ).starsearch_identity
                if proxy
                else None
            ),
        )

        if cookies:
            domain = urllib.parse.urlparse(url).hostname or ""
            cookie_params = [
                {"name": name, "value": value, "domain": domain, "path": "/"}
                for name, value in cookies.items()
            ]
            await command("set_cookies", cookies=cookie_params)

        if navigation is not None:
            navigation.update(asked=True)
        nav = await command("navigate", url=url, timeout_s=seconds_left())
        nav_result = _result_object(nav, "navigate")
        # The refusal first: a fault in the rest of the reply must not hide it.
        navigated_status = _http_status(nav_result.get("status"))
        if navigation is not None and navigated_status == 429:
            navigation.update(refused=True)
        navigated_url = _reported_address(nav_result, "navigate")
        if navigation is not None and navigated_status == 429:
            navigation.update(refused_at=navigated_url)

        if wait_for is not None:
            if isinstance(wait_for, (int, float)):
                await asyncio.sleep(max(0, float(wait_for)) / 1000)
            elif str(wait_for) not in _LOAD_STATES:
                await check_selector("wait_for", str(wait_for))
                await wait_for_element(str(wait_for))

        captured: Optional[str] = None
        for action in actions or []:
            action_screenshot = await execute_action(action)
            if action_screenshot:
                captured = action_screenshot

        if scroll:
            previous_height = -1
            for _ in range(10):
                height_response = await command(
                    "evaluate", script="document.body ? document.body.scrollHeight : 0"
                )
                height = ((height_response.get("result") or {}).get("value") or 0)
                if height == previous_height:
                    break
                previous_height = height
                await command("scroll", direction="down", amount=900)
                await asyncio.sleep(0.35)

        async def read_state() -> _DocumentState:
            state = _document_state(
                await send({"v": 1, "cmd": "evaluate", "sid": sid, "script": _DOCUMENT_STATE_SCRIPT})
            )
            if navigation is not None and state.status == 429:
                navigation.update(refused=True, refused_at=state.url or navigation.get("refused_at"))
            return state

        # Where the browser was last seen, and whether it ever left the first page.
        on, moved = navigated_url or url, False

        async def read_document() -> tuple[str, Optional[str], _DocumentState]:
            nonlocal on, moved
            for _ in range(READS_OF_A_MOVING_PAGE):
                html, content_url = _page_content(await command("get_content"))
                state = await read_state()
                if content_url:
                    if state.url not in (None, content_url):
                        # The page moved on between the two reads. This is about the next one.
                        state = _DocumentState(moved=True)
                    return html, content_url, state
                # This daemon does not say which page the HTML is from. It is
                # known when the browser was on one page before and after.
                if state.url == on or (state.url is None and not moved):
                    return html, None, state
                on, moved = state.url or on, True
            raise HuginnRuntimeError(f"{shown(url)} kept moving to another page, so nobody knows which one was read")

        async def read_settled_document() -> tuple[str, Optional[str], _DocumentState, bool]:
            """The document, and whether a visitor still sees nothing after a few looks."""
            html, content_url, state = await read_document()
            for _ in range(EMPTY_CONTENT_RETRIES):
                # A redirect (server or client side) can leave the page between
                # documents for a moment. A document in
                # Chromium's viewer stays blank, so do not wait for one.
                if state.content_type == PDF_CONTENT_TYPE or not await asyncio.to_thread(
                    _needs_another_look, html
                ):
                    return html, content_url, state, False
                await asyncio.sleep(EMPTY_CONTENT_RETRY_DELAY_S)
                html, content_url, state = await read_document()
            return html, content_url, state, await asyncio.to_thread(_needs_another_look, html)

        html, content_url, state, blank = await read_settled_document()
        if screenshot and not captured and state.content_type != PDF_CONTENT_TYPE:
            for _ in range(PICTURE_ATTEMPTS):
                shot = await command("screenshot")
                captured = _result_object(shot, "screenshot").get("data")
                if not isinstance(captured, str) or not captured:
                    raise StarSearchProtocolError("StarSearch screenshot returned no picture")
                after, read = await read_state(), content_url or state.url or navigated_url
                # A move seen before the picture counts, whatever the address is now.
                stayed = not state.moved and (after.url is None or read is None or after.url == read)
                if stayed and _same_answer(state, after):
                    break
                # The browser moved on or loaded again, so this is a picture of another page.
                html, content_url, state, blank = await read_settled_document()
            else:
                raise HuginnRuntimeError(f"{shown(url)} kept changing, so no picture fits its text")
        if navigation is not None:
            final_url = content_url or state.url or navigated_url
            # A page can move on after navigate answered. A status goes only
            # with the document it was reported for.
            status = state.status
            if status is None and (navigated_url or url) == (final_url or url):
                status = navigated_status
            navigation.update(
                final_url=final_url,
                status=status,
                is_pdf=state.content_type == PDF_CONTENT_TYPE,
                blank=blank,
            )
        return html, captured, egress
    finally:
        leaving = asyncio.create_task(_leave(reader, writer, sid, answers_due, timeout + 15))
        _LEAVING.add(leaving)
        leaving.add_done_callback(_LEAVING.discard)
        if not answers_due:
            await asyncio.shield(leaving)


_LEAVING: set[asyncio.Task] = set()  # The event loop alone would forget a running task.


async def _skip_lines(reader: asyncio.StreamReader, count: int) -> None:
    for _ in range(count):
        if not await reader.readline():
            return


async def _leave(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, sid: Optional[str], answers_due: int, timeout: float
) -> None:
    """Close the session and the connection.

    The daemon finishes the command it is at before it reads this one, which can
    take a while. A caller whose time is up does not wait for it.
    """
    try:
        if sid:
            writer.write((json.dumps({"v": 1, "cmd": "close_session", "sid": sid}) + "\n").encode())
            await asyncio.wait_for(_skip_lines(reader, answers_due + 1), timeout)
    except Exception:
        pass
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass


_HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6"]


def _is_mostly_links(tag: Tag) -> bool:
    """True for a box that is a menu or a list of other pages, whatever its heading says."""
    links = [link.get_text(strip=True) for link in tag.find_all("a") if not link.find_parent(_HEADINGS)]
    headings = sum(len(heading.get_text(strip=True)) for heading in tag.find_all(_HEADINGS))
    text = len(tag.get_text(strip=True)) - headings
    return len(links) > 1 and sum(map(len, links)) >= 0.8 * text


def _is_only_controls(tag: Tag) -> bool:
    """True for a box to use and not to read, such as a cart or a sign-in."""
    return bool(tag.find(["form", "button"])) and not tag.find(["p", "pre"])


def _remove_page_frame(root: Tag, *, is_main_part: bool) -> None:
    """Remove the headers and side boxes that belong to the site and not to the text.

    In the main part of a page a <header> holds the title and the author, and an
    <aside> a warning or a note, so only menus and controls go there. On a page that does not
    mark its main part, nothing tells those from the site's own, so all go.
    """
    for aside in root.find_all("aside"):
        if not is_main_part or _is_mostly_links(aside) or _is_only_controls(aside):
            aside.decompose()
    for header in root.find_all("header"):
        belongs_to_text = header.find(_HEADINGS) or header.find_parent("article")
        is_frame = header.find("nav") or _is_mostly_links(header) or _is_only_controls(header)
        if not is_main_part or (is_frame and not belongs_to_text):
            header.decompose()


def _html_to_scrapedata(
    html: str,
    url: str,
    formats: List[OutputFormat],
    only_main_content: bool,
    *,
    include_tags: Optional[List[str]] = None,
    exclude_tags: Optional[List[str]] = None,
    screenshot: Optional[str] = None,
    egress: Optional[dict[str, Any]] = None,
    final_url: Optional[str] = None,
    status_code: Optional[int] = None,
    render_mode: str = "starsearch",
) -> ScrapeData:
    """Make the formats asked for from a page's HTML, however it was fetched.

    ``metadata.url`` is where the browser ended up; ``source_url`` is what was
    asked for. ``status_code`` is the daemon-reported document status, or 200
    when an older daemon doesn't report one.
    """
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    desc = soup.find("meta", attrs={"name": "description"})
    description = desc.get("content", "") if desc else ""
    lang_tag = soup.find("html")
    language = lang_tag.get("lang", "en") if lang_tag else "en"

    landed = final_url or url
    status_code = _http_status(status_code)
    metadata = {
        "url": landed,
        "source_url": url,
        "url_reported": final_url is not None,
        "redirected": landed != url if final_url else None,
        "title": title,
        "description": description,
        "language": language,
        "status_code": 200 if status_code is None else status_code,
        "status_code_reported": status_code is not None,
        "render_mode": render_mode,
    }
    if egress is not None:
        metadata["egress"] = egress
    wall = bot_wall(html, soup)
    if wall:
        # Some walls answer 200. status_code stays what the site said, and
        # scrape_failure() counts blocked_by as a failure.
        metadata["blocked_by"] = wall
        metadata["error"] = f"The site answered with a bot check ({wall}), not the page"
    result = ScrapeData(metadata=metadata)
    base_url = page_base_url(soup, landed)

    # Capture links from the FULL document before the nav/header/footer strip
    # below, so LINKS discovery can see the whole page (site mapping needs the
    # nav/menu links). Content formats still use the stripped content_el.
    all_page_links = absolute_links(soup, base_url)

    main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"})
    content_el = main if (main and only_main_content) else (soup.body or soup)
    if include_tags:
        selected = []
        for selector in include_tags:
            selected.extend(content_el.select(selector))
        selected_soup = BeautifulSoup("<main></main>", "html.parser")
        selected_root = selected_soup.main
        for element in selected:
            selected_root.append(BeautifulSoup(str(element), "html.parser"))
        content_el = selected_root
    for selector in exclude_tags or []:
        for element in content_el.select(selector):
            element.decompose()
    # A part that the caller picked, or a whole page, keeps each <header> and <aside>.
    if only_main_content and not include_tags:
        _remove_page_frame(content_el, is_main_part=content_el is main)
    for tag in content_el.find_all(["script", "style", "nav", "footer"]):
        tag.decompose()
    for tag in content_el.find_all(class_=is_noise_class):
        tag.decompose()
    content_links = absolute_links(content_el, base_url)
    make_links_absolute(content_el, base_url)

    for fmt in formats:
        if fmt == OutputFormat.HTML:
            result.html = str(content_el)
        elif fmt == OutputFormat.MARKDOWN:
            readable = copy.copy(content_el)
            unwrap_layout_tables(readable)
            md = markdownify.markdownify(str(readable), heading_style="ATX", bullets="-")
            result.markdown = re.sub(r"\n{3,}", "\n\n", md).strip()[:500_000]
        elif fmt == OutputFormat.RAW_HTML:
            result.raw_html = html
        elif fmt == OutputFormat.LINKS:
            # only_main_content=False (site mapping) wants every link, including
            # the nav/header/footer stripped from content_el above; the default
            # main-content path keeps links scoped to content_el, unchanged.
            if only_main_content or include_tags:
                result.links = content_links
            else:
                result.links = all_page_links
        elif fmt == OutputFormat.SCREENSHOT:
            result.screenshot = screenshot
    return result


def _gives_nothing(result: ScrapeData, formats: List[OutputFormat], *, is_blank: bool, picked: Any) -> bool:
    """True when a page holds nothing of what was asked for.

    A page without text is no such page when the site refused, or when the caller
    *picked* elements: that part may be empty. A splash page has a picture and no text.
    """
    metadata = result.metadata or {}
    refusal = metadata.get("blocked_by") or metadata["status_code"] >= 400
    no_text = OutputFormat.MARKDOWN in formats and not result.markdown and not (refusal or picked)
    return (is_blank or no_text) and not any((
        OutputFormat.LINKS in formats and result.links,
        OutputFormat.SCREENSHOT in formats and result.screenshot,
        OutputFormat.RAW_HTML in formats and has_elements(result.raw_html or ""),
        OutputFormat.HTML in formats and has_elements(result.html or ""),
    ))


async def scrape(
    url: str,
    formats: Optional[List[OutputFormat]] = None,
    only_main_content: bool = True,
    timeout: float = 45.0,
    retries: int = 3,
    *,
    actions: Optional[List[dict]] = None,
    wait_for: Optional[Any] = None,
    scroll: bool = False,
    include_tags: Optional[List[str]] = None,
    exclude_tags: Optional[List[str]] = None,
    cookies: Optional[Dict[str, str]] = None,
    proxy: Optional[Dict[str, str]] = None,
    locale: str = "en-US",
    allow_private_network: bool = False,
    progress: Optional[Progress] = None,
) -> Optional[ScrapeData]:
    """Scrape via StarSearch. Returns ScrapeData, or None if unavailable/blocked.

    Retries transient failures (a crashed session, a dropped connection) with
    backoff while there is time: *timeout* is for all tries together. While the
    browser is full it waits for a session, whatever *retries* says, and raises
    BrowserBusyError when none came free in time. A page that holds
    nothing of what was asked for (e.g. an SSRF-blocked or genuinely blank page,
    or a PDF in the viewer) is treated as permanent: no retry, raises
    StarSearchEmptyPageError saying where the browser ended up. Nor is there a
    retry after an action that may have changed something: *progress* says so.
    """
    progress = progress or Progress()
    addr = tcp_addr()
    if not addr:
        return None
    formats = formats or [OutputFormat.MARKDOWN]
    until = time.monotonic() + timeout
    session_until = until - min(1.0, timeout / 10)  # One that opens at the very end reads nothing.
    for attempt in range(retries):
        navigation: dict[str, Any] = {}
        try:
            wants_screenshot = OutputFormat.SCREENSHOT in formats or any(
                action_type(action) == "screenshot"
                for action in actions or []
            )
            visit = partial(
                _fetch_page,
                addr,
                url,
                actions=actions,
                wait_for=wait_for,
                scroll=scroll,
                screenshot=wants_screenshot,
                cookies=cookies,
                proxy=proxy,
                locale=locale,
                allow_private_network=allow_private_network,
                navigation=navigation,
                queue_until=session_until,
                progress=progress,
            )
            async with browser_places.PAGE_PLACES.page(session_until):
                html, screenshot_data, egress = await when_free(
                    lambda: visit(timeout=max(1.0, until - time.monotonic())), session_until
                )
            empty = StarSearchEmptyPageError(url, navigation.get("final_url"), navigation.get("status"))
            has_picture = OutputFormat.SCREENSHOT in formats and screenshot_data
            if navigation.get("is_pdf") or not (html or has_picture):
                raise empty
            # Parsing a large page takes seconds, so other requests get the loop meanwhile.
            result = await asyncio.to_thread(
                _html_to_scrapedata,
                html,
                url,
                formats,
                only_main_content,
                include_tags=include_tags,
                exclude_tags=exclude_tags,
                screenshot=screenshot_data,
                egress=egress,
                final_url=navigation.get("final_url"),
                status_code=navigation.get("status"),
            )
            picked = include_tags or exclude_tags
            if _gives_nothing(result, formats, is_blank=bool(navigation.get("blank")), picked=picked):
                raise empty
            if notes := navigation.get("notes"):
                result.metadata["notes"] = notes
            return result
        except (BrowserBusyError, InvalidSelectorError, CertificateInvalidError):
            # The time to wait for a session is used up, the caller has to change the request,
            # or a new session would get the same answer.
            raise
        except StarSearchEmptyPageError as blank:
            if navigation.get("refused") and blank.status != 429:
                raise StarSearchEmptyPageError(url, navigation.get("refused_at"), 429) from blank
            # Permanent: the page loaded and is empty. Retrying opens a new
            # browser session for the same answer.
            raise
        except Exception as exc:
            if navigation.get("refused"):
                # The host wants to be left alone, so no new session asks it again.
                raise StarSearchEmptyPageError(url, navigation.get("refused_at"), 429) from exc
            if daemon_category(exc) in _DOWNLOAD_CATEGORIES:
                # Permanent: the address is a file. A new session is offered the same one.
                raise FileDownloadError(url) from exc
            pause = 0.4 * (attempt + 1)
            if progress.may_have_acted or attempt == retries - 1 or time.monotonic() + pause + _LEAST_TRY_S > until:
                raise
            await asyncio.sleep(pause)


def _decode_bing_url(href: str) -> str:
    """Bing wraps results in /ck/a redirects with the target base64 in u=a1<b64>."""
    if "bing.com/ck/a" not in href:
        return href
    u = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("u", [""])[0]
    if u.startswith("a1"):
        b = u[2:] + "=" * (-len(u[2:]) % 4)
        try:
            return base64.urlsafe_b64decode(b).decode("utf-8", "ignore")
        except Exception:
            return href
    return href


def _decode_ddg_url(href: str) -> str:
    """DuckDuckGo wraps results in /l/?uddg=<url-encoded-target> redirects.

    Much simpler than Bing's base64 ``/ck/a`` wrapper: the real destination is
    a plain (percent-encoded) query param. Returns "" if it can't be resolved
    to an http(s) URL so callers never emit an unusable/unsafe link.
    """
    parsed = urllib.parse.urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path == "/l/":
        # Extract the raw (still percent-encoded) uddg value and unquote it
        # exactly once. parse_qs must NOT be used here: it already unquotes its
        # result (so an extra unquote double-decodes and corrupts a target that
        # contains percent-octets, e.g. ...%2520 -> %20 -> space) and it applies
        # form '+' -> space translation, which is wrong for a generic URL.
        uddg_raw = ""
        for pair in parsed.query.split("&"):
            if pair.startswith("uddg="):
                uddg_raw = pair[len("uddg="):]
                break
        target = urllib.parse.unquote(uddg_raw)
        if urllib.parse.urlparse(target).scheme in {"http", "https"}:
            return target
        return ""
    if parsed.scheme in {"http", "https"}:
        return href
    return ""


def _normalize_result_url(
    href: str,
    *,
    base_url: str,
    decode_bing: bool = False,
    decode_ddg: bool = False,
) -> str:
    """Return a safe absolute HTTP(S) destination from a SERP link.

    Search pages contain relative navigation links, tracking wrappers, and
    occasionally non-navigation schemes.  API consumers must receive the real
    destination URL so a follow-up scrape never silently navigates back into a
    search engine or executes a ``javascript:``/``data:`` URL.
    """
    try:
        candidate = resolve((href or "").strip(), base_url)
    except ValueError:
        return ""  # One broken address must not cost the other results.
    if decode_bing:
        candidate = _decode_bing_url(candidate)
    if decode_ddg:
        candidate = _decode_ddg_url(candidate)
        if not candidate:
            return ""
    parsed = web_parts(candidate)
    if parsed is None:
        return ""
    hostname = (parsed.hostname or "").lower()
    is_bing_host = hostname == "bing.com" or hostname.endswith(".bing.com")
    if decode_bing and is_bing_host and parsed.path == "/ck/a":
        # A malformed/unknown wrapper is not the requested destination. Do not
        # expose it as if it were a usable search result.
        return ""
    # Fragments are presentation-only and create duplicate API results.
    return urllib.parse.urlunsplit(parsed._replace(fragment=""))


def _parse_bing_serp(html: str, limit: int) -> List[Dict[str, str]]:
    """Parse a Bing SERP into [{title, link, snippet}] (link key matches _scrape_results)."""
    soup = BeautifulSoup(html, "html.parser")
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a")
        if not a or not a.get("href"):
            continue
        link = _normalize_result_url(
            a["href"],
            base_url="https://www.bing.com/search",
            decode_bing=True,
        )
        if not link or link in seen:
            continue
        seen.add(link)
        cap = li.select_one(".b_caption p") or li.select_one("p")
        out.append({
            "title": a.get_text(" ", strip=True),
            "link": link,
            "snippet": cap.get_text(" ", strip=True) if cap else "",
        })
        if len(out) >= limit:
            break
    return out


def _parse_brave_serp(html: str, limit: int) -> List[Dict[str, str]]:
    """Parse Brave Search's rendered web-result cards.

    Brave changes generated Svelte class suffixes frequently, so the parser
    deliberately anchors on the stable ``data-type=web`` result boundary and
    semantic title/content classes instead of build-specific class names.

    Raises LinksHiddenError when there are results and each one hides its page.
    """
    soup = BeautifulSoup(html, "html.parser")
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    hidden = 0
    for card in soup.select("div.snippet[data-type='web']"):
        anchor = card.select_one("a[href].l1") or card.select_one("a[href]")
        if not anchor:
            continue
        link = _normalize_result_url(
            anchor.get("href", ""),
            base_url="https://search.brave.com/search",
        )
        if not link or link in seen:
            continue
        # Brave hides the page behind a redirect of its own on purpose. It is no
        # address a caller can use or cite, and Huginn does not follow it.
        if urllib.parse.urlsplit(link).hostname == "search.brave.com":
            hidden += 1
            continue
        seen.add(link)
        title_el = card.select_one(".search-snippet-title") or card.select_one(".title")
        snippet_el = card.select_one(".generic-snippet .content") or card.select_one(
            ".generic-snippet"
        )
        title = title_el.get_text(" ", strip=True) if title_el else anchor.get_text(" ", strip=True)
        if not title:
            continue
        out.append(
            {
                "title": title,
                "link": link,
                "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
            }
        )
        if len(out) >= limit:
            break
    if hidden and not out:
        raise LinksHiddenError("Links hidden: brave shows results without the addresses of their pages")
    return out


def _parse_ddg_serp(html: str, limit: int) -> List[Dict[str, str]]:
    """Parse DuckDuckGo's html-endpoint SERP into [{title, link, snippet}].

    DuckDuckGo's ``/html/`` endpoint wraps every organic result in a
    ``/l/?uddg=`` redirect (unlike Bing's base64 ``/ck/a`` wrapper or Brave's
    direct destination links); ``_normalize_result_url`` unwraps it via
    ``decode_ddg=True``. Ad/zci blocks don't carry both the ``results_links``
    and ``web-result`` classes, so the selector naturally skips them.
    """
    soup = BeautifulSoup(html, "html.parser")
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    for result in soup.select(".result.results_links.web-result"):
        a = result.select_one("a.result__a")
        if not a or not a.get("href"):
            continue
        link = _normalize_result_url(
            a["href"],
            base_url="https://html.duckduckgo.com/html/",
            decode_ddg=True,
        )
        if not link or link in seen:
            continue
        seen.add(link)
        snippet_el = result.select_one("a.result__snippet") or result.select_one(".result__snippet")
        out.append({
            "title": a.get_text(" ", strip=True),
            "link": link,
            "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
        })
        if len(out) >= limit:
            break
    return out


# How the line above an empty list begins. A result can hold such words too, but further on.
# A line in another language is not known, so that page counts as unreadable.
_NO_RESULTS = re.compile(
    r"\s*(?:(?:there (?:are|were)\s+)?no\s+(?:more\s+|web\s+)?results|not many great matches)\b", re.IGNORECASE
)


def _says_no_results(page: BeautifulSoup) -> bool:
    return any(_NO_RESULTS.match(line) for line in (page.body or page).stripped_strings)


STARSEARCH_SEARCH_ENGINES = {
    "bing": {
        "url": "https://www.bing.com/search?q={query}",
        "parser": _parse_bing_serp,
    },
    "brave": {
        "url": "https://search.brave.com/search?q={query}&source=web",
        "parser": _parse_brave_serp,
    },
    "duckduckgo": {
        "url": "https://html.duckduckgo.com/html/?q={query}",
        "parser": _parse_ddg_serp,
    },
}


async def search_web(
    engine: str,
    query: str,
    limit: int = 5,
    retries: int = 3,
    *,
    proxy: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, str]] = None,
    queue_until: float = 0.0,
) -> List[Dict[str, Any]]:
    """Run one keyless, browser-rendered search engine through StarSearch.

    The engine URL is explicit and never substituted. A failure before the
    engine was contacted is tried again. Later ones are raised at once: a second
    request belongs to another turn in the search queue. An HTTP error and a
    blank page are failures too, and so is a page with no results that does not
    say so. An empty list means that the engine said it has none. A bot check or a 429 is a SearchBlockedError. *params* are more
    options for the engine's address, such as its time range. *queue_until* is as in _fetch_page().
    """
    config = STARSEARCH_SEARCH_ENGINES.get(engine)
    if config is None:
        raise HuginnValueError(f"The search engine must be one of {', '.join(STARSEARCH_SEARCH_ENGINES)}")
    addr = tcp_addr()
    if not addr:
        raise HuginnRuntimeError("StarSearch TCP is not configured")
    url = config["url"].format(query=urllib.parse.quote_plus(query))
    if params:
        url += "&" + urllib.parse.urlencode(params)
    too_many = SearchBlockedError(f"{engine} answered HTTP 429, too many requests")
    for attempt in range(retries):
        navigation: dict[str, Any] = {}
        try:
            html, _, egress = await _fetch_page(
                addr, url, proxy=proxy, navigation=navigation, queue_until=queue_until
            )
            navigation["asked"] = True
            if navigation.get("refused"):
                raise too_many
            status = navigation.get("status") or 200
            page = BeautifulSoup(html, "html.parser")
            if wall := bot_wall(html, page):
                raise SearchBlockedError(f"{engine} answered with a bot check ({wall} captcha), not results")
            if status >= 400:
                raise HuginnRuntimeError(f"{engine} answered HTTP {status}")
            results = config["parser"](html, limit)
            if not results and shows_nothing(page):
                raise HuginnRuntimeError(f"{engine} returned an empty rendered document")
            if not results and not _says_no_results(page):
                raise HuginnRuntimeError(f"{engine} gave a page that shows no results and does not say there are none")
            return [{**result, "_egress": egress} for result in results]
        except SearchBlockedError:
            raise
        except Exception as exc:
            if navigation.get("refused") or navigation.get("status") == 429:
                raise too_many from exc
            # The caller waits for a free browser. It knows how long.
            if navigation.get("asked") or is_browser_full(exc) or attempt == retries - 1:
                raise
            await asyncio.sleep(0.4 * (attempt + 1))
    raise HuginnRuntimeError(f"{engine} was not asked")


async def search_bing(
    query: str,
    limit: int = 5,
    retries: int = 3,
    *,
    proxy: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Compatibility wrapper for StarSearch-rendered Bing search."""
    return await search_web("bing", query, limit, retries, proxy=proxy)


if __name__ == "__main__":
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else "https://example.com"
    os.environ.setdefault("HUGINN_STARSEARCH_TCP", "127.0.0.1:7676")
    data = asyncio.run(scrape(target))
    assert data is not None, "StarSearch scrape returned None (daemon down?)"
    print("render_mode:", data.metadata.get("render_mode"), "| title:", data.metadata.get("title"))
    print("markdown[:300]:", (data.markdown or "")[:300])
    assert data.markdown, "expected markdown content"
    print("PASS")
