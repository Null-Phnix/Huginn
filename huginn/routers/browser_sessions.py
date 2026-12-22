"""Authenticated, local Browserbase-style session lifecycle over StarSearch."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import re
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..config import HuginnConfig
from ..errors import HuginnValueError, text_of
from ..models import (
    BrowserCommand,
    BrowserContextDeleteResponse,
    BrowserContextListResponse,
    BrowserContextPruneRequest,
    BrowserContextPruneResponse,
    BrowserContextRecoverRequest,
    BrowserContextRecoverResponse,
    BrowserDownloadListResponse,
    BrowserSessionCloseResponse,
    BrowserSessionCommandRequest,
    BrowserSessionCommandResponse,
    BrowserSessionCreateRequest,
    BrowserSessionListResponse,
    BrowserSessionResponse,
    ErrorCode,
)
from ..proxy import ProxyConfigurationError, ProxyEndpoint, ProxyUnavailable
from ..session_downloads import (
    PieceError,
    checked_began,
    checked_downloads,
    checked_id,
    checked_piece,
    content_disposition,
    daemon_category,
    is_unknown_command,
)
from ..starsearch_scrape import daemon_command, daemon_status, validate_egress_descriptor
from ..state import get_state
from ..utils import get_proxy_provider, proxy_failure_likely
from ..web_address import own_words, shown

logger = logging.getLogger(__name__)

# How long to wait for StarSearch to close a session that nobody will use.
_DISCARD_SECONDS = 10.0
# The loop keeps only a weak reference to a task, so running closes are held here.
_closing: set[asyncio.Task[None]] = set()

_CONTEXT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# A successful session launch, DOM interaction, or close says nothing about the
# configured proxy's ability to reach the network.  `navigate` is currently the
# only public command whose successful daemon response proves an egress request
# completed through the session's proxy.


def _proves_proxy_egress(req: BrowserSessionCommandRequest) -> bool:
    if req.command is not BrowserCommand.NAVIGATE or not req.url:
        return False
    try:
        return urllib.parse.urlsplit(req.url).scheme.lower() in {"http", "https"}
    except ValueError:
        return False


def _timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _public_session(session_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    result = {
        "id": session_id,
        "status": metadata.get("status", "active"),
        "created_at": _timestamp(metadata["created_at"]),
        "last_active_at": _timestamp(metadata["last_active_at"]),
        "expires_at": _timestamp(metadata["expires_at"]),
        "locale": metadata["locale"],
        "human_level": metadata["human_level"],
        "allowed_domains": metadata["allowed_domains"],
        "allow_internal_network": metadata["allow_internal_network"],
        "allow_evaluate": metadata.get("allow_evaluate", False),
        "allow_cookie_access": metadata.get("allow_cookie_access", False),
        "allow_downloads": metadata.get("allow_downloads", False),
        "proxy_configured": metadata["proxy_configured"],
        "egress": metadata["egress"],
        "daemon_instance_id": metadata.get("daemon_instance_id"),
    }
    if metadata.get("context"):
        result["context"] = metadata["context"]
    if metadata.get("warning"):
        result["warning"] = metadata["warning"]
    return result


def _require(value: Any, field: str, command: BrowserCommand) -> Any:
    if value is None or value == "":
        raise HTTPException(
            status_code=400,
            detail={
                "code": "missing_command_field",
                "message": f"{field} is required for {command.value}",
            },
        )
    return value


def _safe_daemon_error(exc: Exception, secret: str | None = None) -> str:
    """Keep useful daemon categories while never reflecting proxy credentials."""
    message = own_words(exc)
    if secret:
        message = message.replace(secret, "[redacted]")
    return message[:1000]


def _require_context_auth(config: HuginnConfig) -> None:
    """Persistent browser data is unavailable on an anonymously configured API."""
    if not config.server.api_key:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "persistent_context_auth_required",
                "message": (
                    "Configure HUGINN_API_KEY or HUGINN_API_KEY_FILE before using "
                    "persistent browser contexts"
                ),
                "layer": "huginn-security",
                "retryable": False,
            },
        )


def _require_download_auth(config: HuginnConfig) -> None:
    """Downloaded files go back only to the key that opened the session, so a key must exist."""
    if not config.server.api_key:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "downloads_auth_required",
                "message": (
                    "Configure HUGINN_API_KEY or HUGINN_API_KEY_FILE before allowing "
                    "browser downloads"
                ),
                "layer": "huginn-security",
                "retryable": False,
            },
        )


def _caller_key(authorization: str | None) -> str:
    """A digest of the caller's API key. A session's files go back only to the same key."""
    token = (authorization or "").removeprefix("Bearer ").strip()
    return hashlib.sha256(token.encode()).hexdigest()


def _download_error(
    status: int, code: str, message: str, *, layer: str = "huginn", retryable: bool = False
) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": code, "message": message, "layer": layer, "retryable": retryable},
    )


def _starsearch_without_downloads() -> HTTPException:
    return _download_error(
        502,
        "starsearch_downloads_unsupported",
        "This StarSearch daemon has no download commands. Update StarSearch.",
        layer="starsearch",
    )


def _downloads_off() -> HTTPException:
    return _download_error(
        403,
        "downloads_disabled",
        "This session has downloads off, so the browser keeps no files. "
        "Open a new session with allow_downloads=true.",
    )


# What StarSearch answers when it no longer has a session, or has closed it
# itself (a visit it could not stop, a download folder it could not keep
# inside its limit). Either way the session is gone for good.
_SESSION_GONE = frozenset({"SessionNotFound", "SessionClosed"})


def _session_is_gone(exc: Exception) -> bool:
    return daemon_category(exc) in _SESSION_GONE


# Commands that change the page or act on the site. A failed one may have done so already.
_ACTING_COMMANDS = frozenset({
    BrowserCommand.CLICK,
    BrowserCommand.TYPE,
    BrowserCommand.PRESS,
    BrowserCommand.SCROLL,
    BrowserCommand.EVALUATE,
    BrowserCommand.GO_BACK,
    BrowserCommand.GO_FORWARD,
})

# What StarSearch refuses before it touches the page, each time it is asked.
_ALWAYS_REFUSED = frozenset({"CapabilityDenied", "InjectionDetected"})

_TYPED_AT_MOST = re.compile(r"StarSearch type failed: TypeIncomplete: (at most \d+ of \d+ characters)\b")


async def _typed_nothing(exc: Exception) -> bool:
    """Whether a failed ``type`` left the field as it was.

    An older daemon says TypeFailed also when a part was typed. The one that
    tells the two apart came with ``press_key``.
    """
    return daemon_category(exc) == "TypeFailed" and "press_key" in ((await daemon_status()).get("features") or [])


def _command_error(command: BrowserCommand, exc: Exception, *, not_done: bool = False) -> HTTPException:
    """The answer for a failed command. Retryable only when a second try cannot do a thing twice."""
    category = daemon_category(exc)
    code, message, retryable = "browser_command_failed", _safe_daemon_error(exc), False
    if category in _SESSION_GONE:
        message += ". StarSearch no longer has this session. Open a new one."
    elif category == "TypeIncomplete":
        code = "type_incomplete"
        typed = _TYPED_AT_MOST.match(text_of(exc))
        message = (
            f"Only a part of the text was typed{f', {typed.group(1)}' if typed else ''}. "
            "Read or clear the field before you type again."
        )
    elif command == BrowserCommand.PRESS and is_unknown_command(exc):
        code = "starsearch_press_unsupported"
        message = "This StarSearch daemon cannot press a key. Nothing was pressed. Update StarSearch."
    elif not_done or command not in _ACTING_COMMANDS or category == "ElementNotFound":
        retryable = category not in _ALWAYS_REFUSED
    elif category not in _ALWAYS_REFUSED:
        message += ". It may have been done all the same. Look at the page before you do it again."
    return HTTPException(
        status_code=502,
        detail={"code": code, "message": message, "layer": "starsearch", "retryable": retryable},
    )


# A daemon category mapped to the status, the code, and whether to ask again.
_DOWNLOAD_ERRORS = {
    "DownloadNotFound": (404, "download_not_found", False),
    "DownloadNotComplete": (409, "download_incomplete", True),
    "InvalidDownloadId": (422, "invalid_download_id", False),
    "CapabilityDenied": (403, "downloads_disabled", False),
}


def _daemon_download_error(exc: Exception) -> HTTPException:
    # No check for an old daemon here: one that restarted older ends the session
    # first (browser_session_interrupted), and _confirm_downloads ran at its start.
    message = _safe_daemon_error(exc)
    category = daemon_category(exc)
    if category == "DownloadNotComplete":
        message = (
            "The download is not complete yet. List the downloads again and fetch it "
            "when complete is true."
        )
    mapped = _DOWNLOAD_ERRORS.get(category)
    if mapped:
        status, code, retryable = mapped
        return _download_error(status, code, message, layer="starsearch", retryable=retryable)
    return _download_error(
        502, "browser_download_failed", message, layer="starsearch", retryable=True
    )


async def _close_unseen_session(session_id: str) -> None:
    try:
        payload = {"v": 1, "cmd": "close_session", "sid": session_id}
        await asyncio.wait_for(daemon_command(payload), _DISCARD_SECONDS)
    except Exception as exc:
        # Only the kind of error: the daemon's detail can hold an address.
        logger.warning(
            "StarSearch did not close a new session that nobody will use: %s",
            daemon_category(exc) or type(exc).__name__,
        )


async def _discard_session(session_id: str) -> None:
    """Close a session Huginn will not hand out. The caller's error matters more than this one.

    The close goes on when the request is cancelled meanwhile, because nobody
    else knows this session.
    """
    closing = asyncio.create_task(_close_unseen_session(session_id))
    _closing.add(closing)
    closing.add_done_callback(_closing.discard)
    await asyncio.shield(closing)


async def _confirm_downloads(session_id: str) -> None:
    """Ask a new session for its file list, so a daemon without downloads is refused before any visit.

    An older daemon accepts the download capability and ignores it, and its
    browser then saves files into the daemon user's home folder.
    """
    try:
        response = await daemon_command({"v": 1, "cmd": "list_downloads", "sid": session_id})
        checked_downloads(response.get("result"))
    except asyncio.CancelledError:
        await _discard_session(session_id)
        raise
    except Exception as exc:
        await _discard_session(session_id)
        if is_unknown_command(exc):
            raise _starsearch_without_downloads() from exc
        raise _download_error(
            502,
            "browser_session_create_failed",
            f"StarSearch could not list the new session's downloads: {_safe_daemon_error(exc)}",
            layer="starsearch",
            retryable=True,
        ) from exc


def _validate_context_name(name: str) -> str:
    if not _CONTEXT_NAME.fullmatch(name):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_context_name",
                "message": (
                    "Context names must be 1-64 characters, begin with a lowercase "
                    "letter or digit, and contain only lowercase letters, digits, '.', '_', or '-'"
                ),
                "layer": "huginn",
                "retryable": False,
            },
        )
    return name


def _daemon_context_error(exc: Exception) -> HTTPException:
    message = _safe_daemon_error(exc)
    mappings = (
        ("RecoveryConfirmationRequired", 400, "recovery_confirmation_required", False),
        ("InvalidContextName", 422, "invalid_context_name", False),
        ("ContextNotFound", 404, "context_not_found", False),
        ("ContextAlreadyExists", 409, "context_already_exists", False),
        ("ContextInUse", 409, "context_in_use", True),
        ("ContextQuarantined", 409, "context_quarantined", False),
        ("ContextLimitExceeded", 409, "context_limit_exceeded", True),
        ("ContextConfigMismatch", 409, "context_config_mismatch", False),
        ("ContextCorrupt", 500, "context_corrupt", False),
        ("ContextStoreUnsafe", 503, "context_store_unsafe", False),
        ("ContextStoreIO", 503, "context_store_io", True),
    )
    for category, status, code, retryable in mappings:
        if category in message:
            return HTTPException(
                status_code=status,
                detail={
                    "code": code,
                    "message": message,
                    "layer": "starsearch-context-store",
                    "retryable": retryable,
                },
            )
    return HTTPException(
        status_code=502,
        detail={
            "code": "browser_context_operation_failed",
            "message": message,
            "layer": "starsearch",
            "retryable": True,
        },
    )


def _context_timestamp(value: Any) -> Any:
    return _timestamp(float(value)) if isinstance(value, (int, float)) else value


def _public_context(raw: dict[str, Any]) -> dict[str, Any]:
    required = {
        "name",
        "created_at",
        "last_opened_at",
        "locale",
        "profile_persistent",
        "runtime_restart_survival",
        "scope",
        "active",
        "idle_seconds",
        "retention_expired",
        "prune_eligible",
    }
    if not isinstance(raw, dict) or not required.issubset(raw):
        raise HuginnValueError("context summary is missing required fields")
    if (
        raw["profile_persistent"] is not True
        or raw["runtime_restart_survival"] is not False
        or raw["scope"] != "host"
        or not isinstance(raw["active"], bool)
        or not isinstance(raw["idle_seconds"], int)
        or not isinstance(raw["retention_expired"], bool)
        or not isinstance(raw["prune_eligible"], bool)
    ):
        raise HuginnValueError("context summary has unsupported persistence semantics")
    quarantine = raw.get("quarantine")
    if quarantine is not None:
        if not isinstance(quarantine, dict):
            raise HuginnValueError("context quarantine metadata is invalid")
        quarantine = dict(quarantine)
        if quarantine.get("quarantined_at") is not None:
            quarantine["quarantined_at"] = _context_timestamp(quarantine["quarantined_at"])
    return {
        "context_id": raw["name"],
        "name": raw["name"],
        "created_at": _context_timestamp(raw["created_at"]),
        "last_opened_at": _context_timestamp(raw["last_opened_at"]),
        "locale": raw["locale"],
        "profile_persistent": raw["profile_persistent"],
        "runtime_restart_survival": raw["runtime_restart_survival"],
        "scope": raw["scope"],
        "active": raw["active"],
        "active_session_id": raw.get("active_session_id"),
        "quarantined": bool(raw.get("quarantined", False)),
        "quarantine": quarantine,
        "idle_seconds": raw["idle_seconds"],
        "retention_expires_at": _context_timestamp(raw.get("retention_expires_at")),
        "retention_expired": raw["retention_expired"],
        "prune_eligible": raw["prune_eligible"],
    }


def _public_prune_report(raw: Any, requested_dry_run: bool) -> dict[str, Any]:
    required = {
        "dry_run",
        "total_before",
        "total_after",
        "max_contexts",
        "retention_seconds",
        "candidates",
        "deleted",
        "protected_active",
        "protected_quarantined",
        "remaining_over_limit",
    }
    if not isinstance(raw, dict) or not required.issubset(raw):
        raise HuginnValueError("context prune response is missing required fields")
    if raw["dry_run"] is not requested_dry_run or not isinstance(raw["candidates"], list):
        raise HuginnValueError("context prune response did not honor the requested mode")
    result = dict(raw)
    candidates = []
    for candidate in raw["candidates"]:
        if (
            not isinstance(candidate, dict)
            or not isinstance(candidate.get("name"), str)
            or not isinstance(candidate.get("last_opened_at"), (int, float))
            or not isinstance(candidate.get("reasons"), list)
        ):
            raise HuginnValueError("context prune candidate is invalid")
        candidates.append(
            {
                "name": candidate["name"],
                "last_opened_at": _context_timestamp(candidate["last_opened_at"]),
                "reasons": candidate["reasons"],
            }
        )
    result["candidates"] = candidates
    return {"success": True, **result}


def _public_session_context(raw: Any, requested_name: str) -> dict[str, Any]:
    required = {
        "name",
        "persistent",
        "created",
        "scope",
        "profile_persistent",
        "runtime_restart_survival",
    }
    if not isinstance(raw, dict) or not required.issubset(raw):
        raise HuginnValueError("named session response is missing context fields")
    if (
        raw["name"] != requested_name
        or raw["persistent"] is not True
        or not isinstance(raw["created"], bool)
        or raw["scope"] != "host"
        or raw["profile_persistent"] is not True
        or raw["runtime_restart_survival"] is not False
    ):
        raise HuginnValueError("named session response has unsupported persistence semantics")
    return {
        "context_id": raw["name"],
        "id": raw["name"],
        "persistent": raw["persistent"],
        "created": raw["created"],
        "scope": raw["scope"],
        "profile_persistent": raw["profile_persistent"],
        "runtime_restart_survival": raw["runtime_restart_survival"],
    }


def _reconcile_runtime(metadata: dict[str, Any], daemon: dict[str, Any]) -> str:
    """Update one local handle from the daemon's authoritative runtime id."""
    expected = metadata.get("daemon_instance_id")
    if not expected:
        return metadata.get("status", "active")
    if not daemon.get("reachable"):
        metadata["status"] = "runtime_unreachable"
        metadata["warning"] = str(daemon.get("error") or "StarSearch is unreachable")[:1000]
        return "runtime_unreachable"
    current = daemon.get("instance_id")
    if expected and current and expected != current:
        metadata["status"] = "interrupted"
        metadata["warning"] = (
            "StarSearch restarted; the live browser session no longer exists. "
            "Create a new session; any named context profile remains available."
        )
        return "interrupted"
    if metadata.get("status") == "runtime_unreachable":
        metadata["status"] = "active"
        metadata.pop("warning", None)
    return metadata.get("status", "active")


