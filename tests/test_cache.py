"""
Tests for the response cache module.
"""

import asyncio

from huginn.cache import (
    AsyncTTLCache,
    make_cache_key,
)
from huginn.models import ScrapeRequest
from huginn.routers.scrape import _cache_context
from huginn.utils import EGRESS_CACHE_CONTRACT
from tests.test_search_queue import clock  # noqa: F401 - a fixture


class TestAsyncTTLCache:
    async def test_set_and_get(self):
        cache = AsyncTTLCache(default_ttl=60.0)
        await cache.set("key1", "value1")
        result = await cache.get("key1")
        assert result == "value1"

    def test_entry_goes_when_its_time_is_over_and_nobody_asks(self, clock):  # noqa: F811
        cache = AsyncTTLCache(default_ttl=60.0)

        async def fill():
            await cache.set("short", "value")
            await cache.set("long", "value", ttl=120)
            await cache.set("replaced", "old")
            await cache.set("replaced", "new", ttl=120)
            await asyncio.sleep(59)
            assert (await cache.stats())["entries"] == 3
            await asyncio.sleep(2)
            stats = await cache.stats()
            assert (stats["entries"], stats["expired"]) == (2, 0)
            assert (await cache.get("short"), await cache.get("replaced")) == (None, "new")
            await asyncio.sleep(60)
            return await cache.stats()

        stats = clock.run(fill())
        assert (stats["entries"], stats["bytes"]) == (0, 0)

    async def test_bytes_are_limited_and_the_oldest_goes_first(self):
        page = "x" * 1000
        cache = AsyncTTLCache(max_bytes=3500)
        for name in "abcd":
            await cache.set(name, page)
        assert [await cache.get(name) is None for name in "abcd"] == [True, False, False, False]
        await cache.set("huge", "x" * 4000)
        stats = await cache.stats()
        assert (stats["entries"], await cache.get("huge")) == (3, None)
        assert 3000 < stats["bytes"] <= stats["max_bytes"] == 3500

    async def test_storing_a_key_again_evicts_no_other(self):
        cache = AsyncTTLCache(max_size=2)
        for name in ("a", "b", "b"):
            await cache.set(name, "x")
        assert await cache.get("a") == "x"

    async def test_delete(self):
        cache = AsyncTTLCache(default_ttl=60.0)
        await cache.set("key1", "value1")
        await cache.delete("key1")
        assert await cache.get("key1") is None

    async def test_clear(self):
        cache = AsyncTTLCache(default_ttl=60.0)
        await cache.set("k1", "v1")
        await cache.set("k2", "v2")
        await cache.clear()
        assert await cache.get("k1") is None
        assert await cache.get("k2") is None

    async def test_max_size_eviction(self):
        cache = AsyncTTLCache(max_size=3, default_ttl=60.0)
        for i in range(3):
            await cache.set(f"key{i}", f"value{i}")
        assert await cache.get("key0") == "value0"

        await cache.set("key3", "value3")
        assert (await cache.stats())["entries"] == 3
        assert await cache.get("key0") is None

    async def test_stats(self):
        cache = AsyncTTLCache(max_size=100, default_ttl=30.0)
        await cache.set("k1", "v1")
        await cache.set("k2", "v2")
        stats = await cache.stats()
        assert stats["entries"] == 2
        assert stats["max_size"] == 100
        assert stats["ttl_seconds"] == 30.0
        assert stats["expired"] == 0

    async def test_sync_get(self):
        cache = AsyncTTLCache(default_ttl=60.0)
        await cache.set("k1", "v1")
        assert cache.get_sync("k1") == "v1"
        assert cache.get_sync("nonexistent") is None

    async def test_concurrent_access(self):
        cache = AsyncTTLCache(default_ttl=60.0)
        await asyncio.gather(*[cache.set(f"k{i}", f"v{i}") for i in range(100)])
        results = await asyncio.gather(*[cache.get(f"k{i}") for i in range(100)])
        assert all(r == f"v{i}" for i, r in enumerate(results))


class TestMakeCacheKey:
    def test_same_url_same_key(self):
        k1 = make_cache_key("https://example.com", ("markdown",))
        k2 = make_cache_key("https://example.com", ("markdown",))
        assert k1 == k2

    def test_url_normalized(self):
        # Case is normalized but trailing slash is preserved
        k1 = make_cache_key("https://Example.com/page/", ())
        k2 = make_cache_key("https://example.com/page/", ())
        assert k1 == k2

    def test_different_urls_different_keys(self):
        k1 = make_cache_key("https://example.com/page1", ())
        k2 = make_cache_key("https://example.com/page2", ())
        assert k1 != k2

    def test_different_formats_different_key(self):
        k1 = make_cache_key("https://example.com", ("markdown",))
        k2 = make_cache_key("https://example.com", ("html",))
        assert k1 != k2

    def test_with_extra_params(self):
        k1 = make_cache_key("https://example.com", ("markdown",), {"timeout": 30000})
        k2 = make_cache_key("https://example.com", ("markdown",), {"timeout": 30000})
        assert k1 == k2

    def test_extra_order_doesnt_matter(self):
        k1 = make_cache_key("https://example.com", (), {"a": 1, "b": 2})
        k2 = make_cache_key("https://example.com", (), {"b": 2, "a": 1})
        assert k1 == k2

    def test_none_extras_ignored(self):
        k1 = make_cache_key("https://example.com", (), {"timeout": None})
        k2 = make_cache_key("https://example.com", (), {})
        assert k1 == k2

    def test_socket_gateway_contract_invalidates_legacy_scrape_entries(self):
        request = ScrapeRequest(url="https://example.com", render_mode="starsearch")
        current = _cache_context(request, {"mode": "direct"})
        legacy = dict(current)
        legacy.pop("_egress_contract")

        assert current["_egress_contract"] == EGRESS_CACHE_CONTRACT
        assert make_cache_key(request.url, ("markdown",), current) != make_cache_key(
            request.url,
            ("markdown",),
            legacy,
        )
