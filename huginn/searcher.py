"""Huginn Searcher — resilient keyless search through StarSearch.

Production search renders independent Bing and DuckDuckGo search
pages in the shared StarSearch browser runtime. A process-local health
registry scores latency and success, opens bounded circuits after repeated
failures, and makes every engine selection/failure visible in the API
response. Every search takes its turn in the queue all callers share (see
search_queue.py), so an engine never gets a burst.
"""

import asyncio
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import search_queue
from .browser import BrowserManager
from .browser_places import BrowserBusyError, when_free
from .config import SearchConfig
from .errors import HuginnRuntimeError, HuginnValueError, is_own_fault, text_of
from .models import (
    OutputFormat,
    SearchEngineAttempt,
    SearchEngineError,
    SearchEngineHealth,
    SearchMetadata,
    SearchResultItem,
)
from .page_actions import ActionsMayBeDoneError
from .question import search_words
from .reading import fair_share
from .scraper import Scraper
from .search_filters import EngineFilters, SearchFilters, filters_for
from .search_queue import EngineNotAskedError, Question, SearchBusyError, SearchQueue
from .search_text import without_asking
from .utils import (
    _map_exception_to_error_code,
    build_egress_metadata,
    failure_code,
    proxy_failure_likely,
    scrape_failure,
)
from .web_address import own_words, shown
from .words import count_words, stemmed_words

logger = logging.getLogger(__name__)

STARSEARCH_ENGINE_NAMES = ("bing", "brave", "duckduckgo")
# Brave hides the addresses of its results, so it is asked only by name.
_AUTOMATIC_ENGINES = ("bing", "duckduckgo")
# What an engine answers when it wants fewer requests.
_REFUSALS = frozenset({"captcha_detected", "rate_limited"})
_LONGEST_PAUSE = 3600.0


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
    refusals: int = 0  # Since the last success.