async def _close_session_under_lock(
    state, session_id: str, metadata: dict[str, Any]
) -> tuple[str, list[str]]:
    """Close at the daemon before forgetting the only local retry handle."""
    try:
        response = await daemon_command({"v": 1, "cmd": "close_session", "sid": session_id})
        warnings = (response.get("result") or {}).get("warnings") or []
        warnings = [str(warning)[:1000] for warning in warnings if warning]
        status = "closed_with_warnings" if warnings else "closed"
    except Exception as exc:
        if not _session_is_gone(exc):
            metadata["status"] = "close_failed"
            metadata["warning"] = _safe_daemon_error(exc)
            raise
        status = "already_closed"
        warnings = []
    if state.browser_sessions.get(session_id) is metadata:
        state.browser_sessions.pop(session_id, None)
    return status, warnings


async def _close_tracked_session(state, session_id: str) -> tuple[str, list[str]]:
    metadata = state.browser_sessions.get(session_id)
    if not metadata:
        return "already_closed", []
    lock = state.browser_session_locks.setdefault(session_id, asyncio.Lock())
    try:
        async with lock:
            metadata = state.browser_sessions.get(session_id)
            if not metadata:
                return "already_closed", []
            return await _close_session_under_lock(state, session_id, metadata)
    finally:
        if session_id not in state.browser_sessions:
            state.browser_session_locks.pop(session_id, None)


