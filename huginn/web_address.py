"""The one place that takes web addresses apart: to check, resolve, compare and show them."""

from __future__ import annotations

import ipaddress
import re
import traceback
from typing import Any, Optional
from urllib.parse import SplitResult, unquote, urldefrag, urljoin, urlsplit, urlunsplit

from .errors import CertificateInvalidError, StarSearchError, text_of

_DEFAULT_PORTS = {"http": 80, "https": 443}
_NET_CODE = re.compile(r"net::(ERR_[A-Z0-9_]+)")
# The browser codes that say what is wrong with a site. Only a known one is passed on.
_NET_CODES = frozenset(
    "ERR_ABORTED ERR_ADDRESS_UNREACHABLE ERR_BLOCKED_BY_CLIENT ERR_BLOCKED_BY_RESPONSE ERR_CERT_AUTHORITY_INVALID "
    "ERR_CERT_COMMON_NAME_INVALID ERR_CERT_DATE_INVALID ERR_CERT_REVOKED ERR_CONNECTION_ABORTED ERR_CONNECTION_CLOSED "
    "ERR_CONNECTION_REFUSED ERR_CONNECTION_RESET ERR_CONNECTION_TIMED_OUT ERR_EMPTY_RESPONSE ERR_FAILED "
    "ERR_HTTP2_PROTOCOL_ERROR ERR_HTTP_RESPONSE_CODE_FAILURE ERR_INTERNET_DISCONNECTED ERR_INVALID_AUTH_CREDENTIALS "
    "ERR_INVALID_RESPONSE ERR_INVALID_URL ERR_NAME_NOT_RESOLVED ERR_NAME_RESOLUTION_FAILED ERR_NETWORK_CHANGED "
    "ERR_PROXY_AUTH_REQUESTED ERR_PROXY_AUTH_UNSUPPORTED ERR_PROXY_CERTIFICATE_INVALID ERR_PROXY_CONNECTION_FAILED "
    "ERR_QUIC_PROTOCOL_ERROR ERR_SOCKS_CONNECTION_FAILED ERR_SOCKS_CONNECTION_HOST_UNREACHABLE "
    "ERR_SSL_PROTOCOL_ERROR ERR_SSL_VERSION_OR_CIPHER_MISMATCH ERR_TIMED_OUT ERR_TOO_MANY_REDIRECTS "
    "ERR_TUNNEL_CONNECTION_FAILED ERR_UNKNOWN_URL_SCHEME ERR_UNSAFE_PORT".split()
)
# A browser refuses a host name with one of these in it.
_NOT_IN_A_HOST = frozenset("#/<>?@[\\]^|%")
_NO_PARTS = SplitResult("", "", "", "", "")


def _usable_host(parts: SplitResult) -> bool:
    """Raises ValueError for brackets with no IPv6 address in them."""
    if parts.netloc.rpartition("@")[2].startswith("["):
        return bool(ipaddress.IPv6Address(parts.hostname or ""))
    host = unquote(parts.hostname or "")
    return bool(host) and not any(c in _NOT_IN_A_HOST or c.isspace() or not c.isprintable() for c in host)


def web_parts(address: Any) -> Optional[SplitResult]:
    """The parts of a usable web address, or None.

    Usable means http or https, a host name that can exist, and a valid port.
    """
    if not isinstance(address, str):
        return None
    try:
        parts = urlsplit(address)
        parts.port  # Raises for a port that is no number, or too large.
        return parts if parts.scheme in _DEFAULT_PORTS and _usable_host(parts) else None
    except ValueError:
        return None


def parts_of(address: Any) -> SplitResult:
    """The parts of an address that a page, a file, a search engine or a stored row gave. Never raises.

    One that cannot be taken apart, or whose port is no port, has empty parts, so
    that it is on no site and passes no check.
    """
    try:
        parts = urlsplit(address) if isinstance(address, str) else _NO_PARTS
        parts.port  # Raises for a port that is no number, or too large.
        return parts
    except ValueError:
        return _NO_PARTS


def cut(address: str) -> tuple[str, str, str, str]:
    """The site with its scheme and login, the path, the query and the fragment, each with the mark before it.

    Together they are the same text again, also for a broken address, of which parts_of() says nothing.
    """
    rest, hash_mark, fragment = address.partition("#")
    rest, mark, query = rest.partition("?")
    has_site = re.match(r"\s*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//", rest)  # Not in "items//detail", which is a path.
    end = has_site.end() if has_site else 0
    host, slash, path = rest[end:].partition("/") if has_site else ("", "", rest)
    return rest[:end] + host, slash + path, mark + query, hash_mark + fragment


def joined(base: str, link: Any) -> str:
    """The address that *link* means on the page *base*, without its fragment. "" for one that cannot be read."""
    try:
        return urldefrag(urljoin(base, link)).url if isinstance(link, str) else ""
    except ValueError:
        return ""


