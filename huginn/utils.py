"""
Huginn shared utilities — helpers used across routers and tasks.

Extracted from api.py to keep routers focused on route definitions.
"""

import json
import logging
from typing import Any, Optional

from fastapi import Header, HTTPException, Request

from .config import HuginnConfig
from .errors import HuginnRuntimeError
from .keyless import refuse_other_sites
from .models import ErrorCode, ScrapeData, ScrapeOptions
from .page_actions import ActionsMayBeDoneError
from .state import get_state
from .web_address import own_words

logger = logging.getLogger(__name__)

# Persistent caches created before socket enforcement can contain the former
# provider-only egress shape. Include this in every scrape-derived cache key so
# an upgrade cannot relabel old unenforced content as gateway-attested output.
EGRESS_CACHE_CONTRACT = "starsearch_socket_gateway_v1"

# SSE format helper — avoids f-string issues with newlines
_SSE_TEMPLATE = "event: {}\ndata: {}\n\n"


def sse_event(event: str, data: dict) -> str:
    """Format an SSE event: event line + data line + blank line."""
    return _SSE_TEMPLATE.format(event, json.dumps(data))


def _map_exception_to_error_code(e: Exception) -> Optional[str]:
    """Map exception type to Huginn ErrorCode string."""
    if isinstance(e, UnreadablePageError):
        return e.code
    if isinstance(e, ActionsMayBeDoneError):
        return _map_exception_to_error_code(e.cause)
    name = type(e).__name__.lower()
    mapping = {
        "unsupportedrendermodeerror": ErrorCode.UNSUPPORTED_OPTION,
        "unsupportedstarsearchoptionerror": ErrorCode.UNSUPPORTED_OPTION,
        "unsupporteddocumentoptionerror": ErrorCode.UNSUPPORTED_OPTION,
        "unsupporteddocumentformaterror": ErrorCode.UNSUPPORTED_FORMAT,
        "timeouterror": ErrorCode.TIMEOUT,
        "httpx.timeout": ErrorCode.TIMEOUT,
        "httpx.connecterror": ErrorCode.CONNECTION_ERROR,
        "circuitopenerror": ErrorCode.CIRCUIT_OPEN,
        "starsearchemptypageerror": ErrorCode.EMPTY_CONTENT,
        "filedownloaderror": ErrorCode.FILE_DOWNLOAD,
        "browserbusyerror": ErrorCode.BROWSER_BUSY,
        "certificateinvaliderror": ErrorCode.SSL_ERROR,
        "valueerror": ErrorCode.INVALID_URL,
        "urllib.error.httperror": ErrorCode.UPSTREAM_ERROR,
        "playwright.timeout": ErrorCode.TIMEOUT,
    }
    for key, code in mapping.items():
        if key in name:
            return code
    return ErrorCode.NAVIGATION_FAILED


def build_proxy_dict(config: HuginnConfig) -> Optional[dict]:
    """Legacy single-endpoint helper kept for third-party imports.

    Suite request paths use ``get_proxy_provider`` so rotation and failure
    policy cannot be bypassed by this compatibility function.
    """
    if not config.proxy.server:
        return None
    proxy = {"server": config.proxy.server}
    if config.proxy.username:
        proxy["username"] = config.proxy.username
    if config.proxy.password:
        proxy["password"] = config.proxy.password
    return proxy


def get_proxy_provider(config: HuginnConfig):
    """Return the process provider, lazily creating it for lifespan-free tests."""
    from .proxy import build_proxy_provider

    state = get_state()
    if state.proxy_provider is None:
        state.proxy_provider = build_proxy_provider(config)
    return state.proxy_provider


def build_egress_metadata(existing: Any, provider: Any, lease: Any) -> dict[str, Any]:
    """Preserve StarSearch proof while adding Huginn provider selection."""
    configured = bool(lease and lease.configured)
    provider_metadata = {
        "mode": provider.mode,
        "proxied": configured,
        "endpoint": lease.endpoint.label if configured and lease.endpoint else None,
    }
    if isinstance(existing, dict) and existing.get("gateway_enforced") is True:
        return {**existing, "provider": provider_metadata}
    return {
        "gateway_enforced": False,
        "mode": "upstream" if configured else "direct",
        "resolution": None,
        "provider": provider_metadata,
    }


