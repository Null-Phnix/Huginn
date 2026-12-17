"""Huginn Searcher — resilient keyless search through StarSearch.

Production search renders independent Bing, Brave, and DuckDuckGo search
pages in the shared StarSearch browser runtime. A process-local health
registry scores latency and success, opens bounded circuits after repeated
failures, and makes every engine selection/failure visible in the API
response.
"""

import asyncio
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .browser import BrowserManager
from .errors import HuginnRuntimeError, HuginnValueError, text_of
from .models import (
    OutputFormat,
    SearchEngineAttempt,
    SearchEngineError,
    SearchEngineHealth,
    SearchMetadata,
    SearchResultItem,
)
from .reading import content_words, fair_share
from .scraper import Scraper
from .search_filters import SearchFilters, filters_for
from .utils import build_egress_metadata, proxy_failure_likely, scrape_failure
from .web_address import own_words

logger = logging.getLogger(__name__)

STARSEARCH_ENGINE_NAMES = ("bing", "brave", "duckduckgo")


@dataclass
class _EngineState:
    """Mutable health state for one search engine."""

    success_ema: float
    latency_ema_ms: float
    attempts: int = 0
    successes: int = 0
    consecutive_failures: int = 0
    circuit_open_until: float = 0.0
    last_error_code: Optional[str] = None


class SearchEngineHealthRegistry:
    """Thread-safe, process-local engine scoring and circuit breaker.

    Health is intentionally runtime state rather than durable user state: a
    daemon/container restart provides a clean probe window, while every search
    response exposes the current evidence. Two consecutive failures open an
    engine for 30 seconds; the other independent rendered engine remains
    eligible.
    """

    def __init__(self, *, failure_threshold: int = 2, cooldown_seconds: float = 30.0):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        # DuckDuckGo starts first. On 2026-12-16 it answered whole questions
        # while Bing matched one word of them and Brave hid its links. Measured
        # health takes over from here.
        self._states = {
            "bing": _EngineState(success_ema=0.88, latency_ema_ms=1900.0),
            "brave": _EngineState(success_ema=0.88, latency_ema_ms=1900.0),
            "duckduckgo": _EngineState(success_ema=0.95, latency_ema_ms=1800.0),
        }
        self._lock = threading.Lock()

    @staticmethod
    def _score(state: _EngineState) -> float:
        latency_penalty = min(state.latency_ema_ms, 15_000.0) / 300.0
        return round(max(0.0, state.success_ema * 100.0 - latency_penalty), 2)

    def select(
        self,
        *,
        requested: str = "auto",
        fallback_chain: bool = True,
        shortfalls: Optional[Mapping[str, int]] = None,
    ) -> Tuple[List[str], List[str]]:
        """Return eligible engines, best first, plus currently open engines.

        *shortfalls* counts what each engine cannot do of this request. The
        engine with the fewest goes first, and the health score settles a tie.
        """
        missing = shortfalls or {}
        now = time.monotonic()
        with self._lock:
            names = [requested] if requested != "auto" else list(STARSEARCH_ENGINE_NAMES)
            eligible = [name for name in names if self._states[name].circuit_open_until <= now]
            opened = [name for name in names if self._states[name].circuit_open_until > now]
            eligible.sort(key=lambda name: (missing.get(name, 0), -self._score(self._states[name])))
            if requested == "auto" and not fallback_chain:
                eligible = eligible[:1]
            return eligible, opened

    def record_success(self, engine: str, latency_ms: int) -> None:
        with self._lock:
            state = self._states[engine]
            state.attempts += 1
            state.successes += 1
            state.consecutive_failures = 0
            state.circuit_open_until = 0.0
            state.last_error_code = None
            state.success_ema = state.success_ema * 0.7 + 0.3
            state.latency_ema_ms = state.latency_ema_ms * 0.7 + max(0, latency_ms) * 0.3

    def record_failure(self, engine: str, latency_ms: int, error_code: str) -> None:
        now = time.monotonic()
        with self._lock:
            state = self._states[engine]
            state.attempts += 1
            state.consecutive_failures += 1
            state.last_error_code = error_code
            state.success_ema *= 0.7
            state.latency_ema_ms = state.latency_ema_ms * 0.7 + max(0, latency_ms) * 0.3
            if state.consecutive_failures >= self.failure_threshold:
                state.circuit_open_until = now + self.cooldown_seconds

    def snapshot(self) -> Dict[str, SearchEngineHealth]:
        now = time.monotonic()
        with self._lock:
            result: Dict[str, SearchEngineHealth] = {}
            for name, state in self._states.items():
                open_for = max(0.0, state.circuit_open_until - now)
                if open_for > 0:
                    status = "open"
                elif state.attempts == 0:
                    status = "untried"
                elif state.consecutive_failures:
                    status = "degraded"
                else:
                    status = "healthy"
                result[name] = SearchEngineHealth(
                    status=status,
                    score=self._score(state),
                    attempts=state.attempts,
                    successes=state.successes,
                    consecutive_failures=state.consecutive_failures,
                    latency_ema_ms=round(state.latency_ema_ms, 2),
                    circuit_open_for_seconds=round(open_for, 2),
                    last_error_code=state.last_error_code,
                )
            return result