class SearchEngineHealthRegistry:
    """Thread-safe, process-local engine scoring and circuit breaker.

    Health is intentionally runtime state rather than durable user state: a
    daemon/container restart provides a clean probe window, while every search
    response exposes the current evidence. Two consecutive failures open an
    engine for 30 seconds; the other independent rendered engine remains
    eligible. An answer that is empty or does not fit is no success, and a
    failure only once another engine has shown a better one. One bot check or HTTP 429 opens it at once for block_pause_seconds,
    and for twice as long each time it happens again before a success.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 2,
        cooldown_seconds: float = 30.0,
        block_pause_seconds: float = 300.0,
    ):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.block_pause_seconds = block_pause_seconds
        # DuckDuckGo starts first. On 2026-12-16 it answered whole questions
        # while Bing matched one word of them. Measured health takes over from here.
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
            names = [requested] if requested != "auto" else list(_AUTOMATIC_ENGINES)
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
            state.refusals = 0
            state.circuit_open_until = 0.0
            state.last_error_code = None
            state.success_ema = state.success_ema * 0.7 + 0.3
            state.latency_ema_ms = state.latency_ema_ms * 0.7 + max(0, latency_ms) * 0.3

    def record_answer(self, engine: str, latency_ms: int) -> None:
        """Count an attempt that is neither a success nor a failure, such as an empty answer."""
        with self._lock:
            state = self._states[engine]
            state.attempts += 1
            state.latency_ema_ms = state.latency_ema_ms * 0.7 + max(0, latency_ms) * 0.3

    def record_failure(self, engine: str, latency_ms: int, error_code: str) -> None:
        self.record_answer(engine, latency_ms)
        self.blame(engine, error_code)

    def blame(self, engine: str, error_code: str) -> None:
        """Count an attempt that is already recorded as a failure, and pause the engine when that is due."""
        now = time.monotonic()
        with self._lock:
            state = self._states[engine]
            state.consecutive_failures += 1
            state.last_error_code = error_code
            state.success_ema *= 0.7
            pause = self.cooldown_seconds if state.consecutive_failures >= self.failure_threshold else 0.0
            if error_code in _REFUSALS:
                longer = self.block_pause_seconds * 2 ** min(state.refusals, 16)
                pause = max(pause, min(longer, _LONGEST_PAUSE))
                state.refusals += 1
            state.circuit_open_until = max(state.circuit_open_until, now + pause)

    def paused_for(self, engine: str) -> float:
        """Seconds until the engine may be asked again, 0 when it may be now."""
        with self._lock:
            return max(0.0, self._states[engine].circuit_open_until - time.monotonic())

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


def configure_search(pace: SearchConfig) -> None:
    """Use these settings for the queue and the pauses that all callers share."""
    search_queue.SEARCH_QUEUE.pace = pace
    SEARCH_ENGINE_HEALTH.block_pause_seconds = pace.block_pause_seconds


# Share of the results that must hold a fair part of the question's words.
_FITTING_SHARE = 0.3


def _result_text(result: Any) -> str:
    """Title, snippet and link of a result. Raises TypeError for a malformed one."""
    if not isinstance(result, dict):
        raise TypeError("A search result is no record")
    # A field may be missing or null. join() refuses anything else that is not text.
    return " ".join("" if result.get(k) is None else result[k] for k in ("title", "snippet", "link"))


def result_fits(query: str, results: List[Dict[str, Any]]) -> List[str]:
    """How well each result fits the question: "full", "partial" or "none".

    A full fit holds a fair part of the question's words, and "none" not a single
    one. A question of small words cannot be judged, so everything fits it.
    """
    words = set(stemmed_words(" ".join(search_words(query))))
    needed = fair_share(words)
    fits = []
    for result in results:
        shared = len(count_words(words, stemmed_words(_result_text(result))))
        fits.append("full" if shared >= needed else "partial" if shared else "none")
    return fits


def fitting_share(query: str, results: List[Dict[str, Any]]) -> float:
    """Share of the results that fit the question, 0 to 1.

    An engine that distrusts a visitor can return a full page of results for
    one word of the question, and they look like a success.
    """
    return result_fits(query, results).count("full") / len(results) if results else 1.0


def _best_fit_first(query: str, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The results with their fit. Those that fit alike keep the engine's order."""
    marked = [{**result, "fit": fit} for result, fit in zip(results, result_fits(query, results))]
    return sorted(marked, key=lambda result: ("full", "partial", "none").index(result["fit"]))


def _since(started: float) -> int:
    """Milliseconds since *started*."""
    return max(0, round((time.monotonic() - started) * 1000))


@dataclass
class _Doubt:
    """An engine's answer that was empty or did not fit. The engine is blamed for it once, by the
    first caller who gets fitting results from another engine, however many callers share it."""

    engine: str
    code: str
    settled: bool = False


class _PoorResults(list):
    """Results that do not fit the question."""

    def __init__(self, results: List[Dict[str, Any]], doubt: _Doubt):
        super().__init__(results)
        self.doubt = doubt


class _FailedAttemptError(HuginnRuntimeError):
    """An engine gave nothing that can be used. Every caller that shares the search gets it."""

    def __init__(
        self, error: SearchEngineError, *, status: str = "error", latency_ms: int = 0, doubt: Optional[_Doubt] = None
    ):
        super().__init__(error.message)
        self.error, self.status, self.latency_ms, self.doubt = error, status, latency_ms, doubt


class _PausedError(_FailedAttemptError, EngineNotAskedError):
    """The engine is left alone for now, so it was not asked."""

    def __init__(self, engine: str, seconds: float):
        wait = max(1, math.ceil(seconds))
        message = f"{engine} is left alone for {wait} more seconds after it failed or refused"
        error = SearchEngineError(code="circuit_open", message=message, retry_after_seconds=wait)
        super().__init__(error, status="circuit_open")


class _NoBrowserError(_FailedAttemptError, EngineNotAskedError):
    """Huginn's own browser is full. That says nothing about the engine."""

    def __init__(self, full: BrowserBusyError):
        error = SearchEngineError(
            code="browser_busy", message=own_words(full), retry_after_seconds=full.retry_after
        )
        super().__init__(error, status="busy")


