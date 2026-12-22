"""Searches of all callers wait their turn, so an engine never gets a burst."""

import asyncio
import time

import pytest

from huginn import search_queue, starsearch_scrape
from huginn.config import HuginnConfig, SearchConfig, load_config
from huginn.models import SearchRequest
from huginn.routers import search as search_router
from huginn.search_queue import EngineNotAskedError, Question, SearchBusyError, SearchQueue
from huginn.searcher import (
    SEARCH_ENGINE_HEALTH,
    SearchEngineHealthRegistry,
    Searcher,
    configure_search,
)
from huginn.state import get_state, reset_state

RESULT = [{"title": "Cats purr", "link": "https://cats.example/", "snippet": "Why cats purr."}]


class FakeTime:
    """A clock that jumps to the next timer whenever nothing else is left to do."""

    def __init__(self, loop):
        self.now = 1000.0
        self._select = loop._selector.select
        loop._selector.select = self._jump

    def _jump(self, timeout=None):
        if events := self._select(0):
            return events
        if timeout is None:
            raise RuntimeError("Everything waits, and no timer is set")
        self.now += timeout
        return []


@pytest.fixture
def clock(monkeypatch):
    loop = asyncio.new_event_loop()
    clock = FakeTime(loop)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    clock.run = loop.run_until_complete
    yield clock
    loop.close()


class Engines:
    """Stands in for StarSearch. Notes when each engine was asked, and for what."""

    def __init__(self, monkeypatch, *, takes=2.0):
        self.asked, self.running, self.peak, self.takes = [], 0, 0, takes
        self.answer = lambda engine, query: RESULT
        monkeypatch.setattr(starsearch_scrape, "search_web", self._search)

    async def _search(self, engine, query, limit, *, proxy=None, params=None, **_):
        self.asked.append((engine, query, time.monotonic()))
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.takes)
            answer = self.answer(engine, query)
            if isinstance(answer, Exception):
                raise answer
            return answer
        finally:
            self.running -= 1

    @property
    def queries(self):
        return [query for _, query, _ in self.asked]


@pytest.fixture
def engines(monkeypatch, clock):
    return Engines(monkeypatch)


def searcher(queue, health=None):
    return Searcher(browser=None, health_registry=health or SearchEngineHealthRegistry(), queue=queue)


def ask(queue, query="cats purr", engine="duckduckgo", health=None, **options):
    return searcher(queue, health).search(query, engine=engine, scrape_results=False, **options)


def pace(**settings):
    return SearchQueue(SearchConfig(**{"gap_seconds": 6.0, "wait_seconds": 60.0, **settings}))


async def _soon(coroutine):
    """A task that has begun to wait before the next line runs."""
    task = asyncio.create_task(coroutine)
    for _ in range(5):
        await asyncio.sleep(0)
    return task


class TestTurns:
    def test_three_callers_never_overlap_on_one_engine(self, clock, engines):
        queue = pace(gap_seconds=0)

        async def three():
            await asyncio.gather(*(ask(queue, f"cats purr {n}") for n in range(3)))

        clock.run(three())
        assert (len(engines.asked), engines.peak) == (3, 1)

    def test_an_engine_rests_after_each_search(self, clock, engines):
        queue = pace()

        async def three():
            await asyncio.gather(*(ask(queue, f"cats purr {n}") for n in range(3)))

        clock.run(three())
        starts = [at for _, _, at in engines.asked]
        rests = [later - earlier - engines.takes for earlier, later in zip(starts, starts[1:])]
        assert all(6.0 <= rest <= 9.0 for rest in rests)
        assert rests[0] != rests[1]  # A little chance, so callers do not fall into step.

    def test_callers_are_served_in_the_order_they_came(self, clock, engines):
        queue = pace()

        async def five():
            waiting = [await _soon(ask(queue, f"cats purr {n}")) for n in range(5)]
            await asyncio.gather(*waiting)

        clock.run(five())
        assert engines.queries == [f"cats purr {n}" for n in range(5)]

    def test_engines_do_not_wait_for_each_other(self, clock, engines):
        queue = pace()

        async def two():
            await asyncio.gather(ask(queue, engine="duckduckgo"), ask(queue, engine="bing"))

        clock.run(two())
        assert engines.asked[0][2] == engines.asked[1][2]

    def test_cancelled_caller_frees_its_place(self, clock, engines):
        queue = pace()

        async def second_gives_up():
            first, second, third = [await _soon(ask(queue, f"cats purr {n}")) for n in range(3)]
            second.cancel()
            await asyncio.gather(first, third)

        clock.run(second_gives_up())
        assert engines.queries == ["cats purr 0", "cats purr 2"]
        assert engines.asked[1][2] - engines.asked[0][2] <= 2 + 9  # One rest and not two.
        assert queue.shortest_wait("duckduckgo") <= 9