SEARCH_ENGINE_HEALTH = SearchEngineHealthRegistry()

# Thai, Lao, Burmese, Khmer, Japanese and Chinese.
_NO_SPACES = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")

# Share of the results that must hold a fair part of the question's words.
_FITTING_SHARE = 0.3


def _result_text(result: Any) -> str:
    """Title, snippet and link of a result. Raises TypeError for a malformed one."""
    if not isinstance(result, dict):
        raise TypeError("A search result is no record")
    # A field may be missing or null. join() refuses anything else that is not text.
    return " ".join("" if result.get(k) is None else result[k] for k in ("title", "snippet", "link"))


def _pairs(word: str) -> set[str]:
    """Each two neighbouring characters of a word, or the word when it is that short."""
    return {word[i : i + 2] for i in range(max(1, len(word) - 1))}


def fitting_share(query: str, results: List[Dict[str, Any]]) -> float:
    """Share of the results that hold a fair part of the question's words, 0 to 1.

    An engine that distrusts a visitor can return a full page of results for
    one word of the question, and they look like a success. A question with no
    such word cannot be judged, so everything fits it. Where words are written
    without spaces, pairs of characters are compared in place of words.
    """
    words = content_words(query)
    if not words or not results:
        return 1.0
    unspaced = {word for word in words if _NO_SPACES.search(word)}
    pairs = {pair for word in unspaced for pair in _pairs(word)}
    spaced = words - unspaced
    needed = fair_share(spaced | pairs)
    fitting = 0
    for result in results:
        text = _result_text(result)
        shared = len(spaced & content_words(text)) + sum(1 for pair in pairs if pair in text.lower())
        fitting += shared >= needed
    return fitting / len(results)