def origin(address: Any) -> Optional[tuple[str, str, int]]:
    """Scheme, host and port together. Two addresses are of one site when these are equal."""
    parts = web_parts(address)
    if parts is None:
        return None
    port = _DEFAULT_PORTS[parts.scheme] if parts.port is None else parts.port
    return parts.scheme, parts.hostname or "", port


def has_default_port(address: Any) -> bool:
    """False for an address on a port of its own, which is another site. http on 443 is one too."""
    found = origin(address)
    return found is not None and found[2] == _DEFAULT_PORTS[found[0]]


def _without_dots(path: str) -> str:
    """The path with "." and ".." worked out. An empty part counts, as it does in a browser."""
    kept: list[str] = []
    parts = path.split("/")[1:]
    for index, part in enumerate(parts):
        dots = part.lower().replace("%2e", ".")
        if dots not in (".", ".."):
            kept.append(part)
            continue
        if dots == ".." and kept:
            kept.pop()
        if index == len(parts) - 1:
            kept.append("")
    return "/" + "/".join(kept)


def resolve(link: str, base: str) -> str:
    """The address that *link* means on the page *base*. Raises ValueError for a broken one.

    urljoin does this too, but it drops the empty part of "/files//report", and
    that can be another document.
    """
    to, at = urlsplit(link), urlsplit(base)
    if to.netloc or (to.scheme and to.scheme != at.scheme):
        return urlunsplit(to._replace(scheme=to.scheme or at.scheme))
    if not at.netloc:
        return link  # Nothing to start from.
    path, query = to.path, to.query
    if not path:
        # "?" with nothing after it asks for the page without its query.
        path, query = at.path, query if "?" in link.partition("#")[0] else at.query
    elif path.startswith("/"):
        path = _without_dots(path)
    else:
        path = _without_dots(f"{at.path.rpartition('/')[0]}/{path}")
    return urlunsplit((at.scheme, at.netloc, path, query, to.fragment))


def without_credentials(address: Any) -> str:
    """The same address with no user name and password. For a field that names a page. Never raises."""
    if not isinstance(address, str):
        return shown(address)
    if "@" not in address:
        return address
    try:
        if "@" not in urlsplit(address).netloc:
            return address
        # The authority stands between the first "//" and the path. Nothing else is touched.
        before, mark, rest = address.partition("//")
        end = re.search(r"[/?#]|$", rest).start()
        cleaned = before + mark + rest[:end].rpartition("@")[2] + rest[end:]
        # A line break inside the "//" would hide the place.
        return shown(address) if "@" in urlsplit(cleaned).netloc else cleaned
    except ValueError:  # Also for what is left when the name is gone, as in "http://a]@[::1/".
        return shown(address)


def shown(address: Any) -> str:
    """Scheme, host and path, for an error or a log.

    A user name, password, query or fragment can be a secret, so none is shown.
    """
    parts = web_parts(address)
    if parts is None:
        return "an address that is not a usable web address"
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def _http_status(exc: BaseException) -> Optional[int]:
    """The status in an HTTP library's error, when it has a real one."""
    try:
        status = exc.response.status_code  # type: ignore[attr-defined]
    except Exception:  # There is none, or the library's own code fails.
        return None
    return status if type(status) is int and 100 <= status <= 999 else None


def own_words(exc: BaseException, address: Any = None) -> str:
    """What to tell a caller about an error.

    An error class of Huginn's own says it in its own text. The text of any
    other error can quote a whole address or a key, so only its kind is given,
    with the site of *address*. An HTTP status and a code such as
    net::ERR_NAME_NOT_RESOLVED are kept, because they say what to do.
    """
    kind = type(exc)
    library = kind.__module__.partition(".")[0]
    text = text_of(exc)
    if isinstance(exc, (StarSearchError, CertificateInvalidError)):
        said = exc.public
    elif library == "huginn":
        return text or kind.__name__
    else:
        said = kind.__name__ if library == "builtins" else f"{library} raised {kind.__name__}"
    status = _http_status(exc)
    known = [f"net::{code}" for code in _NET_CODE.findall(text) if code in _NET_CODES]
    code = f"HTTP {status}" if status else "".join(known[:1])
    site = origin(address)
    advice = getattr(exc, "advice", "")
    return said + (f" ({code})" if code else "") + (f" at {site[1]}" if site else "") + (f". {advice}" if advice else "")


def own_words_and_place(exc: BaseException) -> str:
    """For a log: own_words(), and the lines of code the error passed through.

    logging's own traceback ends with the whole text of the error.
    """
    return "\n".join([own_words(exc), *traceback.format_tb(exc.__traceback__)]).rstrip()