class TestBusy:
    def test_caller_past_the_limit_is_told_when_to_try_again(self, clock, engines):
        queue, engines.takes = pace(wait_seconds=10), 25.0

        async def two():
            first = await _soon(ask(queue, "cats purr 0"))
            began = time.monotonic()
            with pytest.raises(SearchBusyError) as busy:
                await ask(queue, "cats purr 1")
            assert time.monotonic() - began == 10
            assert busy.value.retry_after == 6
            await first

        clock.run(two())
        assert engines.queries == ["cats purr 0"]

    def test_wait_that_cannot_end_in_time_is_refused_at_once(self, clock, engines):
        # The second caller waits 11 seconds at most, and the third 12 at least.
        queue = pace(wait_seconds=11.5)

        async def three():
            running = [await _soon(ask(queue, f"cats purr {n}")) for n in range(2)]
            began = time.monotonic()
            with pytest.raises(SearchBusyError) as busy:
                await ask(queue, "cats purr 2")
            assert (time.monotonic() - began, busy.value.retry_after) == (0, 12)
            await asyncio.gather(*running)

        clock.run(three())

    def test_automatic_search_uses_the_engine_that_is_free(self, clock, engines):
        queue, engines.takes = pace(wait_seconds=10), 25.0

        async def two():
            first = await _soon(ask(queue, "cats purr 0"))
            other = searcher(queue)
            assert await other.search("cats purr 1", scrape_results=False)
            assert [(a.engine, a.status) for a in other.last_metadata.attempts] == [
                ("duckduckgo", "busy"), ("bing", "success"),
            ]
            await first

        clock.run(two())

    def test_route_says_search_busy_and_never_an_empty_result(self, clock, engines, monkeypatch):
        monkeypatch.setattr(search_queue, "SEARCH_QUEUE", pace(wait_seconds=1))
        engines.takes = 25.0
        reset_state()
        get_state().browser = object()
        options = {"engine": "bing"}

        async def two():
            first = await _soon(
                search_router._do_search(SearchRequest(query="cats purr", scrape_results=False, search_options=options))
            )
            answer = await search_router._do_search(SearchRequest(query="dogs bark", search_options=options))
            await first
            return answer

        try:
            answer = clock.run(two())
        finally:
            reset_state()
        assert (answer.success, answer.error_code, answer.retry_after_seconds) == (False, "search_busy", 6)
        assert "Try again in 6 seconds" in answer.error