async def close_all_browser_sessions(timeout_s: float = 10.0) -> dict[str, int]:
    """Best-effort graceful drain used by Huginn shutdown.

    Named StarSearch contexts keep their Chromium profile after session close, while
    the runtime session id remains intentionally ephemeral.
    """
    state = get_state()
    # All at once, so that a daemon that hangs costs the time of one session.
    ends = await asyncio.gather(
        *(
            asyncio.wait_for(_close_tracked_session(state, session_id), timeout=timeout_s)
            for session_id in list(state.browser_sessions)
        ),
        return_exceptions=True,
    )
    failed = sum(isinstance(end, BaseException) for end in ends)
    return {"closed": len(ends) - failed, "failed": failed}


async def _check_session_runs(state, session_id: str, metadata: dict[str, Any]) -> None:
    """Raise when the session expired or its browser is gone or unreachable. Hold its lock."""
    if metadata["expires_at"] <= time.time():
        try:
            await _close_session_under_lock(state, session_id, metadata)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "session_expiry_cleanup_failed",
                    "message": _safe_daemon_error(exc),
                    "layer": "starsearch",
                    "retryable": True,
                },
            ) from exc
        state.browser_session_locks.pop(session_id, None)
        raise HTTPException(status_code=410, detail={"code": "session_expired"})
    runtime_status = _reconcile_runtime(metadata, await daemon_status())
    if runtime_status == "interrupted":
        raise HTTPException(
            status_code=410,
            detail={
                "code": "browser_session_interrupted",
                "message": metadata["warning"],
                "layer": "starsearch",
                "retryable": False,
            },
        )
    if runtime_status == "runtime_unreachable":
        raise HTTPException(
            status_code=503,
            detail={
                "code": "browser_runtime_unreachable",
                "message": metadata["warning"],
                "layer": "starsearch",
                "retryable": True,
            },
        )