class Searcher:
    """Health-scored Bing/Brave/DuckDuckGo web search rendered only by StarSearch."""

    def __init__(
        self,
        browser: BrowserManager,
        fallback_chain: bool = True,
        *,
        health_registry: Optional[SearchEngineHealthRegistry] = None,
        proxy_provider: Any = None,
        proxy_lease: Any = None,
    ):
        self.browser = browser
        self.scraper = Scraper(browser)
        self.fallback_chain = fallback_chain
        self.health_registry = health_registry or SEARCH_ENGINE_HEALTH
        self.proxy_provider = proxy_provider
        self.proxy_lease = proxy_lease
        self.proxy = proxy_lease.as_browser_proxy() if proxy_lease else None
        self.last_metadata = SearchMetadata(engines=self.health_registry.snapshot())

    def _report_proxy_success(self) -> None:
        if self.proxy_lease:
            self.proxy_lease.report_success()

    def _report_proxy_failure(self, exc: Exception) -> None:
        if self.proxy_lease and proxy_failure_likely(message=text_of(exc)):
            self.proxy_lease.report_failure(own_words(exc))

    def _egress_metadata(self, existing: Any) -> Any:
        if self.proxy_provider is None or self.proxy_lease is None:
            return existing
        return build_egress_metadata(existing, self.proxy_provider, self.proxy_lease)

    @staticmethod
    def _classify_engine_error(exc: Exception) -> SearchEngineError:
        lowered = (text_of(exc) or type(exc).__name__).lower()
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in lowered:
            code = "timeout"
        elif isinstance(exc, (ConnectionError, OSError)) or "connection" in lowered:
            code = "connection_error"
        elif "capacityexceeded" in lowered or "capacity" in lowered:
            code = "service_unavailable"
        elif "http 429" in lowered:
            code = "rate_limited"
        elif "captcha" in lowered or "challenge" in lowered:
            code = "captcha_detected"
        elif "navigate" in lowered:
            code = "navigation_failed"
        else:
            code = "upstream_error"
        return SearchEngineError(code=code, message=own_words(exc), retryable=True)

    async def search(
        self,
        query: str,
        limit: int = 5,
        scrape_formats: Optional[List[OutputFormat]] = None,
        tbs: Optional[str] = None,
        country: Optional[str] = None,
        language: Optional[str] = None,
        engine: str = "auto",
        scrape_results: bool = True,
        scrape_kwargs: Optional[Dict[str, Any]] = None,
    ) -> List[SearchResultItem]:
        """
        Search the web through health-selected StarSearch-rendered engines.

        Args:
            query: Search query
            limit: Number of results to return
            scrape_formats: Formats for scraped results
            tbs: Time range, such as ``week``, ``qdr:w`` or ``2026-01-01..2026-01-31``
            country: Two-letter code of the country whose results come first
            language: Language code, used together with a country
                (``last_metadata`` names the filters the engine cannot keep to)
            engine: ``auto``, ``bing``, ``brave``, or ``duckduckgo``
            scrape_results: Whether to scrape result URLs (disable for fast search-only)
        """
        if scrape_formats is None:
            scrape_formats = [OutputFormat.MARKDOWN]
        if engine not in {"auto", *STARSEARCH_ENGINE_NAMES}:
            raise HuginnValueError(f"The search engine must be auto or one of {', '.join(STARSEARCH_ENGINE_NAMES)}")

        from . import starsearch_scrape

        wanted = SearchFilters(country=country, language=language, time_range=tbs)
        filters = {name: filters_for(name, wanted) for name in STARSEARCH_ENGINE_NAMES}
        ordered, opened = self.health_registry.select(
            requested=engine,
            fallback_chain=self.fallback_chain,
            shortfalls={name: len(plan.ignored) for name, plan in filters.items()},
        )
        attempts: List[SearchEngineAttempt] = [
            SearchEngineAttempt(
                engine=name,
                status="circuit_open",
                error=SearchEngineError(
                    code="circuit_open",
                    message=f"{name} search circuit is cooling down",
                    retryable=True,
                ),
            )
            for name in opened
        ]
        executed = 0
        found: Optional[Tuple[str, List[Dict]]] = None
        weak: Optional[Tuple[str, List[Dict]]] = None
        weak_share = -1.0
        for name in ordered:
            executed += 1
            started = time.monotonic()
            try:
                results = await starsearch_scrape.search_web(
                    name,
                    query,
                    limit,
                    proxy=self.proxy,
                    params=filters[name].params,
                )
                # In here, so that a malformed result is a failure of this engine alone.
                share = fitting_share(query, results)
            except Exception as exc:
                self._report_proxy_failure(exc)
                latency_ms = max(0, round((time.monotonic() - started) * 1000))
                error = self._classify_engine_error(exc)
                self.health_registry.record_failure(name, latency_ms, error.code)
                attempts.append(
                    SearchEngineAttempt(
                        engine=name,
                        ignored_filters=filters[name].ignored,
                        status="error",
                        latency_ms=latency_ms,
                        error=error,
                    )
                )
                logger.warning("StarSearch->%s search failed: %s", name, exc)
                continue

            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            if not results:
                error = SearchEngineError(
                    code="empty_results",
                    message=f"{name} rendered successfully but yielded no web results",
                    retryable=True,
                )
                self.health_registry.record_failure(name, latency_ms, error.code)
                attempts.append(
                    SearchEngineAttempt(
                        engine=name,
                        ignored_filters=filters[name].ignored,
                        status="empty",
                        latency_ms=latency_ms,
                        error=error,
                    )
                )
                logger.warning("StarSearch->%s yielded no parseable web results", name)
                continue

            self._report_proxy_success()
            fits = share >= _FITTING_SHARE
            if fits:
                self.health_registry.record_success(name, latency_ms)
            else:
                self.health_registry.record_failure(name, latency_ms, "irrelevant_results")
            attempts.append(
                SearchEngineAttempt(
                    engine=name,
                    ignored_filters=filters[name].ignored,
                    status="success" if fits else "error",
                    latency_ms=latency_ms,
                    result_count=len(results),
                    error=None if fits else SearchEngineError(
                        code="irrelevant_results",
                        message=f"{name} returned results that do not fit the question",
                        retryable=True,
                    ),
                )
            )
            if not fits:
                logger.warning("StarSearch->%s results do not fit the question", name)
                # On a tie the engine asked first, the healthier one, stays.
                if share > weak_share:
                    weak, weak_share = (name, results), share
                continue
            found = (name, results)
            break

        selected = (found or weak or (None,))[0]
        # An engine that was named and found nothing still says what it left out.
        asked = selected or (engine if engine in ordered else None)
        self.last_metadata = SearchMetadata(
            selected_engine=selected,
            applied_filters=filters[asked].applied if asked else [],
            ignored_filters=filters[asked].ignored if asked else [],
            fallback_used=executed > 1 or bool(opened),
            low_relevance=found is None and weak is not None,
            attempts=attempts,
            engines=self.health_registry.snapshot(),
        )
        if not (found or weak):
            logger.error("All eligible StarSearch-rendered search engines failed")
            return []
        name, results = found or weak
        logger.info("Using StarSearch->%s for query with %d results", name, len(results))
        if scrape_results:
            annotated = [{**result, "engine": name, "render_mode": "starsearch"} for result in results]
            return await self._scrape_results(annotated, scrape_formats, scrape_kwargs)
        return [
            SearchResultItem(
                metadata={
                    "title": result.get("title", ""),
                    "url": result.get("link", ""),
                    "snippet": result.get("snippet", ""),
                    "engine": name,
                    "render_mode": "starsearch",
                    "egress": self._egress_metadata(result.get("_egress")),
                }
            )
            for result in results[:limit]
        ]

    async def _scrape_results(
        self,
        results: List[Dict],
        scrape_formats: List[OutputFormat],
        scrape_kwargs: Optional[Dict[str, Any]] = None,
    ) -> List[SearchResultItem]:
        """Scrape content from search result URLs concurrently."""
        scraped_items = []

        # Scrape top results with limited concurrency
        sem = asyncio.Semaphore(3)

        async def scrape_one(result: Dict) -> Optional[SearchResultItem]:
            async with sem:
                try:
                    kwargs = {
                        "only_main_content": True,
                        "timeout": 15000,
                        **(scrape_kwargs or {}),
                        "url": result["link"],
                        "formats": scrape_formats,
                        "proxy": self.proxy,
                    }
                    data = await self.scraper.scrape(**kwargs)
                    failure = scrape_failure(data)
                    if failure:
                        raise HuginnRuntimeError(failure[1])
                    self._report_proxy_success()
                    if self.proxy_provider is not None and self.proxy_lease is not None:
                        data.metadata = data.metadata or {}
                        data.metadata["egress"] = self._egress_metadata(
                            data.metadata.get("egress")
                        )
                    item = SearchResultItem(
                        markdown=data.markdown,
                        html=data.html,
                        metadata={
                            "title": result.get("title", ""),
                            "url": result.get("link", ""),
                            "snippet": result.get("snippet", ""),
                            "engine": result.get("engine", ""),
                            "render_mode": result.get("render_mode", "starsearch"),
                            **(data.metadata or {}),
                        }
                    )
                    return item
                except Exception as e:
                    self._report_proxy_failure(e)
                    logger.warning(f"Failed to scrape {result.get('link', '')}: {text_of(e)}")
                    # Return just the search snippet
                    return SearchResultItem(
                        metadata={
                            "title": result.get("title", ""),
                            "url": result.get("link", ""),
                            "snippet": result.get("snippet", ""),
                            "engine": result.get("engine", ""),
                            "render_mode": result.get("render_mode", "starsearch"),
                        }
                    )

        tasks = [scrape_one(r) for r in results]
        items = await asyncio.gather(*tasks, return_exceptions=True)

        for item in items:
            if isinstance(item, SearchResultItem):
                scraped_items.append(item)

        return scraped_items
