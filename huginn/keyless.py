"""What protects a server that has no key: it answers only to this machine, and not to pages of other sites.

With a key nothing here applies. A page cannot know the key, and behind a reverse
proxy the Host and Origin headers name the public site.
"""

import ipaddress
from typing import Collection, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from . import _branding
from .errors import HuginnRuntimeError

_SET_A_KEY = f"Set {_branding.env_prefix}_API_KEY or {_branding.env_prefix}_API_KEY_FILE"


def _is_loopback(host: str) -> bool:
    """True only for a name or address that no other machine can reach."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_in(address: str) -> str:
    try:
        return urlsplit(address).hostname or ""
    except ValueError:
        return ""


def require_loopback(host: str) -> None:
    """Refuse to start without a key on an address that other machines can reach."""
    if not _is_loopback(host):
        raise HuginnRuntimeError(
            f"Not started: without a key, anyone who can reach {host} could use this server. "
            f"{_SET_A_KEY}, or listen on 127.0.0.1."
        )


def _is_from_another_site(origin: Optional[str], sec_fetch_site: Optional[str], trusted: Collection[str]) -> bool:
    """Only a browser sends these headers. A page of this machine may ask, and so may a trusted origin."""
    if origin is None:
        return sec_fetch_site == "cross-site"
    return origin not in trusted and not _is_loopback(_host_in(origin))


def refuse_other_sites(request: Request, trusted_origins: Collection[str]) -> None:
    """Refuse a request that a page of another site made a browser send.

    Such a page can point its own name at 127.0.0.1, and then its name stands in
    Host. Or it asks 127.0.0.1 itself, and then its site stands in Origin.
    """
    if not _is_loopback(_host_in(f"//{request.headers.get('host', '')}")):
        raise HTTPException(
            status_code=421,
            detail=f"Without a key this server answers only to localhost and 127.0.0.1. {_SET_A_KEY} to use another name.",
        )
    if _is_from_another_site(request.headers.get("origin"), request.headers.get("sec-fetch-site"), trusted_origins):
        raise HTTPException(
            status_code=403,
            detail=f"Without a key this server refuses pages of other sites. {_SET_A_KEY}, "
            f"or name the page's origin in {_branding.env_prefix}_CORS_ORIGINS.",
        )