class TestRepeats:
    def test_repeat_is_served_from_the_cache_and_says_so(self, clock, engines):
        queue = pace()

        async def twice():
            await ask(queue, "cats purr")
            await asyncio.sleep(100)
            again = searcher(queue)
            assert (await again.search(" cats  purr", scrape_results=False))[0].metadata["url"] == RESULT[0]["link"]
            return again.last_metadata

        found = clock.run(twice())
        assert len(engines.asked) == 1
        assert (found.cached, found.cached_age_seconds, found.attempts[0].cached) == (True, 100, True)

    def test_new_answer_is_not_marked_as_cached(self, clock, engines):
        once = searcher(pace())
        clock.run(once.search("cats purr", scrape_results=False))
        assert (once.last_metadata.cached, once.last_metadata.cached_age_seconds) == (False, None)

    def test_old_answer_is_asked_for_again(self, clock, engines):
        queue = pace(cache_seconds=300)

        async def twice():
            await ask(queue)
            await asyncio.sleep(301)
            await ask(queue)

        clock.run(twice())
        assert len(engines.asked) == 2

    @pytest.mark.parametrize("change", [{"engine": "bing"}, {"tbs": "week"}, {"limit": 9}, {"query": "dogs purr"}])
    def test_other_search_is_no_repeat(self, clock, engines, change):
        queue = pace()
        engines.answer = lambda engine, query: RESULT * 5

        async def two():
            await ask(queue, limit=5)
            await ask(queue, **{"limit": 5, **change})

        clock.run(two())
        assert len(engines.asked) == 2

    def test_failure_is_not_kept(self, clock, engines):
        queue = pace()
        engines.answer = lambda engine, query: []

        async def twice():
            assert await ask(queue) == []
            engines.answer = lambda engine, query: RESULT
            return await ask(queue)

        assert len(clock.run(twice())) == 1

    def test_same_search_in_flight_is_joined(self, clock, engines):
        queue, health = pace(), SearchEngineHealthRegistry()

        async def three():
            return await asyncio.gather(*(ask(queue, health=health) for _ in range(3)))

        assert [len(found) for found in clock.run(three())] == [1, 1, 1]
        assert len(engines.asked) == 1
        assert health.snapshot()["duckduckgo"].attempts == 1

    def test_caller_that_leaves_does_not_stop_a_shared_search(self, clock, engines):
        queue = pace()

        async def two():
            first, second = [await _soon(ask(queue)) for _ in range(2)]
            first.cancel()
            return await second

        assert len(clock.run(two())) == 1

    def test_search_that_everybody_left_is_not_joined(self, clock, engines):
        queue = pace()

        async def left_and_asked_again():
            first = await _soon(ask(queue))
            first.cancel()
            await asyncio.sleep(0)
            return await ask(queue)

        assert len(clock.run(left_and_asked_again())) == 1


class TestBotCheck:
    @staticmethod
    def _refuse(engine, query):
        return starsearch_scrape.SearchBlockedError(f"{engine} answered with a bot check (duckduckgo captcha)")

    def test_pause_grows_on_repeats_and_ends_with_a_success(self, clock, engines):
        queue, health = pace(), SearchEngineHealthRegistry(block_pause_seconds=300)
        pauses = []

        async def refused_again_and_again():
            for answer in (self._refuse, self._refuse, lambda *_: RESULT, self._refuse):
                engines.answer = answer
                await ask(queue, f"cats purr {len(pauses)}", health=health)
                pauses.append(round(health.paused_for("duckduckgo")))
                await asyncio.sleep(pauses[-1])

        clock.run(refused_again_and_again())
        assert pauses == [300, 600, 0, 300]

    def test_pause_has_a_longest(self, clock):
        health = SearchEngineHealthRegistry(block_pause_seconds=300)
        for _ in range(30):
            health.record_failure("bing", 1, "rate_limited")
        assert health.paused_for("bing") == 3600

    def test_searches_that_were_waiting_are_not_sent_after_it(self, clock, engines):
        queue, health, engines.answer = pace(), SearchEngineHealthRegistry(), self._refuse

        async def three():
            await asyncio.gather(*(ask(queue, f"cats purr {n}", health=health) for n in range(3)))

        clock.run(three())
        assert len(engines.asked) == 1

    def test_answer_in_memory_is_still_served(self, clock, engines):
        queue, health = pace(), SearchEngineHealthRegistry()

        async def known_then_refused():
            await ask(queue, "cats purr", health=health)
            engines.answer = self._refuse
            await ask(queue, "dogs bark", health=health)
            return await ask(queue, "cats purr", engine="auto", health=health)

        assert len(clock.run(known_then_refused())) == 1
        assert engines.queries == ["cats purr", "dogs bark"]

    def test_route_says_when_the_engine_can_be_asked_again(self, clock, engines, monkeypatch):
        monkeypatch.setattr("huginn.searcher.SEARCH_ENGINE_HEALTH", SearchEngineHealthRegistry())
        engines.answer = self._refuse
        reset_state()
        get_state().browser = object()
        request = SearchRequest(query="cats purr", search_options={"engine": "bing"})

        async def twice():
            await search_router._do_search(request)
            return await search_router._do_search(request)

        try:
            answer = clock.run(twice())
        finally:
            reset_state()
        assert (answer.error_code, answer.retry_after_seconds) == ("circuit_open", 300)


