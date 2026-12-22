"""
Huginn Page Watch / Change Detection

Reads a page again and again and says when its text changed.

1. POST /v1/watch reads the page once and keeps that version
2. Each later check compares the page with the last version that could be read
3. A change is recorded with what was added and removed, and sent to the webhook
4. A bot check, an error page or an empty page is no change. The last good
   version stays, and the watch says why the page could not be read

Watches live in memory. They end when the server stops.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .browser import BrowserManager
from .circuit_breaker import extract_domain
from .errors import HuginnValueError
from .masking import GivenAddresses, without_path
from .models import ErrorCode, OutputFormat
from .scraper import Scraper
from .state import get_state
from .utils import UnreadablePageError, require_page
from .web_address import own_words, shown
from .webhook import send_webhook_with_retry

logger = logging.getLogger(__name__)

# ─── Data Models ───────────────────────────────────────────────────────────────


@dataclass
class PageSnapshot:
    """What a page said at one time."""
    url: str
    content_hash: str  # SHA256 of normalized text
    text_content: str
    metadata: Optional[Dict[str, Any]] = None
    detected_changes: Optional[List[str]] = None  # None when nothing changed
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class WatchEntry:
    """A watched URL with the versions that could be read."""
    url: str
    domain: str
    snapshots: List[PageSnapshot] = field(default_factory=list)
    webhook_url: Optional[str] = None
    selectors: List[str] = field(default_factory=list)
    last_check: Optional[datetime] = None  # The last one that could read the page.
    last_change: Optional[datetime] = None
    # Why the newest check could not read the page. None when it could.
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None
    change_count: int = 0
    enabled: bool = True
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def latest_snapshot(self) -> Optional[PageSnapshot]:
        return self.snapshots[-1] if self.snapshots else None

    @property
    def given(self) -> GivenAddresses:
        """Takes the secrets of the page's address and of the webhook out of an answer."""
        return given_for(self.url, self)

    @property
    def shown_url(self) -> str:
        """The address as an answer gives it. The routes take it too, in place of the whole one."""
        return self.given.hide(self.url)

    @property
    def shown_selectors(self) -> List[str]:
        return self.given.hide(self.selectors)

    def to_dict(self) -> dict:
        return {
            "url": self.shown_url,
            "domain": self.domain,
            "snapshot_count": len(self.snapshots),
            "webhook_url": self.webhook_url and without_path(self.webhook_url),
            "selectors": self.shown_selectors,
            "last_check": self.last_check.isoformat() if self.last_check else None,
            "last_change": self.last_change.isoformat() if self.last_change else None,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
            "change_count": self.change_count,
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat(),
            "latest_hash": self.latest_snapshot().content_hash if self.latest_snapshot() else None,
        }


def given_for(url: str, entry: Optional[WatchEntry], webhook_url: Optional[str] = None) -> GivenAddresses:
    """What is known of a page: its address, the webhook of its watch, and the one that came with a request."""
    return GivenAddresses.of_request({"url": url, "webhook_url": webhook_url}, webhook=entry.webhook_url if entry else None)


# ─── Content Hashing ───────────────────────────────────────────────────────────