def _touch(metadata: dict[str, Any]) -> None:
    """Mark the session used now, which moves its expiry."""
    now = time.time()
    metadata["last_active_at"] = now
    metadata["expires_at"] = now + metadata["max_idle_s"]
    metadata["status"] = "active"
    metadata.pop("warning", None)


def _command_payload(session_id: str, req: BrowserSessionCommandRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {"v": 1, "cmd": req.command.value, "sid": session_id}
    if req.command == BrowserCommand.NAVIGATE:
        payload.update(url=_require(req.url, "url", req.command), timeout_s=req.timeout_s)
    elif req.command in {BrowserCommand.CLICK, BrowserCommand.HOVER}:
        payload["selector"] = _require(req.selector, "selector", req.command)
        if req.command == BrowserCommand.CLICK:
            payload["human"] = req.human
    elif req.command == BrowserCommand.TYPE:
        payload.update(
            selector=_require(req.selector, "selector", req.command),
            text=_require(req.text, "text", req.command),
            human=req.human,
        )
    elif req.command == BrowserCommand.PRESS:
        payload.update(cmd="press_key", key=_require(req.key, "key", req.command))
        if req.selector is not None:
            payload["selector"] = _require(req.selector, "selector", req.command)
    elif req.command == BrowserCommand.SCROLL:
        payload.update(direction=req.direction, amount=req.amount)
    elif req.command == BrowserCommand.WAIT_FOR:
        payload.update(
            selector=_require(req.selector, "selector", req.command),
            timeout_s=req.timeout_s,
        )
    elif req.command == BrowserCommand.EVALUATE:
        payload["script"] = _require(req.script, "script", req.command)
    elif req.command == BrowserCommand.SET_COOKIES:
        payload["cookies"] = _require(req.cookies, "cookies", req.command)
    elif req.command == BrowserCommand.GET_CONTENT and req.selector is not None:
        if not req.selector.strip():
            # An empty selector used to be skipped as falsy, so the caller
            # silently got the whole page back instead of an error.
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_selector",
                    "message": "get_content selector is empty; omit it to get the whole page",
                    "layer": "huginn",
                    "retryable": False,
                },
            )
        # Only the matching elements' outer HTML, instead of the whole page
        # (which ran to millions of characters on shop pages). Needs a
        # StarSearch daemon that supports it; older daemons answer with the full page.
        payload["selector"] = req.selector
    return payload