def test_research_takes_its_turn_at_bing(clock, monkeypatch):
    from huginn.models import ScrapeData
    from huginn.researcher import DeepResearcher

    monkeypatch.setattr(search_queue, "SEARCH_QUEUE", pace())
    starts = []

    class Pages:
        async def scrape(self, url, **_):
            starts.append(time.monotonic())
            return ScrapeData(markdown="https://cats.example/")

    researcher = DeepResearcher.__new__(DeepResearcher)
    researcher.scraper = Pages()

    async def two():
        await asyncio.gather(*(researcher._read_bing(f"https://www.bing.com/search?q={n}") for n in range(2)))

    clock.run(two())
    assert starts[1] - starts[0] >= 6


def test_only_the_last_answers_are_kept(clock, monkeypatch):
    monkeypatch.setattr(search_queue, "_MAX_KEPT", 2)
    queue = pace(gap_seconds=0)

    async def found():
        return RESULT

    async def three():
        for n in range(3):
            await queue.ask(Question("bing", str(n)), 5, found, wait_until=time.monotonic())

    clock.run(three())
    assert [queue.kept(Question("bing", str(n)), 5) is None for n in range(3)] == [True, False, False]


def test_empty_answer_is_not_kept(clock):
    queue = pace()

    async def nothing():
        return []

    clock.run(queue.ask(Question("bing", "cats"), 5, nothing, wait_until=time.monotonic()))
    assert queue.kept(Question("bing", "cats"), 5) is None


def test_turn_that_asked_nobody_needs_no_rest(clock):
    queue = pace()

    async def refused():
        raise EngineNotAskedError("left alone")

    with pytest.raises(EngineNotAskedError):
        clock.run(queue.ask(Question("bing", "cats"), 5, refused, wait_until=time.monotonic()))
    assert queue.shortest_wait("bing") == 0


class TestSettings:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("HUGINN_SEARCH_GAP_SECONDS")
        assert HuginnConfig().search == SearchConfig(6.0, 30.0, 300.0, 300.0)

    @pytest.mark.parametrize("value", ["-1", "nan", "inf", "soon"])
    def test_number_that_would_end_the_pauses_is_not_taken(self, monkeypatch, value):
        monkeypatch.setenv("HUGINN_SEARCH_GAP_SECONDS", value)
        assert HuginnConfig().search.gap_seconds == 6.0

    @pytest.mark.parametrize(("value", "seconds"), [("9", 9.0), ("-1", 6.0), (".nan", 6.0), ("soon", 6.0), ("[]", 6.0), ("true", 6.0)])
    def test_config_file_keeps_to_the_same_rule(self, monkeypatch, tmp_path, value, seconds):
        monkeypatch.delenv("HUGINN_SEARCH_GAP_SECONDS")
        file = tmp_path / "huginn.yaml"
        file.write_text(f"search:\n  gap_seconds: {value}\n")
        assert load_config(str(file)).search.gap_seconds == seconds

    def test_settings_reach_the_shared_queue(self, monkeypatch):
        monkeypatch.setattr(SEARCH_ENGINE_HEALTH, "block_pause_seconds", 300.0)
        configure_search(SearchConfig(gap_seconds=9, block_pause_seconds=700))
        assert search_queue.SEARCH_QUEUE.pace.gap_seconds == 9
        assert SEARCH_ENGINE_HEALTH.block_pause_seconds == 700