def compute_content_hash(text: str) -> str:
    """Compute SHA256 hash of normalized text content."""
    normalized = normalize_for_diff(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def normalize_for_diff(text: str) -> str:
    """The text without what changes and means nothing: case, spacing, addresses, dates and times."""
    if not text:
        return ""

    text = text.lower()
    text = re.sub(r'https?://\S+', '[URL]', text)
    text = re.sub(r'\d{1,2}[/:]\d{2}[/:]\d{2,4}', '[DATE]', text)
    text = re.sub(r'\d{1,2}:\d{2}(?::\d{2})?(?:am|pm)?', '[TIME]', text)
    text = re.sub(r'\s+', ' ', text)
    text = re.sub(r'[\u200b\u200c\u200d]', '', text)  # Zero-width chars
    return text.strip()


_MAX_CHANGES = 50
_MAX_CHANGE_CHARS = 200


def _pieces(text: str) -> Dict[str, str]:
    """The lines and sentences of a text as they are written, by their normalized form."""
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return {key: part.strip() for part in parts if (key := normalize_for_diff(part))}


def compute_diff(old_text: str, new_text: str) -> List[str]:
    """The lines and sentences that were added and removed, in the order of the page.

    Never empty when the two texts have another content hash.
    """
    old, new = _pieces(old_text), _pieces(new_text)
    changes = [f"+ Added: {part[:_MAX_CHANGE_CHARS]}" for key, part in new.items() if key not in old]
    changes += [f"- Removed: {part[:_MAX_CHANGE_CHARS]}" for key, part in old.items() if key not in new]
    if not changes and compute_content_hash(old_text) != compute_content_hash(new_text):
        return ["The same lines are there, in another order or another number of times"]
    return changes[:_MAX_CHANGES]


# ─── Watch Store ───────────────────────────────────────────────────────────────


class WatchStore:
    """
    In-memory store of watched pages and their snapshots.
    Production deployment would use Redis or the job store DB.
    """

    def __init__(self, max_snapshots_per_url: int = 10):
        self._watched: Dict[str, WatchEntry] = {}
        self._lock = asyncio.Lock()
        self._max_snapshots = max_snapshots_per_url

    async def watch(
        self,
        url: str,
        selectors: Optional[List[str]] = None,
        webhook_url: Optional[str] = None,
    ) -> WatchEntry:
        """Register a URL for watching."""
        async with self._lock:
            domain = extract_domain(url)
            if url in self._watched:
                entry = self._watched[url]
                entry.webhook_url = webhook_url or entry.webhook_url
                if selectors is not None:
                    entry.selectors = selectors
                entry.enabled = True
                return entry

            entry = WatchEntry(
                url=url,
                domain=domain,
                selectors=selectors or [],
                webhook_url=webhook_url,
            )
            self._watched[url] = entry
            return entry

    async def get(self, url: str) -> Optional[WatchEntry]:
        """Get a watched entry."""
        async with self._lock:
            return self._watched.get(url)

    async def find(self, url: str, exact: bool = False) -> List[WatchEntry]:
        """The entry of an address, or all that an answer shows by it. With *exact* only the first."""
        async with self._lock:
            entry = self._watched.get(url)
            if exact:
                return [entry] if entry else []
            if entry and entry.shown_url != url:
                return [entry]
            return [entry for entry in self._watched.values() if entry.shown_url == url]

    def _note_read(self, entry: WatchEntry, snapshot: PageSnapshot) -> None:
        entry.snapshots = [*entry.snapshots, snapshot][-self._max_snapshots:]
        entry.last_check = snapshot.created_at
        entry.last_error = entry.last_error_at = None

    async def note_unreadable(self, url: str, reason: str, webhook_url: Optional[str] = None) -> None:
        """Say why the page could not be read. The versions stay as they are. *webhook_url* came with the request."""
        async with self._lock:
            if entry := self._watched.get(url):
                entry.last_error = given_for(url, entry, webhook_url).hide_in_log(reason)
                entry.last_error_at = datetime.now(timezone.utc)

    async def add_snapshot(self, url: str, snapshot: PageSnapshot) -> Optional[WatchEntry]:
        """Add a snapshot to a watched URL."""
        async with self._lock:
            entry = self._watched.get(url)
            if not entry:
                return None

            self._note_read(entry, snapshot)
            return entry

    async def update_change(self, url: str, snapshot: PageSnapshot, changes: List[str]) -> Optional[WatchEntry]:
        """Record that a change was detected for a watched URL."""
        async with self._lock:
            entry = self._watched.get(url)
            if not entry:
                return None

            snapshot.detected_changes = changes
            self._note_read(entry, snapshot)
            entry.last_change = snapshot.created_at
            entry.change_count += 1
            return entry

    async def unwatch(self, url: str) -> bool:
        """Stop watching a URL."""
        async with self._lock:
            if url in self._watched:
                del self._watched[url]
                return True
            return False

    async def list_watched(self) -> List[WatchEntry]:
        """List all watched URLs."""
        async with self._lock:
            return list(self._watched.values())


# ─── Global singleton ─────────────────────────────────────────────────────────

_watch_store: Optional[WatchStore] = None


def get_watch_store() -> WatchStore:
    global _watch_store
    if _watch_store is None:
        _watch_store = WatchStore()
    return _watch_store


# ─── Watch Checker ─────────────────────────────────────────────────────────────


class PageWatcher:
    """
    Checks pages for changes and fires webhooks.
    Use check_and_notify() for one-off checks,
    or start_monitoring() for continuous watching.
    """

    def __init__(self, browser: BrowserManager, watch_store: Optional[WatchStore] = None):
        self.browser = browser
        self.scraper = Scraper(browser)
        self.store = watch_store or get_watch_store()
        self._monitor_tasks: Dict[str, asyncio.Task] = {}

    async def check(self, url: str, selectors: Optional[List[str]] = None) -> PageSnapshot:
        """Read the page, or only the parts that *selectors* name.

        Raises UnreadablePageError when there is no text to compare: a bot check,
        an error page, an empty page, or selectors that match nothing.
        """
        scraped = await self.scraper.scrape(
            url=url,
            # Without the source, a page where the selectors match nothing looks
            # like a page that did not load, and counts against its site.
            formats=[OutputFormat.MARKDOWN, OutputFormat.RAW_HTML] if selectors else [OutputFormat.MARKDOWN],
            include_tags=selectors or None,
            # A selector may name a part outside the main content, and the light
            # reader does not know selectors.
            only_main_content=not selectors,
            render_mode="full" if selectors else "auto",
            timeout=20000,
        )
        require_page(scraped)
        if (scraped.metadata or {}).get("official_source"):
            # The site's own API words the same page in another way.
            raise UnreadablePageError("The site answered the browser with a bot check", ErrorCode.CAPTCHA_DETECTED)
        text = scraped.markdown or ""
        if not text.strip():
            message = "None of the selectors match any text on the page" if selectors else "The page has no text"
            raise UnreadablePageError(message, ErrorCode.EMPTY_CONTENT)
        return PageSnapshot(
            url=url,
            content_hash=compute_content_hash(text),
            text_content=text,
            metadata=scraped.metadata,
        )

    async def check_and_notify(self, url: str) -> PageSnapshot:
        """Check a watched page, and send the webhook when its text changed.

        Returns the new version, with detected_changes when it changed. When the
        page cannot be read the watch keeps its last version and the reason, no
        webhook is sent, and the error is raised.
        """
        entry = await self.store.get(url)
        if not entry:
            raise HuginnValueError(f"{shown(url)} is not being watched. POST /v1/watch first.")

        try:
            snapshot = await self.check(url, entry.selectors)
        except Exception as e:
            await self.store.note_unreadable(url, own_words(e, url))
            raise

        return await self.compare(entry, snapshot)

    async def compare(self, entry: WatchEntry, snapshot: PageSnapshot) -> PageSnapshot:
        """Keep a new version, and start the webhook when its text is another than the last one's."""
        url, latest = entry.url, entry.latest_snapshot()
        if not latest or snapshot.content_hash == latest.content_hash:
            await self.store.add_snapshot(url, snapshot)
            return snapshot

        changes = entry.given.hide(compute_diff(latest.text_content, snapshot.text_content))
        await self.store.update_change(url, snapshot, changes)
        if entry.webhook_url:
            # A task of its own: the check can be cancelled, and a caller does not wait for the receiver.
            get_state().background.start(
                self._fire_change_webhook(entry, entry.webhook_url, changes, snapshot, entry.change_count)
            )
        return snapshot

    async def _fire_change_webhook(
        self,
        entry: WatchEntry,
        webhook_url: str,
        changes: List[str],
        snapshot: PageSnapshot,
        change_count: int,
    ):
        """Fire a webhook notification for page changes."""
        payload = {
            "event": "page_changed",
            "url": entry.shown_url,
            "domain": entry.domain,
            "change_count": change_count,
            "change_count_this_watch": len(changes),
            "changes": changes[:20],  # Send top 20 changes
            "content_hash": snapshot.content_hash,
            "detected_at": datetime.now(timezone.utc).isoformat(),
            "metadata": entry.given.hide_metadata(snapshot.metadata),
        }

        try:
            await send_webhook_with_retry(webhook_url, payload, max_retries=3)
        except Exception as e:
            logger.warning(f"Change webhook failed: {own_words(e)}")

    async def start_monitoring(
        self,
        url: str,
        interval_seconds: int = 3600,
    ) -> asyncio.Task:
        """Start background monitoring of a URL."""
        if url in self._monitor_tasks:
            self._monitor_tasks[url].cancel()

        async def _monitor_loop():
            while True:
                try:
                    await asyncio.sleep(interval_seconds)
                    await self.check_and_notify(url)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    given = given_for(url, await self.store.get(url))
                    logger.warning("Monitor check failed for %s", given.hide_in_log(f"{shown(url)}: {own_words(e)}"))

        task = asyncio.create_task(_monitor_loop())
        self._monitor_tasks[url] = task
        return task

    def stop_all(self) -> None:
        """Stop the background monitoring of every URL."""
        for task in self._monitor_tasks.values():
            task.cancel()
        self._monitor_tasks.clear()

    async def stop_monitoring(self, url: str):
        """Stop background monitoring of a URL."""
        if url in self._monitor_tasks:
            self._monitor_tasks[url].cancel()
            del self._monitor_tasks[url]