@dataclass(frozen=True)
class _Found:
    engine: str
    results: List[Dict[str, Any]]
    share: float
    age: Optional[float]  # Seconds since the engine gave it, None for a new answer.

    @property
    def fits(self) -> bool:
        return self.share >= _FITTING_SHARE


@dataclass
class _Request:
    """One search: what is asked, and what happened at each engine so far."""

    query: str
    limit: int
    engine: str
    filters: Dict[str, EngineFilters]
    wait_until: float
    attempts: List[SearchEngineAttempt] = field(default_factory=list)
    doubts: List[_Doubt] = field(default_factory=list)

    def note(self, engine: str, status: str, **details: Any) -> None:
        self.attempts.append(
            SearchEngineAttempt(engine=engine, status=status, ignored_filters=self.filters[engine].ignored, **details)
        )


class Searcher:
    """Health-scored Bing/Brave/DuckDuckGo web search rendered only by StarSearch."""

    def __init__(
        self,
        browser: BrowserManager,
        fallback_chain: bool = True,
        *,
        health_registry: Optional[SearchEngineHealthRegistry] = None,
        queue: Optional[SearchQueue] = None,
        proxy_provider: Any = None,
        proxy_lease: Any = None,
    ):
        self.browser = browser
        self.scraper = Scraper(browser)
        self.fallback_chain = fallback_chain
        self.health_registry = health_registry or SEARCH_ENGINE_HEALTH
        self.queue = queue or search_queue.SEARCH_QUEUE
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
            engine: ``auto`` for Bing and DuckDuckGo, or the name of one engine:
                ``bing``, ``brave`` or ``duckduckgo``
            scrape_results: Whether to scrape result URLs (disable for fast search-only)

        Raises SearchBusyError when nothing was found and an engine had no turn
        for this search in time, and BrowserBusyError when the browser had no
        room for it. An empty list means that the engines failed.
        """
        if scrape_formats is None:
            scrape_formats = [OutputFormat.MARKDOWN]
        if engine not in {"auto", *STARSEARCH_ENGINE_NAMES}:
            raise HuginnValueError(f"The search engine must be auto or one of {', '.join(STARSEARCH_ENGINE_NAMES)}")

        wanted = SearchFilters(country=country, language=language, time_range=tbs)
        request = _Request(
            query=query,
            limit=limit,
            engine=engine,
            filters={name: filters_for(name, wanted) for name in STARSEARCH_ENGINE_NAMES},
            wait_until=time.monotonic() + self.queue.pace.wait_seconds,
        )
        found = await self._ask_engines(request)
        self.last_metadata = self._describe(request, found)
        if found is None:
            busy = [attempt.error for attempt in request.attempts if attempt.status == "busy"]
            if any(error.code == "browser_busy" for error in busy):
                raise BrowserBusyError()
            if busy:
                raise SearchBusyError(min(error.retry_after_seconds for error in busy))
            logger.error("All eligible StarSearch-rendered search engines failed")
            return []
        results = _best_fit_first(query, found.results)[:limit]
        logger.info("Using StarSearch->%s for query with %d results", found.engine, len(results))
        # A page that shares no word with the question is listed, and not read.
        to_read = [result for result in results if scrape_results and result["fit"] != "none"]
        annotated = [{**result, "engine": found.engine, "render_mode": "starsearch"} for result in to_read]
        read = await self._scrape_results(annotated, scrape_formats, scrape_kwargs) if to_read else []
        return read + [self._listed(result, found.engine) for result in results if result not in to_read]

    def _question(self, request: _Request, engine: str) -> Question:
        return Question(
            engine=engine,
            query=" ".join(request.query.split()),
            params=tuple(sorted(request.filters[engine].params.items())),
            proxy=tuple(sorted((self.proxy or {}).items())),
        )

    def _order(self, request: _Request) -> List[str]:
        """The engines to try, best first. Notes the ones that are left alone for now.

        An engine whose fitting answer is still in memory goes first, also while it
        is left alone: nothing is sent to it.
        """
        ordered, opened = self.health_registry.select(
            requested=request.engine,
            fallback_chain=self.fallback_chain,
            shortfalls={name: len(plan.ignored) for name, plan in request.filters.items()},
        )
        known = []
        for name in ordered + opened:
            kept = self.queue.kept(self._question(request, name), request.limit)
            if kept and fitting_share(request.query, kept.results) >= _FITTING_SHARE:
                known.append(name)
        for name in opened:
            if name not in known:
                paused = _PausedError(name, self.health_registry.paused_for(name))
                request.note(name, paused.status, error=paused.error)
        ordered = known + [name for name in ordered if name not in known]
        return ordered if self.fallback_chain else ordered[:1]

    async def _ask_engines(self, request: _Request) -> Optional[_Found]:
        """The first answer that fits the question, or the best of the others."""
        best: Optional[_Found] = None
        for name in self._order(request):
            found = await self._ask_in_turn(request, name)
            if found is None:
                if request.attempts[-1].error.code == "browser_busy":
                    break  # Another engine needs the same browser.
                continue
            if found.fits:
                self._settle(request.doubts)
                return found
            # On a tie the engine asked first, the healthier one, stays.
            if best is None or found.share > best.share:
                best = found
        return best

    def _settle(self, doubts: List[_Doubt]) -> None:
        """Blame the engines whose answers were poor, now that another engine found what was asked for."""
        for doubt in doubts:
            if not doubt.settled:
                doubt.settled = True
                self.health_registry.blame(doubt.engine, doubt.code)

    async def _ask_in_turn(self, request: _Request, engine: str) -> Optional[_Found]:
        """One engine's answer, from memory or on its next turn. Notes how it went."""
        try:
            answer = await self.queue.ask(
                self._question(request, engine),
                request.limit,
                lambda: self._ask_engine(request, engine),
                wait_until=request.wait_until,
            )
        except SearchBusyError as busy:
            error = SearchEngineError(
                code="search_busy", message=own_words(busy), retry_after_seconds=busy.retry_after
            )
            request.note(engine, "busy", error=error)
            return None
        except _FailedAttemptError as failed:
            request.note(engine, failed.status, latency_ms=failed.latency_ms, error=failed.error)
            if failed.doubt:
                request.doubts.append(failed.doubt)
            return None
        if isinstance(answer.results, _PoorResults):
            request.doubts.append(answer.results.doubt)
        results = list(answer.results)
        found = _Found(engine, results, fitting_share(request.query, results), answer.age)
        request.note(
            engine,
            "success" if found.fits else "error",
            latency_ms=round(answer.took * 1000),
            result_count=len(results),
            cached=answer.age is not None,
            error=None if found.fits else SearchEngineError(
                code="irrelevant_results",
                message=f"{engine} returned results that do not fit the question",
                retryable=True,
            ),
        )
        return found

    async def _ask_engine(self, request: _Request, engine: str) -> List[Dict[str, Any]]:
        """Send one search and count it for the engine's health.

        Runs once for all callers that share it. Raises _FailedAttemptError.
        """
        from . import starsearch_scrape

        # The engine may have refused another search while this one waited.
        if paused := self.health_registry.paused_for(engine):
            raise _PausedError(engine, paused)
        started = time.monotonic()
        asked = without_asking(request.query) if engine == "bing" else request.query
        try:
            results = await when_free(
                lambda: starsearch_scrape.search_web(
                    engine,
                    asked,
                    request.limit,
                    proxy=self.proxy,
                    params=request.filters[engine].params,
                    queue_until=request.wait_until,
                ),
                request.wait_until,
            )
            # In here, so that a malformed result is a failure of this engine alone.
            fits = fitting_share(request.query, results) >= _FITTING_SHARE
        except BrowserBusyError as full:
            raise _NoBrowserError(full) from full
        except starsearch_scrape.LinksHiddenError as hidden:
            # The engine works as it means to, so its health stays as it is.
            error = SearchEngineError(code="links_hidden", message=own_words(hidden), retryable=False)
            raise _FailedAttemptError(error, latency_ms=_since(started)) from hidden
        except Exception as exc:
            self._report_proxy_failure(exc)
            logger.warning("StarSearch->%s search failed: %s", engine, own_words(exc), exc_info=is_own_fault(exc))
            raise self._failed(engine, started, self._classify_engine_error(exc)) from exc
        if not results:
            latency_ms = _since(started)
            self.health_registry.record_answer(engine, latency_ms)
            error = SearchEngineError(code="empty_results", message=f"{engine} says it has no results for this")
            raise _FailedAttemptError(error, status="empty", latency_ms=latency_ms, doubt=_Doubt(engine, error.code))
        self._report_proxy_success()
        if fits:
            self.health_registry.record_success(engine, _since(started))
        else:
            logger.warning("StarSearch->%s results do not fit the question", engine)
            self.health_registry.record_answer(engine, _since(started))
            results = _PoorResults(results, _Doubt(engine, "irrelevant_results"))
        return results

    def _failed(self, engine: str, started: float, error: SearchEngineError) -> _FailedAttemptError:
        latency_ms = _since(started)
        self.health_registry.record_failure(engine, latency_ms, error.code)
        return _FailedAttemptError(error, latency_ms=latency_ms)

    def _describe(self, request: _Request, found: Optional[_Found]) -> SearchMetadata:
        tried = [attempt for attempt in request.attempts if attempt.status != "circuit_open"]
        # An engine that was named and found nothing still says what it left out.
        asked = found.engine if found else next((a.engine for a in tried if a.engine == request.engine), None)
        return SearchMetadata(
            selected_engine=found.engine if found else None,
            applied_filters=request.filters[asked].applied if asked else [],
            ignored_filters=request.filters[asked].ignored if asked else [],
            fallback_used=len(tried) > 1 or len(tried) < len(request.attempts),
            low_relevance=found is not None and not found.fits,
            cached=found is not None and found.age is not None,
            cached_age_seconds=round(found.age) if found and found.age is not None else None,
            attempts=request.attempts,
            engines=self.health_registry.snapshot(),
        )

    def _listed(self, result: Dict[str, Any], engine: str) -> SearchResultItem:
        """A result as the engine listed it, without its page."""
        return SearchResultItem(
            metadata={
                "title": result.get("title", ""),
                "url": result.get("link", ""),
                "snippet": result.get("snippet", ""),
                "fit": result.get("fit"),
                "engine": engine,
                "render_mode": "starsearch",
                "egress": self._egress_metadata(result.get("_egress")),
            }
        )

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
            listed = {
                "title": result.get("title", ""),
                "url": result.get("link", ""),
                "snippet": result.get("snippet", ""),
                "fit": result.get("fit"),
                "engine": result.get("engine", ""),
                "render_mode": result.get("render_mode", "starsearch"),
            }

            def unread(error: Exception, **why: Any) -> SearchResultItem:
                """The result as the engine listed it, with the reason that its page is missing."""
                self._report_proxy_failure(error)
                logger.warning("Failed to scrape %s: %s", shown(result.get("link")), own_words(error))
                return SearchResultItem(metadata={**listed, "error": own_words(error), **why})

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
                        status, message = failure
                        page = (data.metadata or {}) if data else {}
                        why = {name: page[name] for name in ("status_code", "blocked_by", "retryable") if page.get(name) is not None}
                        return unread(HuginnRuntimeError(message), error_code=failure_code(data, status), **why)
                    self._report_proxy_success()
                    if self.proxy_provider is not None and self.proxy_lease is not None:
                        data.metadata = data.metadata or {}
                        data.metadata["egress"] = self._egress_metadata(
                            data.metadata.get("egress")
                        )
                    item = SearchResultItem(
                        markdown=data.markdown,
                        html=data.html,
                        metadata={**listed, **(data.metadata or {})},
                    )
                    return item
                except Exception as e:
                    acted = {"retryable": False} if isinstance(e, ActionsMayBeDoneError) else {}
                    return unread(e, error_code=_map_exception_to_error_code(e), **acted)

        tasks = [scrape_one(r) for r in results]
        items = await asyncio.gather(*tasks, return_exceptions=True)

        for item in items:
            if isinstance(item, SearchResultItem):
                scraped_items.append(item)

        return scraped_items
