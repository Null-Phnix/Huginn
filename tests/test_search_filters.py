"""Country, language and time range reach the engine, or the answer says they did not."""

from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from huginn import search_filters, starsearch_scrape
from huginn.models import SearchOptions, SearchRequest
from huginn.routers import search as search_router
from huginn.search_filters import SearchFilters, filters_for
from huginn.searcher import SearchEngineHealthRegistry, Searcher
from huginn.state import get_state, reset_state

RESULT = [{"title": "Cats", "link": "https://cats.example/", "snippet": ""}]


def ignored(plan):
    return [item.name for item in plan.ignored]


class TestDuckDuckGo:
    @pytest.mark.parametrize(
        ("country", "language", "region", "left_out"),
        [
            ("de", None, "de-de", []),
            ("DE", "de-DE", "de-de", []),
            ("GB", None, "uk-en", []),
            ("uk", "en", "uk-en", []),
            ("ca", "fr", "ca-fr", []),
            ("ca", None, "ca-en", []),
            ("jp", "ja", "jp-jp", []),
            ("de", "en", "de-de", ["language"]),
            (None, "de", None, ["language"]),
            ("zz", "de", None, ["country", "language"]),
            ("", "", None, []),
        ],
    )
    def test_region(self, country, language, region, left_out):
        plan = filters_for("duckduckgo", SearchFilters(country=country, language=language))
        assert plan.params.get("kl") == region
        assert ignored(plan) == left_out
        assert sorted(plan.applied + left_out) == sorted(
            name for name, value in (("country", country), ("language", language)) if value
        )

    @pytest.mark.parametrize(
        ("asked", "sent"),
        [
            ("d", "d"), ("qdr:w", "w"), ("Month", "m"), ("qdr:y", "y"),
            ("2026-01-01..2026-01-31", "2026-01-01..2026-01-31"),
            ("cdr:1,cd_min:1/2/2026,cd_max:12/31/2026", "2026-01-02..2026-12-31"),
            ("qdr:h", None), ("soon", None), ("2026-02-30..2026-03-01", None),
            ("2026-03-01..2026-01-01", None), ("qdr:month", None), ("qdr:w,sbd:1", None),
        ],
    )
    def test_time_range(self, asked, sent):
        plan = filters_for("duckduckgo", SearchFilters(time_range=asked))
        assert plan.params.get("df") == sent
        assert (plan.applied, ignored(plan)) == ((["time_range"], []) if sent else ([], ["time_range"]))


class TestOtherEngines:
    @pytest.mark.parametrize(
        ("asked", "code"),
        [("day", "ez1"), ("week", "ez2"), ("month", "ez3"), ("year", "ez5_20439_20804")],
    )
    def test_bing_gets_the_value_of_its_own_links(self, monkeypatch, asked, code):
        monkeypatch.setattr(search_filters.time, "time", lambda: 20804 * 86_400 + 5)
        plan = filters_for("bing", SearchFilters(time_range=asked))
        assert plan.params == {"filters": f'ex1:"{code}"', "FORM": "000017"}
        assert plan.applied == ["time_range"]

    def test_bing_cannot_keep_to_dates_or_places(self):
        plan = filters_for("bing", SearchFilters("de", "de", "2020-01-01..2020-12-31"))
        assert plan.params == {}
        assert ignored(plan) == ["country", "language", "time_range"]
        assert "fixed range" in plan.ignored[-1].reason

    def test_brave_is_given_nothing(self):
        plan = filters_for("brave", SearchFilters("de", "de", "day"))
        assert plan.params == {}
        assert ignored(plan) == ["country", "language", "time_range"]


@pytest.fixture
def search(monkeypatch):
    asked = []

    async def fake_search(engine, query, limit, *, proxy=None, params=None):
        asked.append((engine, params))
        return [] if engine in search_for.down else RESULT

    async def search_for(**kwargs):
        searcher = Searcher(
            browser=None,
            health_registry=search_for.health,
            fallback_chain=kwargs.pop("fallback_chain", True),
        )
        await searcher.search("cats", scrape_results=False, **kwargs)
        return searcher.last_metadata

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    search_for.asked, search_for.down = asked, set()
    search_for.health = SearchEngineHealthRegistry()
    return search_for


class TestSearcher:
    async def test_answer_names_what_was_applied(self, search):
        metadata = await search(country="de", language="en", tbs="qdr:w")
        assert search.asked == [("duckduckgo", {"kl": "de-de", "df": "w"})]
        assert metadata.applied_filters == ["country", "time_range"]
        assert [(i.name, i.value) for i in metadata.ignored_filters] == [("language", "en")]

    async def test_engine_that_steps_in_speaks_for_itself(self, search):
        search.down = {"duckduckgo"}
        metadata = await search(country="de", tbs="day")
        assert metadata.selected_engine == "bing"
        assert metadata.applied_filters == ["time_range"]
        assert [i.name for i in metadata.ignored_filters] == ["country"]

    @pytest.mark.parametrize(("options", "first"), [({}, "brave"), ({"tbs": "day"}, "duckduckgo")])
    async def test_engine_that_can_filter_goes_before_a_healthier_one(self, search, options, first):
        search.health._states["duckduckgo"].success_ema = 0.5
        search.health._states["bing"].success_ema = 0.4
        metadata = await search(fallback_chain=False, **options)
        assert metadata.selected_engine == first

    async def test_named_engine_that_finds_nothing_still_says_what_it_left_out(self, search):
        search.down = {"brave"}
        metadata = await search(engine="brave", tbs="week")
        assert metadata.selected_engine is None
        assert [i.name for i in metadata.ignored_filters] == ["time_range"]

    async def test_each_attempt_lists_what_its_engine_left_out(self, search):
        search.down = {"duckduckgo", "bing", "brave"}
        metadata = await search(country="de", tbs="day")
        assert {a.engine: [i.name for i in a.ignored_filters] for a in metadata.attempts} == {
            "duckduckgo": [], "bing": ["country"], "brave": ["country", "time_range"],
        }
        assert (metadata.applied_filters, metadata.ignored_filters) == ([], [])

    async def test_search_without_filters_says_nothing_of_them(self, search):
        metadata = await search()
        assert (metadata.applied_filters, metadata.ignored_filters) == ([], [])

    async def test_request_options_reach_the_engine_and_the_answer(self, search):
        reset_state()
        get_state().browser = MagicMock()
        options = SearchOptions(country="fr", language="fr", tbs="month")
        try:
            response = await search_router._do_search(
                SearchRequest(query="cats", scrape_results=False, search_options=options)
            )
        finally:
            reset_state()
        assert search.asked[0][1] == {"kl": "fr-fr", "df": "m"}
        assert response.metadata.applied_filters == ["country", "language", "time_range"]


async def test_options_are_added_to_the_address(monkeypatch):
    seen = []

    async def fetch(addr, url, **_):
        seen.append(url)
        return '<li class="b_algo"><h2><a href="https://a.example/">A</a></h2></li>', None, {}

    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch)
    await starsearch_scrape.search_web("bing", "a & b", params={"filters": 'ex1:"ez1"', "FORM": "000017"})
    assert parse_qs(urlsplit(seen[0]).query) == {"q": ["a & b"], "filters": ['ex1:"ez1"'], "FORM": ["000017"]}
