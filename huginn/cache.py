"""
Huginn Response Cache

A lightweight in-memory TTL cache for scrape/crawl responses.
Avoids re-scraping the same URL within a configurable time window.

Key design:
- Cache key is a hash of (url, formats, params) so different
  scrape options for the same URL are cached separately.
- Entries expire after TTL seconds, and are then let go, also when nobody asks.
- Limits on the number of entries and on their bytes keep the memory bounded.
- For use on one event loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import time
from typing import Any, Optional

from .models import ScrapeData
from .web_address import shown

logger = logging.getLogger(__name__)


# A page with its source and a picture can be several MB. This leaves most of a
# container of 2 GB to the browser and the pages that are being read.
_MAX_BYTES = 100 * 1024 * 1024


class CacheEntry:
    __slots__ = ("value", "expires_at", "size", "url", "timer")

    def __init__(self, value: Any, ttl: float, url: Optional[str], timer: asyncio.TimerHandle):
        self.value = value
        self.expires_at = time.monotonic() + ttl
        self.size = sys.getsizeof(value)
        self.url = url
        self.timer = timer


class AsyncTTLCache:
    """
    TTL cache for texts, with a limit on their number and on their bytes.

    When either is reached, the oldest entries go first.
    """

    def __init__(self, max_size: int = 10_000, default_ttl: float = 300.0, max_bytes: int = _MAX_BYTES):
        """
        Args:
            max_size: Maximum number of entries.
            default_ttl: Default time-to-live in seconds for each entry.
            max_bytes: Maximum memory of all values together. A larger value is not kept.
        """
        self._store: dict[str, CacheEntry] = {}
        self._bytes = 0
        self._max_size = max_size
        self._max_bytes = max_bytes
        self._default_ttl = default_ttl

    def _drop(self, key: str) -> None:
        entry = self._store.pop(key, None)
        if entry:
            entry.timer.cancel()
            self._bytes -= entry.size

    # ── public API ─────────────────────────────────────────────────────────────

    async def get(self, key: str) -> Optional[Any]:
        """Return cached value if present and not expired, else None."""
        entry = self._store.get(key)
        if entry is None:
            return None
        if time.monotonic() > entry.expires_at:
            self._drop(key)
            return None
        return entry.value

    async def set(self, key: str, value: Any, ttl: Optional[float] = None, url: Optional[str] = None):
        """Store value under key. *url* is the page it came from, for delete_url()."""
        self._drop(key)
        size = sys.getsizeof(value)
        if size > self._max_bytes:
            return
        while self._store and (len(self._store) >= self._max_size or self._bytes + size > self._max_bytes):
            self._drop(next(iter(self._store)))
        ttl_seconds = ttl if ttl is not None else self._default_ttl
        timer = asyncio.get_running_loop().call_later(ttl_seconds, self._drop, key)
        self._store[key] = CacheEntry(value, ttl_seconds, url, timer)
        self._bytes += size

    async def delete(self, key: str):
        """Remove a specific entry."""
        self._drop(key)

    async def delete_url(self, url: str) -> int:
        """Remove every entry of a page. Returns how many there were."""
        keys = [key for key, entry in self._store.items() if entry.url == url]
        for key in keys:
            self._drop(key)
        return len(keys)

    async def clear(self):
        """Remove all entries."""
        for key in list(self._store):
            self._drop(key)

    async def stats(self) -> dict[str, Any]:
        """Return cache statistics."""
        now = time.monotonic()
        return {
            "entries": len(self._store),
            "max_size": self._max_size,
            "bytes": self._bytes,
            "max_bytes": self._max_bytes,
            "expired": sum(1 for e in self._store.values() if now > e.expires_at),
            "ttl_seconds": self._default_ttl,
        }

    def get_sync(self, key: str) -> Optional[Any]:
        """Synchronous get — for use in non-async contexts."""
        entry = self._store.get(key)
        if entry is None:
            return None
        if time.monotonic() > entry.expires_at:
            return None
        return entry.value


# ── Global cache instance ───────────────────────────────────────────────────────

_response_cache: Optional[AsyncTTLCache] = None


async def get_response_cache() -> AsyncTTLCache:
    global _response_cache
    if _response_cache is None:
        _response_cache = AsyncTTLCache()
    return _response_cache


_ADDRESS = re.compile(r"([^:/?#]+://)([^/?#]*@)?([^/?#]*)(.*)", re.DOTALL)


def _cache_url(url: str) -> str:
    """Lower-case the scheme and host only. Everything else can name another page.

    It works on the text, because taking an address apart and joining it again
    drops an empty "?" and "#".
    """
    match = _ADDRESS.fullmatch(url.strip())
    if not match:
        return url
    scheme, user, host, rest = match.groups(default="")
    return f"{scheme.lower()}{user}{host.lower()}{rest}"


def make_cache_key(url: str, formats: tuple, extra: Optional[dict] = None) -> str:
    """
    Build a deterministic cache key for a scrape request.

    The key is a SHA256 of the canonical request parameters, so the same
    URL with identical options hits the cache, but different options miss.
    """
    canonical = {
        "url": _cache_url(url),
        "formats": sorted(getattr(f, "name", f) for f in formats),  # handle both Enum and str
    }
    if extra:
        filtered = {k: v for k, v in extra.items() if v is not None}
        if filtered:
            canonical["extra"] = {k: v for k, v in sorted(filtered.items())}
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


async def cache_scrape_result(
    url: str,
    formats: list,
    result: ScrapeData,
    ttl: float = 300.0,
    extra: Optional[dict] = None,
) -> None:
    """Cache a successful ScrapeData result."""
    cache = await get_response_cache()
    key = make_cache_key(url, tuple(formats), extra)
    await cache.set(key, result.model_dump_json(), ttl=ttl, url=_cache_url(url))


async def get_cached_scrape_result(
    url: str,
    formats: list,
    extra: Optional[dict] = None,
) -> Optional[ScrapeData]:
    """Retrieve a cached ScrapeData result, or None if not present/expired."""
    cache = await get_response_cache()
    key = make_cache_key(url, tuple(formats), extra)
    data = await cache.get(key)
    if data is None:
        return None
    try:
        return ScrapeData.model_validate_json(data)
    except Exception:
        return None


async def invalidate_cache(url: Optional[str] = None):
    """Forget the entries of one page, or all of them when *url* is None."""
    cache = await get_response_cache()
    if url is None:
        await cache.clear()
    else:
        count = await cache.delete_url(_cache_url(url))
        logger.debug(f"Cache invalidated for {shown(url)} ({count} entries)")