def _malformed_content(problem: str) -> HTTPException:
    return HTTPException(
        status_code=502,
        detail={
            "code": "invalid_daemon_response",
            "message": f"StarSearch get_content {problem}",
            "layer": "starsearch",
            "retryable": True,
        },
    )


def _select_content(result: Any, selector: str) -> dict[str, Any]:
    """Narrow a get_content result to *selector* when the daemon didn't.

    Newer StarSearch daemons filter in the page and report ``matches``.
    Older ones ignore the selector and send the whole document, so filter
    that here, so callers get the same shape from either. A reply that fits
    neither shape is a 502: it may hold the whole page, or no page at all.
    """
    if isinstance(result, str):
        result = {"html": result}
    if not isinstance(result, dict) or not isinstance(result.get("html"), str):
        raise _malformed_content("returned no HTML")
    if "matches" in result:
        matches = result["matches"]
        # An element always has HTML, so a count and an empty text disagree.
        if type(matches) is not int or matches < 0 or (matches == 0) != (not result["html"].strip()):
            raise _malformed_content("returned an invalid match count")
        if result.get("selector", selector) != selector:
            raise _malformed_content("answered for another selector")
        if matches == 0 and result.get("text"):
            raise _malformed_content("returned text, and says that nothing matched")
        return result
    if not result["html"].strip():
        raise _malformed_content("returned an empty page, so nothing can be said about the selector")
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(result["html"], "html.parser")
    try:
        elements = soup.select(selector)
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_selector",
                "message": "The CSS selector is not valid",
                "layer": "huginn",
                "retryable": False,
            },
        ) from exc
    narrowed = dict(result)
    narrowed["html"] = "\n".join(str(element) for element in elements)
    narrowed["text"] = "\n".join(element.get_text(" ", strip=True) for element in elements)
    narrowed["matches"] = len(elements)
    narrowed["selector"] = selector
    narrowed["filtered_by"] = "huginn"
    return narrowed


