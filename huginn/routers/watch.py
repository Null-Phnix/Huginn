"""Page watch / change detection endpoints."""

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..circuit_breaker import extract_domain
from ..config import HuginnConfig
from ..masking import without_path, without_values
from ..models import (
    UnwatchResponse,
    WatchListResponse,
    WatchRequest,
    WatchResponse,
    WatchSnapshot,
    WatchStatusResponse,
)
from ..state import get_state
from ..utils import _map_exception_to_error_code
from ..watcher import WatchEntry, get_watch_store, given_for
from ..web_address import own_words

Exact = Annotated[bool, Query(description="Take the address only as the whole one, and not as an answer shows it")]


async def _watched(url: str, exact: bool) -> WatchEntry:
    """The watch of an address, or of the address as an answer shows it."""
    found = await get_watch_store().find(url, exact)
    if not found:
        raise HTTPException(status_code=404, detail="URL is not being watched")
    if len(found) > 1:
        raise HTTPException(status_code=409, detail=f"{len(found)} watched pages are shown by this address. Give the whole address of one, with ?exact=true")
    return found[0]


def _unreadable(url: str, error: Exception, entry: Optional[WatchEntry] = None, webhook_url: Optional[str] = None) -> WatchResponse:
    """The page could not be read. With an *entry* its last good version is named too."""
    latest = entry.latest_snapshot() if entry else None
    given = given_for(url, entry, webhook_url)
    return WatchResponse(
        success=False,
        url=given.hide(url),
        domain=extract_domain(url),
        content_hash=latest.content_hash if latest else "",
        change_count=entry.change_count if entry else 0,
        last_check=entry.last_check if entry else None,
        last_change=entry.last_change if entry else None,
        error=given.hide_in_log(own_words(error, url)),
        error_code=_map_exception_to_error_code(error),
    )


def create_watch_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/watch", response_model=WatchResponse, tags=["Watch"])
    async def watch_page(req: WatchRequest, auth=Depends(verify_api_key)):
        """
        Start watching a page for content changes.

        Reads the page once and returns the content hash. A page that cannot be
        read is not watched. `selectors` limits the watch to the parts they match.
        For a page that is watched already, the new version is compared with the
        last one, unless the selectors are new.
        Use GET /v1/watch/{url} to check status,
        and DELETE /v1/watch/{url} to stop watching.
        """
        state = get_state()
        if not state.browser:
            raise HTTPException(status_code=503, detail="Browser not initialized")

        domain = extract_domain(req.url)
        store = get_watch_store()
        known = await store.get(req.url)
        selectors = req.selectors if req.selectors is not None or known is None else known.selectors
        try:
            snapshot = await state.watcher.check(req.url, selectors)
        except Exception as e:
            await store.note_unreadable(req.url, own_words(e, req.url), req.webhook_url)
            return _unreadable(req.url, e, known, req.webhook_url)

        same_parts = known is not None and known.selectors == (selectors or [])
        entry = await store.watch(url=req.url, selectors=selectors, webhook_url=req.webhook_url)
        if same_parts:
            snapshot = await state.watcher.compare(entry, snapshot)
        else:
            await store.add_snapshot(req.url, snapshot)
        await state.watcher.start_monitoring(req.url, req.check_interval_seconds)

        return WatchResponse(
            success=True,
            url=entry.shown_url,
            domain=domain,
            content_hash=snapshot.content_hash,
            change_count=entry.change_count,
            last_check=snapshot.created_at,
            last_change=entry.last_change,
            changes=snapshot.detected_changes,
            message="Now watching for changes. Webhook will fire on content changes.",
        )

    @router.get("/v1/watch/{url:path}", response_model=WatchStatusResponse, tags=["Watch"])
    async def get_watch_status(url: str, exact: Exact = False, auth=Depends(verify_api_key)):
        """Get the current status and history of a watched page."""
        entry = await _watched(url, exact)
        return WatchStatusResponse(
            success=True,
            url=entry.shown_url,
            domain=entry.domain,
            enabled=entry.enabled,
            webhook_url=entry.webhook_url and without_path(entry.webhook_url),
            selectors=entry.shown_selectors,
            snapshot_count=len(entry.snapshots),
            change_count=entry.change_count,
            last_check=entry.last_check,
            last_change=entry.last_change,
            last_error=entry.last_error,
            last_error_at=entry.last_error_at,
            latest_hash=entry.latest_snapshot().content_hash if entry.latest_snapshot() else None,
            history=[
                WatchSnapshot(
                    content_hash=s.content_hash,
                    detected_changes=entry.given.hide(s.detected_changes),  # The webhook can be a newer one.
                    created_at=s.created_at,
                )
                for s in entry.snapshots
            ],
        )

    @router.post("/v1/watch/{url:path}/check", response_model=WatchResponse, tags=["Watch"])
    async def check_watch(url: str, exact: Exact = False, auth=Depends(verify_api_key)):
        """
        Manually trigger a check for a watched URL.
        Returns the new content hash and the detected changes. When the page
        cannot be read, `success` is false and the last good version stays.
        """
        entry = await _watched(url, exact)
        try:
            snapshot = await get_state().watcher.check_and_notify(entry.url)
        except Exception as e:
            return _unreadable(entry.url, e, entry)

        return WatchResponse(
            success=True,
            url=entry.shown_url,
            domain=entry.domain,
            content_hash=snapshot.content_hash,
            change_count=entry.change_count,
            last_check=snapshot.created_at,
            last_change=entry.last_change,
            changes=snapshot.detected_changes,
            message="No changes detected" if not snapshot.detected_changes else f"Detected {len(snapshot.detected_changes)} change(s)",
        )

    @router.delete("/v1/watch/{url:path}", response_model=UnwatchResponse, tags=["Watch"])
    async def unwatch_page(url: str, exact: Exact = False, auth=Depends(verify_api_key)):
        """Stop watching a page."""
        store = get_watch_store()
        if not await store.find(url, exact):
            return {"success": False, "url": without_values(url)}
        entry = await _watched(url, exact)
        await get_state().watcher.stop_monitoring(entry.url)
        return {"success": await store.unwatch(entry.url), "url": entry.shown_url}

    @router.get("/v1/watches", response_model=WatchListResponse, tags=["Watch"])
    async def list_watches(auth=Depends(verify_api_key)):
        """List all watched URLs."""
        store = get_watch_store()
        entries = await store.list_watched()
        return {
            "success": True,
            "count": len(entries),
            "watches": [e.to_dict() for e in entries],
        }

    return router
