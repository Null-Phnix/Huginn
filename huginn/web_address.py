"""The one place that takes web addresses apart: to check, resolve, compare and show them."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Optional
from urllib.parse import SplitResult, unquote, urlsplit, urlunsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}
_NET_CODE = re.compile(r"net::ERR_[A-Z_]+")
# A browser refuses a host name with one of these in it.
_NOT_IN_A_HOST = frozenset("#/<>?@[\\]^|%")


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


def without_credentials(address: str) -> str:
    """The same address with no user name and password. For a field that names a page."""
    if "@" not in address:
        return address
    try:
        netloc = urlsplit(address).netloc
    except ValueError:
        return shown(address)
    if "@" not in netloc:
        return address
    # The authority stands between the first "//" and the path. Nothing else is touched.
    before, mark, rest = address.partition("//")
    end = re.search(r"[/?#]|$", rest).start()
    cleaned = before + mark + rest[:end].rpartition("@")[2] + rest[end:]
    # A line break inside the "//" would hide the place.
    return shown(address) if "@" in urlsplit(cleaned).netloc else cleaned


def shown(address: Any) -> str:
    """Scheme, host and path, for an error or a log.

    A user name, password, query or fragment can be a secret, so none is shown.
    """
    parts = web_parts(address)
    if parts is None:
        return "an address that is not a usable web address"
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def own_words(exc: BaseException, address: Any = None) -> str:
    """What to tell a caller about an error.

    An error class of Huginn's own says it in its own text. The text of any
    other error can quote a whole address or a key, so only its kind is given,
    with the site of *address*. An HTTP status and a code such as
    net::ERR_NAME_NOT_RESOLVED are kept, because they say what to do.
    """
    kind = type(exc)
    library = kind.__module__.partition(".")[0]
    said = getattr(exc, "public", None)  # Words for a caller beside a text that is not for one.
    if library == "huginn" and said is None:
        return str(exc) or kind.__name__
    said = said or (kind.__name__ if library == "builtins" else f"{library} raised {kind.__name__}")
    status = getattr(getattr(exc, "response", None), "status_code", None)
    code = f"HTTP {status}" if type(status) is int else "".join(_NET_CODE.findall(str(exc))[:1])
    site = origin(address)
    return said + (f" ({code})" if code else "") + (f" at {site[1]}" if site else "")