def attach_egress_metadata(data: ScrapeData, provider: Any, lease: Any) -> None:
    """Preserve StarSearch's enforcement proof and add Huginn routing context.

    The provider reports selection/health policy; only StarSearch can attest
    that the browser was actually forced through its socket gateway. Non-
    StarSearch fallback results are therefore marked explicitly unenforced.
    """
    data.metadata = data.metadata or {}
    data.metadata["egress"] = build_egress_metadata(
        data.metadata.get("egress"), provider, lease
    )


def proxy_failure_likely(status: int | None = None, message: str = "") -> bool:
    """Classify failures that should affect proxy health, not ordinary target 4xx."""
    lowered = message.lower()
    return status in {407, 429, 502, 503, 504} or any(
        marker in lowered
        for marker in (
            "proxy authentication",
            "proxy connection",
            "err_proxy",
            "err_tunnel",
            "connection reset",
            "connection refused",
            "timed out",
            "timeout",
        )
    )


def scrape_failure(data: Optional[ScrapeData]) -> Optional[tuple[int, str]]:
    """Return ``(status, message)`` when a scraper result represents failure.

    Scraper backends intentionally return structured ``ScrapeData`` for several
    terminal failures instead of raising. Routers, crawlers, and caches must not
    mistake that transport-level return for a successful page.
    """
    if data is None:
        return 500, "Scraper returned no data"
    metadata = data.metadata or {}
    try:
        status = int(metadata.get("status_code", 200))
    except (TypeError, ValueError):
        status = 500
    if metadata.get("blocked_by"):
        # A bot check often answers 200. metadata.status_code keeps what it said.
        return max(status, 403), str(metadata.get("error") or "The site answered with a bot check")
    if status >= 400:
        return status, str(metadata.get("error") or f"Upstream returned HTTP {status}")
    return None


def failure_code(data: Optional[ScrapeData], status: int) -> ErrorCode:
    """The code for a scrape that scrape_failure() called a failure.

    A bot check comes with any status, and trying again later does not help.
    """
    if data is not None and (data.metadata or {}).get("blocked_by"):
        return ErrorCode.CAPTCHA_DETECTED
    return ErrorCode.from_http_status(status)


class UnreadablePageError(HuginnRuntimeError):
    """A page gave no content that can be used. It says nothing about what the page holds."""

    def __init__(self, message: str, code: ErrorCode, status: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.status = status

    @classmethod
    def because(cls, exc: Exception, url: str) -> "UnreadablePageError":
        return cls(own_words(exc, url), _map_exception_to_error_code(exc))


def require_page(data: Optional[ScrapeData]) -> None:
    """Raise UnreadablePageError when a scraper result is a failure and no page."""
    failure = scrape_failure(data)
    if failure:
        status, message = failure
        circuit_open = bool(data and (data.metadata or {}).get("circuit_open"))
        raise UnreadablePageError(message, ErrorCode.CIRCUIT_OPEN if circuit_open else failure_code(data, status), status)


def scrape_options_kwargs(options: Optional[ScrapeOptions]) -> dict[str, Any]:
    """Translate public ScrapeOptions into the internal Scraper call contract."""
    if options is None:
        return {}
    return {
        "headers": options.headers,
        "wait_for": options.wait_for,
        "actions": [action.model_dump(mode="json", exclude_none=True) for action in options.actions]
        if options.actions else None,
        "include_tags": options.include_tags,
        "exclude_tags": options.exclude_tags,
        "only_main_content": options.only_main_content,
        "timeout": options.timeout,
        "max_retries": options.max_retries,
        "scroll": options.scroll,
        "render_mode": options.render_mode,
        "skip_tls_verification": options.skip_tls_verification,
        "mobile": options.mobile,
        "block_ads": options.block_ads,
        "remove_base64_images": options.remove_base64_images,
        "change_tracking": options.change_tracking,
        "cookies": options.cookies,
        "location": options.location.model_dump(exclude_none=True)
        if options.location else None,
    }


def make_verify_api_key(config: HuginnConfig):
    """Create a verify_api_key dependency bound to the app's config."""

    async def verify_api_key(request: Request, authorization: Optional[str] = Header(None)):
        """Ask for the key. A server without one refuses what a page of another site sends."""
        if not config.server.api_key:
            refuse_other_sites(request, config.server.trusted_origins())
            return True
        if not authorization:
            raise HTTPException(status_code=401, detail="Missing Authorization header")
        token = authorization.removeprefix("Bearer ").strip()
        if token != config.server.api_key:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return True

    return verify_api_key