def create_browser_sessions_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter(prefix="/v1/browser", tags=["Browser Sessions"])

    @router.post("/sessions", response_model=BrowserSessionResponse)
    async def create_session(
        req: BrowserSessionCreateRequest,
        auth=Depends(verify_api_key),
        authorization: str | None = Header(None),
    ):
        del auth
        if req.allow_downloads:
            _require_download_auth(config)
        if not req.context_id and "context_mode" in req.model_fields_set:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "context_id_required",
                    "message": "context_mode requires context_id",
                    "layer": "huginn",
                    "retryable": False,
                },
            )
        if req.context_id:
            _require_context_auth(config)
            _validate_context_name(req.context_id)
            if req.proxy:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "context_proxy_override_not_allowed",
                        "message": (
                            "Named contexts use the server proxy provider; per-request raw proxy "
                            "credentials are not accepted"
                        ),
                        "layer": "huginn-egress",
                        "retryable": False,
                    },
                )
        if req.allow_internal_network and not config.browser.allow_private_network:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "internal_network_not_enabled",
                    "message": "Server policy does not allow internal-network browser sessions",
                },
            )
        proxy_lease = None
        expected_upstream_identity = None
        try:
            if req.proxy:
                proxy_endpoint = ProxyEndpoint.parse(req.proxy)
                proxy_payload = proxy_endpoint.as_browser_proxy()
                expected_upstream_identity = proxy_endpoint.starsearch_identity
            else:
                lease_key = (
                    f"browser-context:{req.context_id}"
                    if req.context_id
                    else f"browser:{uuid.uuid4()}"
                )
                proxy_lease = get_proxy_provider(config).acquire(
                    session_key=lease_key,
                    strict_sticky=bool(req.context_id),
                )
                proxy_payload = proxy_lease.as_browser_proxy()
                if proxy_lease.endpoint:
                    expected_upstream_identity = proxy_lease.endpoint.starsearch_identity
            opts: dict[str, Any] = {
                "proxy": proxy_payload,
                "locale": req.locale,
                "human_level": req.human_level,
                "injection_mode": "flag",
                "capabilities": {
                    "navigate": True,
                    "download": req.allow_downloads,
                    "form_submit": True,
                    "allowed_domains": req.allowed_domains,
                    "block_internal_network": not req.allow_internal_network,
                    "allow_internal_network": req.allow_internal_network,
                    "allow_evaluate": req.allow_evaluate,
                    "allow_cookie_access": req.allow_cookie_access,
                    "max_idle_s": req.max_idle_s,
                },
            }
            if req.context_id:
                opts["context"] = {
                    "name": req.context_id,
                    "mode": req.context_mode.value,
                }
            response = await daemon_command(
                {"v": 1, "cmd": "new_session", "sid": None, "opts": opts}
            )
        except (ProxyConfigurationError, ProxyUnavailable) as exc:
            raise HTTPException(
                status_code=422 if isinstance(exc, ProxyConfigurationError) else 503,
                detail={
                    "code": "invalid_proxy"
                    if isinstance(exc, ProxyConfigurationError)
                    else "proxy_unavailable",
                    "message": _safe_daemon_error(exc, req.proxy),
                    "layer": "huginn-egress",
                    "retryable": isinstance(exc, ProxyUnavailable),
                },
            ) from exc
        except Exception as exc:
            if proxy_lease and proxy_failure_likely(message=text_of(exc)):
                proxy_lease.report_failure(own_words(exc))
            if req.context_id and "Context" in (daemon_category(exc) or ""):
                raise _daemon_context_error(exc) from exc
            message = _safe_daemon_error(exc, req.proxy)
            status = 503 if "not configured" in text_of(exc).lower() else 502
            raise HTTPException(
                status_code=status,
                detail={
                    "code": "browser_session_create_failed",
                    "message": message,
                    "layer": "starsearch",
                    "retryable": True,
                },
            ) from exc
        daemon_result = response.get("result") or {}
        session_id = response.get("sid") or daemon_result.get("sid")
        daemon_instance_id = daemon_result.get("daemon_instance_id")
        if not session_id:
            raise HTTPException(
                status_code=502,
                detail={"code": "invalid_daemon_response", "message": "No session id returned"},
            )
        if not isinstance(daemon_instance_id, str) or len(daemon_instance_id) != 32:
            await _discard_session(session_id)
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": "No valid daemon runtime identity returned",
                    "layer": "starsearch",
                },
            )
        context = daemon_result.get("context")
        public_context = None
        try:
            egress = validate_egress_descriptor(
                daemon_result.get("egress"),
                proxy_configured=bool(proxy_payload),
                expected_upstream_identity=expected_upstream_identity,
            )
            if req.context_id:
                public_context = _public_session_context(context, req.context_id)
            elif context is not None:
                raise HuginnValueError("ephemeral session unexpectedly returned context metadata")
        except ValueError as exc:
            await _discard_session(session_id)
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": own_words(exc),
                    "layer": "starsearch",
                },
            ) from exc
        if req.allow_downloads:
            await _confirm_downloads(session_id)
        now = time.time()
        metadata = {
            "created_at": now,
            "last_active_at": now,
            "expires_at": now + req.max_idle_s,
            "max_idle_s": req.max_idle_s,
            "locale": req.locale,
            "human_level": req.human_level,
            "allowed_domains": list(req.allowed_domains),
            "allow_internal_network": req.allow_internal_network,
            "allow_evaluate": req.allow_evaluate,
            "allow_cookie_access": req.allow_cookie_access,
            "allow_downloads": req.allow_downloads,
            "owner": _caller_key(authorization),
            "proxy_configured": bool(proxy_payload),
            "egress": egress,
            "proxy_lease": proxy_lease,
            "context": public_context,
            "status": "active",
            "daemon_instance_id": daemon_instance_id,
        }
        state = get_state()
        state.browser_sessions[session_id] = metadata
        state.browser_session_locks[session_id] = asyncio.Lock()
        return {"success": True, **_public_session(session_id, metadata)}

    @router.get("/sessions", response_model=BrowserSessionListResponse)
    async def list_sessions(auth=Depends(verify_api_key)):
        del auth
        state = get_state()
        daemon = await daemon_status()
        for metadata in state.browser_sessions.values():
            _reconcile_runtime(metadata, daemon)
        now = time.time()
        expired = [
            sid
            for sid, metadata in list(state.browser_sessions.items())
            if metadata["expires_at"] <= now
        ]
        for sid in expired:
            try:
                await _close_tracked_session(state, sid)
            except Exception:
                # Keep failed closes visible and retryable instead of dropping the lease handle.
                pass
        return {
            "success": True,
            "sessions": [
                _public_session(sid, metadata) for sid, metadata in state.browser_sessions.items()
            ],
            "daemon": daemon,
        }

    @router.get("/sessions/{session_id}", response_model=BrowserSessionResponse)
    async def get_session(session_id: str, auth=Depends(verify_api_key)):
        del auth
        state = get_state()
        metadata = state.browser_sessions.get(session_id)
        if not metadata:
            raise HTTPException(status_code=404, detail={"code": "session_not_found"})
        _reconcile_runtime(metadata, await daemon_status())
        if metadata["expires_at"] <= time.time():
            try:
                await _close_tracked_session(state, session_id)
            except Exception as exc:
                raise HTTPException(
                    status_code=502,
                    detail={
                        "code": "session_expiry_cleanup_failed",
                        "message": _safe_daemon_error(exc),
                        "layer": "starsearch",
                        "retryable": True,
                    },
                ) from exc
            raise HTTPException(status_code=410, detail={"code": "session_expired"})
        return {"success": True, **_public_session(session_id, metadata)}

    @router.post(
        "/sessions/{session_id}/commands",
        response_model=BrowserSessionCommandResponse,
    )
    async def run_command(
        session_id: str,
        req: BrowserSessionCommandRequest,
        auth=Depends(verify_api_key),
    ):
        del auth
        state = get_state()
        metadata = state.browser_sessions.get(session_id)
        if not metadata:
            raise HTTPException(status_code=404, detail={"code": "session_not_found"})
        lock = state.browser_session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            metadata = state.browser_sessions.get(session_id)
            if not metadata:
                raise HTTPException(status_code=404, detail={"code": "session_not_found"})
            await _check_session_runs(state, session_id, metadata)
            payload = _command_payload(session_id, req)
            try:
                response = await daemon_command(
                    payload,
                    timeout=float(req.timeout_s + 15),
                )
            except Exception as exc:
                lease = metadata.get("proxy_lease")
                if lease and proxy_failure_likely(message=text_of(exc)):
                    lease.report_failure(own_words(exc))
                # The category, never the whole message: the detail holds the URL.
                category = daemon_category(exc)
                gone = category in _SESSION_GONE
                if gone:
                    state.browser_sessions.pop(session_id, None)
                    state.browser_session_locks.pop(session_id, None)
                if category == "DownloadRefused":
                    raise _download_error(
                        403,
                        "downloads_disabled",
                        f"{shown(req.url)} is a file download, and this session has downloads off. "
                        "Open a new session with allow_downloads=true to keep the file.",
                    ) from exc
                if category == "AmbiguousDownload":
                    raise _download_error(
                        409,
                        "ambiguous_download",
                        f"{shown(req.url)} is a file download, but StarSearch could not read "
                        "which downloads began in the tab. List the session's downloads to see "
                        "what it holds.",
                        layer="starsearch",
                    ) from exc
                if category == "CertificateInvalid":
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "code": ErrorCode.SSL_ERROR.value,
                            "message": own_words(exc, req.url),
                            "layer": "starsearch",
                            "retryable": False,
                        },
                    ) from exc
                raise _command_error(req.command, exc, not_done=await _typed_nothing(exc)) from exc
            _touch(metadata)
            lease = metadata.get("proxy_lease")
            if lease and _proves_proxy_egress(req):
                lease.report_success()
            result = response.get("result")
            if req.command == BrowserCommand.NAVIGATE:
                # A visit that became a download lists what began. It is passed
                # on as it came, once it is the shape StarSearch gives.
                try:
                    checked_began(result)
                except ValueError as exc:
                    # The visit went through, so a second one could begin the download twice.
                    raise _download_error(
                        502,
                        "invalid_daemon_response",
                        f"{exc}. The visit went through: do not repeat it. "
                        "List the session's downloads to see what began.",
                        layer="starsearch",
                        retryable=False,
                    ) from exc
            if req.command == BrowserCommand.GET_CONTENT and req.selector is not None:
                # An older daemon sends the whole page, and parsing that can take seconds.
                result = await asyncio.to_thread(_select_content, result, req.selector)
            return {
                "success": True,
                "id": session_id,
                "command": req.command.value,
                "result": result,
                "security": response.get("security") or {},
            }

    @contextlib.asynccontextmanager
    async def owned_download_session(
        session_id: str, authorization: str | None, first: dict[str, Any] | None = None
    ):
        """Hold the session's lock while the caller reads its downloads.

        Yields the tracked session whose files this caller may read, after the
        expiry and runtime checks. A session another key opened, or one Huginn
        did not open, is reported as not found, so a caller cannot learn that
        it exists. With `first`, it must still be the session that sent the
        first piece: one closed and opened again under the same id is another.
        """
        state = get_state()
        metadata = state.browser_sessions.get(session_id)
        if first is not None and metadata is not first:
            raise HTTPException(status_code=404, detail={"code": "session_not_found"})
        if not metadata or not hmac.compare_digest(
            metadata.get("owner", ""), _caller_key(authorization)
        ):
            raise HTTPException(status_code=404, detail={"code": "session_not_found"})
        if not metadata.get("allow_downloads"):
            raise _downloads_off()
        lock = state.browser_session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            if state.browser_sessions.get(session_id) is not metadata:
                # Closed while this request waited.
                raise HTTPException(status_code=404, detail={"code": "session_not_found"})
            await _check_session_runs(state, session_id, metadata)
            yield metadata

    async def download_command(session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Send one download command. Call it holding the session's lock."""
        try:
            return await daemon_command(payload, timeout=60.0)
        except Exception as exc:
            if not _session_is_gone(exc):
                raise _daemon_download_error(exc) from exc
            state = get_state()
            state.browser_sessions.pop(session_id, None)
            state.browser_session_locks.pop(session_id, None)
            raise _download_error(
                404,
                "session_not_found",
                "StarSearch no longer has this session. Open a new one.",
                layer="starsearch",
            ) from exc

    async def read_piece(
        session_id: str, download_id: str, offset: int, size: int | None
    ) -> tuple[bytes, int, bool]:
        """One checked piece of a download. Call it holding the session's lock."""
        response = await download_command(
            session_id,
            {"v": 1, "cmd": "get_download", "sid": session_id, "id": download_id, "offset": offset},
        )
        try:
            return checked_piece(
                response.get("result"), download_id=download_id, offset=offset, size=size
            )
        except PieceError as exc:
            raise _download_error(
                502, "invalid_daemon_response", f"StarSearch get_download: {exc}",
                layer="starsearch", retryable=True,
            ) from exc

    @router.get(
        "/sessions/{session_id}/downloads",
        response_model=BrowserDownloadListResponse,
    )
    async def list_downloads(
        session_id: str,
        auth=Depends(verify_api_key),
        authorization: str | None = Header(None),
    ):
        """The downloads in the session's folder, each by the id Chromium gave it.

        It has no file names. The name a page suggested for a download comes
        with the answer to the visit that began it, in `download.began`.
        """
        del auth
        async with owned_download_session(session_id, authorization) as metadata:
            response = await download_command(
                session_id, {"v": 1, "cmd": "list_downloads", "sid": session_id}
            )
            try:
                downloads = checked_downloads(response.get("result"))
            except ValueError as exc:
                raise _download_error(
                    502, "invalid_daemon_response", str(exc), layer="starsearch", retryable=True
                ) from exc
            _touch(metadata)
        return {"success": True, "id": session_id, "downloads": downloads}

    @router.get(
        "/sessions/{session_id}/downloads/file",
        response_class=StreamingResponse,
        responses={
            200: {
                "description": "The file's bytes",
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                },
            }
        },
    )
    async def get_download(
        session_id: str,
        download_id: str = Query(...),
        auth=Depends(verify_api_key),
        authorization: str | None = Header(None),
    ):
        """Stream one complete download, read from StarSearch one checked piece at a time.

        `download_id` is an id from the session's download list, or from
        `download.began` of the visit that began it. The file is named by
        that id in the answer's header, never by a name from a page.

        Errors found before the first byte are JSON errors. A piece that fails
        later ends the connection early, so the body is shorter than its
        Content-Length and the caller can tell.
        """
        del auth
        try:
            checked_id(download_id)
        except ValueError as exc:
            raise _download_error(422, "invalid_download_id", str(exc)) from exc
        async with owned_download_session(session_id, authorization) as metadata:
            first, size, is_last = await read_piece(session_id, download_id, 0, None)
            _touch(metadata)

        async def body():
            # The lock is taken again for each piece and let go before the
            # piece is sent, so a slow reader never holds the session, and a
            # session that expired or closed meanwhile ends the body.
            nonlocal first
            offset, done = len(first), is_last
            yield first
            first = b""  # Up to 8 MiB, not needed while the rest is sent.
            while not done:
                async with owned_download_session(session_id, authorization, metadata):
                    chunk, _, done = await read_piece(session_id, download_id, offset, size)
                    _touch(metadata)
                offset += len(chunk)
                yield chunk

        return StreamingResponse(
            body(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(size),
                "Content-Disposition": content_disposition(download_id),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @router.delete("/sessions/{session_id}", response_model=BrowserSessionCloseResponse)
    async def close_session(session_id: str, auth=Depends(verify_api_key)):
        del auth
        state = get_state()
        if session_id not in state.browser_sessions:
            response: dict[str, Any] = {}
            gone = False
            try:
                response = await daemon_command({"v": 1, "cmd": "close_session", "sid": session_id})
            except Exception as exc:
                if not _session_is_gone(exc):
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "code": "browser_session_close_failed",
                            "message": _safe_daemon_error(exc),
                            "layer": "starsearch",
                            "retryable": True,
                        },
                    ) from exc
                gone = True
            daemon_result = response.get("result") or {}
            warnings = daemon_result.get("warnings") or []
            if gone or daemon_result.get("already_closed") is True:
                status = "already_closed"
            elif warnings:
                status = "closed_with_warnings"
            else:
                status = "closed"
            return {
                "success": True,
                "id": session_id,
                "status": status,
                "warnings": warnings,
            }
        try:
            status, warnings = await _close_tracked_session(state, session_id)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "browser_session_close_failed",
                    "message": _safe_daemon_error(exc),
                    "layer": "starsearch",
                    "retryable": True,
                },
            ) from exc
        return {
            "success": True,
            "id": session_id,
            "status": status,
            "warnings": warnings,
        }

    @router.get("/contexts", response_model=BrowserContextListResponse)
    async def list_contexts(auth=Depends(verify_api_key)):
        del auth
        _require_context_auth(config)
        try:
            response = await daemon_command({"v": 1, "cmd": "list_contexts"})
        except Exception as exc:
            raise _daemon_context_error(exc) from exc
        contexts = (response.get("result") or {}).get("contexts")
        if not isinstance(contexts, list):
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": "Context list response did not include contexts",
                    "layer": "starsearch",
                },
            )
        try:
            public_contexts = [_public_context(item) for item in contexts]
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": own_words(exc),
                    "layer": "starsearch",
                },
            ) from exc
        return {"success": True, "contexts": public_contexts}

    @router.post("/contexts/prune", response_model=BrowserContextPruneResponse)
    async def prune_contexts(
        req: BrowserContextPruneRequest,
        auth=Depends(verify_api_key),
    ):
        del auth
        _require_context_auth(config)
        try:
            response = await daemon_command(
                {"v": 1, "cmd": "prune_contexts", "dry_run": req.dry_run}
            )
            return _public_prune_report(response.get("result"), req.dry_run)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": own_words(exc),
                    "layer": "starsearch",
                },
            ) from exc
        except Exception as exc:
            raise _daemon_context_error(exc) from exc

    @router.post(
        "/contexts/{context_id}/recover",
        response_model=BrowserContextRecoverResponse,
    )
    async def recover_context(
        context_id: str,
        req: BrowserContextRecoverRequest,
        auth=Depends(verify_api_key),
    ):
        del auth
        _require_context_auth(config)
        _validate_context_name(context_id)
        if not req.confirm:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "recovery_confirmation_required",
                    "message": "Set confirm=true to request fail-closed quarantine recovery",
                    "layer": "huginn",
                    "retryable": False,
                },
            )
        try:
            response = await daemon_command(
                {
                    "v": 1,
                    "cmd": "recover_context",
                    "name": context_id,
                    "confirm": True,
                }
            )
        except Exception as exc:
            raise _daemon_context_error(exc) from exc
        result = response.get("result") or {}
        if (
            result.get("name") != context_id
            or result.get("recovered") is not True
            or not isinstance(result.get("stale_profile_locks_removed"), list)
        ):
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": "Context recovery response did not confirm safe recovery",
                    "layer": "starsearch",
                },
            )
        return {
            "success": True,
            "context_id": context_id,
            "name": context_id,
            "recovered": True,
            "stale_profile_locks_removed": result["stale_profile_locks_removed"],
        }

    @router.delete("/contexts/{context_id}", response_model=BrowserContextDeleteResponse)
    async def delete_context(context_id: str, auth=Depends(verify_api_key)):
        del auth
        _require_context_auth(config)
        _validate_context_name(context_id)
        try:
            response = await daemon_command(
                {"v": 1, "cmd": "delete_context", "name": context_id}
            )
        except Exception as exc:
            raise _daemon_context_error(exc) from exc
        result = response.get("result") or {}
        if result.get("name") != context_id or result.get("deleted") is not True:
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "invalid_daemon_response",
                    "message": "Context delete response did not confirm deletion",
                    "layer": "starsearch",
                },
            )
        return {
            "success": True,
            "context_id": context_id,
            "name": context_id,
            "status": "deleted",
        }

    return router
