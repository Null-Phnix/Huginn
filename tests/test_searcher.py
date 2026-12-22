"""
Tests for Huginn Searcher — Search engine configuration, result parsing.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from huginn import starsearch_scrape
from huginn.models import ScrapeData
from huginn.proxy import ProxyEndpoint, StaticProxyProvider
from huginn.routers import search as search_router
from huginn.searcher import (
    SearchEngineHealthRegistry,
    Searcher,
    fitting_share,
)


class TestSearchEngineConfig:
    """All three production engines are explicit StarSearch-rendered destinations."""

    def test_all_engines_have_url_and_parser(self):
        for name, config in starsearch_scrape.STARSEARCH_SEARCH_ENGINES.items():
            assert config["url"].startswith("https://")
            assert callable(config["parser"]), f"{name} missing parser"

    def test_engine_names(self):
        assert set(starsearch_scrape.STARSEARCH_SEARCH_ENGINES) == {"bing", "brave", "duckduckgo"}

    def test_engine_urls_contain_query_placeholder(self):
        for name, config in starsearch_scrape.STARSEARCH_SEARCH_ENGINES.items():
            assert "{query}" in config["url"], f"{name} URL missing {{query}} placeholder"

    def test_bing_url_format(self):
        url = starsearch_scrape.STARSEARCH_SEARCH_ENGINES["bing"]["url"].format(query="test+search")
        assert "bing.com" in url
        assert "test+search" in url

    def test_brave_url_format(self):
        url = starsearch_scrape.STARSEARCH_SEARCH_ENGINES["brave"]["url"].format(query="test+search")
        assert "search.brave.com" in url
        assert "test+search" in url

    def test_duckduckgo_url_format(self):
        url = starsearch_scrape.STARSEARCH_SEARCH_ENGINES["duckduckgo"]["url"].format(query="test+search")
        assert "html.duckduckgo.com" in url
        assert "test+search" in url


class TestSearcherInit:
    """Test Searcher initialization."""

    def test_default_fallback_chain(self):
        searcher = Searcher(browser=None)
        assert searcher.fallback_chain is True

    def test_custom_fallback_chain(self):
        searcher = Searcher(browser=None, fallback_chain=False)
        assert searcher.fallback_chain is False


class TestRenderedSerpParsing:
    def test_bing_wrapper_detection_requires_domain_boundary(self):
        assert starsearch_scrape._normalize_result_url(
            "https://evilbing.com/ck/a?u=unknown-wrapper",
            base_url="https://www.bing.com/search",
            decode_bing=True,
        ) == "https://evilbing.com/ck/a?u=unknown-wrapper"

    def test_bing_parser_decodes_wrapper_and_drops_unsafe_links(self):
        html = """
        <ol>
          <li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1aHR0cHM6Ly9leGFtcGxlLmNvbS9kb2Nz">Example docs</a></h2><div class="b_caption"><p>Useful docs.</p></div></li>
          <li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=unknown-wrapper">Tracking only</a></h2></li>
          <li class="b_algo"><h2><a href="javascript:alert(1)">Unsafe</a></h2></li>
        </ol>
        """
        assert starsearch_scrape._parse_bing_serp(html, 5) == [
            {"title": "Example docs", "link": "https://example.com/docs", "snippet": "Useful docs."}
        ]

    def test_brave_parser_uses_web_cards_and_absolute_destinations(self):
        html = """
        <main id="results">
          <div class="snippet generated" data-type="web">
            <div class="result-content">
              <a class="l1" href="https://prometheus.io/#home">
                <div class="title search-snippet-title">Prometheus monitoring</div>
              </a>
              <div class="generic-snippet"><div class="content">Open source monitoring.</div></div>
            </div>
          </div>
          <div class="snippet" data-type="news"><a class="l1" href="https://news.example/">News</a></div>
          <div class="snippet" data-type="web"><a class="l1" href="data:text/html,bad"><div class="title">Bad</div></a></div>
        </main>
        """
        assert starsearch_scrape._parse_brave_serp(html, 5) == [
            {
                "title": "Prometheus monitoring",
                "link": "https://prometheus.io/",
                "snippet": "Open source monitoring.",
            }
        ]

    def test_ddg_parser_unwraps_redirect_and_extracts_results(self):
        # Trimmed, grounded fixture captured from a live render of
        # https://html.duckduckgo.com/html/?q=quantum+entanglement
        html = """
        <div id="links" class="results">
          <div class="result results_links results_links_deep web-result ">
            <div class="links_main links_deep result__body">
              <h2 class="result__title">
                <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FQuantum_entanglement&amp;rut=75af6e0df54f5015d600e2575cfe153e1e47c983777d2a6fa0041bb47906a833">Quantum entanglement - Wikipedia</a>
              </h2>
              <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FQuantum_entanglement&amp;rut=75af6e0df54f5015d600e2575cfe153e1e47c983777d2a6fa0041bb47906a833">Quantum entanglement is the phenomenon in which the quantum state of each particle in a group cannot be described independently of the state of the others.</a>
            </div>
          </div>
          <div class="result results_links results_links_deep web-result ">
            <div class="links_main links_deep result__body">
              <h2 class="result__title">
                <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fscience.nasa.gov%2Fwhat%2Dis%2Dthe%2Dspooky%2Dscience%2Dof%2Dquantum%2Dentanglement%2F&amp;rut=5fbdc5a0b051cf5cd8062b3fea79ad85d1a4172db450af845fce9b8207f6366b">What is Quantum Entanglement? NASA Science</a>
              </h2>
              <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fscience.nasa.gov%2Fwhat%2Dis%2Dthe%2Dspooky%2Dscience%2Dof%2Dquantum%2Dentanglement%2F&amp;rut=5fbdc5a0b051cf5cd8062b3fea79ad85d1a4172db450af845fce9b8207f6366b">Learn how particles of the same origin are always connected, even if they are far apart, through the phenomenon of quantum entanglement.</a>
            </div>
          </div>
        </div>
        """
        assert starsearch_scrape._parse_ddg_serp(html, 5) == [
            {
                "title": "Quantum entanglement - Wikipedia",
                "link": "https://en.wikipedia.org/wiki/Quantum_entanglement",
                "snippet": (
                    "Quantum entanglement is the phenomenon in which the quantum "
                    "state of each particle in a group cannot be described "
                    "independently of the state of the others."
                ),
            },
            {
                "title": "What is Quantum Entanglement? NASA Science",
                "link": "https://science.nasa.gov/what-is-the-spooky-science-of-quantum-entanglement/",
                "snippet": (
                    "Learn how particles of the same origin are always connected, "
                    "even if they are far apart, through the phenomenon of quantum "
                    "entanglement."
                ),
            },
        ]

    def test_ddg_parser_skips_undecodable_links_and_dedupes(self):
        html = """
        <div id="links" class="results">
          <div class="result results_links results_links_deep web-result ">
            <div class="links_main links_deep result__body">
              <h2 class="result__title">
                <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&amp;rut=abc">Example docs</a>
              </h2>
              <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&amp;rut=abc">Useful docs.</a>
            </div>
          </div>
          <div class="result results_links results_links_deep web-result ">
            <div class="links_main links_deep result__body">
              <h2 class="result__title">
                <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&amp;rut=xyz">Duplicate docs</a>
              </h2>
            </div>
          </div>
          <div class="result results_links results_links_deep web-result ">
            <div class="links_main links_deep result__body">
              <h2 class="result__title">
                <a rel="nofollow" class="result__a" href="javascript:alert(1)">Unsafe</a>
              </h2>
            </div>
          </div>
          <div class="result results_links results_links_deep web-result ">
            <div class="links_main links_deep result__body">
              <h2 class="result__title">
                <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?rut=no-target">No uddg param</a>
              </h2>
            </div>
          </div>
        </div>
        """
        assert starsearch_scrape._parse_ddg_serp(html, 5) == [
            {"title": "Example docs", "link": "https://example.com/docs", "snippet": "Useful docs."}
        ]


class TestDecodeDdgUrl:
    def test_wrapped_href_decodes_to_real_target(self):
        href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&rut=abc123"
        assert starsearch_scrape._decode_ddg_url(href) == "https://example.com/docs"

    def test_bare_http_href_passes_through(self):
        assert starsearch_scrape._decode_ddg_url("https://example.com/docs") == "https://example.com/docs"

    def test_junk_href_returns_empty_string(self):
        assert starsearch_scrape._decode_ddg_url("javascript:alert(1)") == ""
        assert starsearch_scrape._decode_ddg_url("//duckduckgo.com/l/?rut=no-target") == ""

    def test_target_percent_octets_and_plus_are_not_double_decoded(self):
        # DDG double-encodes percent-octets in the target (%20 -> %2520). The
        # decoder must unquote exactly once, preserving the target's own
        # encoding, and must not apply form '+' -> space translation.
        href = (
            "//duckduckgo.com/l/?uddg="
            "https%3A%2F%2Fexample.com%2Fpath%2520with%2520space%3Fq%3Da+b&rut=x"
        )
        assert (
            starsearch_scrape._decode_ddg_url(href)
            == "https://example.com/path%20with%20space?q=a+b"
        )


class TestSearchEngineHealth:
    def test_score_reorders_after_failure(self):
        health = SearchEngineHealthRegistry(failure_threshold=2, cooldown_seconds=30)
        ordered, opened = health.select()
        assert ordered == ["duckduckgo", "bing"]
        assert opened == []

        health.record_failure("duckduckgo", 2000, "timeout")
        ordered, _ = health.select()
        assert ordered[0] == "bing"
        assert health.snapshot()["duckduckgo"].status == "degraded"

    def test_repeated_failures_open_circuit(self):
        health = SearchEngineHealthRegistry(failure_threshold=2, cooldown_seconds=30)
        health.record_failure("duckduckgo", 100, "timeout")
        health.record_failure("duckduckgo", 100, "timeout")
        ordered, opened = health.select()
        assert ordered == ["bing"]
        assert health.select(requested="brave") == (["brave"], [])
        assert opened == ["duckduckgo"]
        assert health.snapshot()["duckduckgo"].status == "open"


@pytest.mark.asyncio
async def test_search_falls_back_to_independent_rendered_engine(monkeypatch):
    calls = []

    async def fake_search(engine, query, limit, *, proxy=None, params=None, **_):
        calls.append((engine, query, limit, proxy))
        if engine == "duckduckgo":
            raise TimeoutError("DuckDuckGo navigation timeout")
        return [{"title": "Prometheus", "link": "https://prometheus.io/", "snippet": "Monitoring"}]

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    searcher = Searcher(
        browser=None,
        health_registry=SearchEngineHealthRegistry(),
    )
    results = await searcher.search("prometheus", limit=3, scrape_results=False)

    assert [call[0] for call in calls] == ["duckduckgo", "bing"]
    assert results[0].metadata["url"] == "https://prometheus.io/"
    assert results[0].metadata["engine"] == "bing"
    assert searcher.last_metadata.selected_engine == "bing"
    assert searcher.last_metadata.fallback_used is True
    assert [attempt.status for attempt in searcher.last_metadata.attempts] == ["error", "success"]


@pytest.mark.asyncio
async def test_explicit_engine_never_substitutes_destination(monkeypatch):
    calls = []

    async def fake_search(engine, query, limit, *, proxy=None, params=None, **_):
        calls.append(engine)
        return []

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    searcher = Searcher(browser=None, health_registry=SearchEngineHealthRegistry())
    results = await searcher.search("no hits", engine="brave", scrape_results=False)

    assert results == []
    assert calls == ["brave"]
    assert [attempt.engine for attempt in searcher.last_metadata.attempts] == ["brave"]


@pytest.mark.asyncio
async def test_configured_proxy_lease_reaches_serp_and_search_metadata(monkeypatch):
    endpoint = ProxyEndpoint.parse("http://account:secret@proxy.example:8080")
    provider = StaticProxyProvider([endpoint])
    lease = provider.acquire("search-proof")
    calls = []

    async def fake_search(engine, query, limit, *, proxy=None, params=None, **_):
        calls.append(proxy)
        return [
            {
                "title": "Prometheus",
                "link": "https://prometheus.io/",
                "snippet": "Monitoring",
                "_egress": {
                    "gateway_enforced": True,
                    "mode": "upstream",
                    "upstream_scheme": "http",
                    "upstream_identity": endpoint.starsearch_identity,
                    "resolution": "local_frozen",
                },
            }
        ]

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    searcher = Searcher(
        browser=None,
        health_registry=SearchEngineHealthRegistry(),
        proxy_provider=provider,
        proxy_lease=lease,
    )

    results = await searcher.search("prometheus", limit=1, scrape_results=False)

    assert calls == [endpoint.as_browser_proxy()]
    assert results[0].metadata["egress"]["gateway_enforced"] is True
    assert results[0].metadata["egress"]["upstream_identity"] == endpoint.starsearch_identity
    assert results[0].metadata["egress"]["provider"] == {
        "mode": "static",
        "proxied": True,
        "endpoint": endpoint.label,
    }
    assert provider.status()["endpoints"][0]["successes"] == 1


@pytest.mark.asyncio
async def test_search_proxy_failure_never_retries_direct(monkeypatch):
    endpoint = ProxyEndpoint.parse("socks5://account:secret@proxy.example:1080")
    provider = StaticProxyProvider([endpoint], failure_threshold=1, cooldown_seconds=60)
    lease = provider.acquire("search-proof")
    calls = []

    async def fail(engine, query, limit, *, proxy=None, params=None, **_):
        calls.append((engine, proxy))
        raise ConnectionError("ERR_PROXY_CONNECTION_FAILED")

    monkeypatch.setattr(starsearch_scrape, "search_web", fail)
    searcher = Searcher(
        browser=None,
        health_registry=SearchEngineHealthRegistry(),
        proxy_provider=provider,
        proxy_lease=lease,
    )

    assert await searcher.search("prometheus", scrape_results=False) == []
    assert [name for name, _ in calls] == ["duckduckgo", "bing"]
    assert all(proxy == endpoint.as_browser_proxy() for _, proxy in calls)
    assert provider.status()["endpoints"][0]["healthy"] is False


@pytest.mark.asyncio
async def test_result_scrapes_reuse_the_same_proxy_lease(monkeypatch):
    endpoint = ProxyEndpoint.parse("https://account:secret@proxy.example:8443")
    provider = StaticProxyProvider([endpoint])
    lease = provider.acquire("search-proof")

    async def fake_search(engine, query, limit, *, proxy=None, params=None, **_):
        return [
            {
                "title": "Example",
                "link": "https://example.com/",
                "snippet": "Example",
                "_egress": {
                    "gateway_enforced": True,
                    "mode": "upstream",
                    "upstream_scheme": "https",
                    "upstream_identity": endpoint.starsearch_identity,
                    "resolution": "local_frozen",
                },
            }
        ]

    scrape_calls = []

    async def fake_scrape(**kwargs):
        scrape_calls.append(kwargs)
        from huginn.models import ScrapeData

        return ScrapeData(
            markdown="# Example",
            metadata={
                "egress": {
                    "gateway_enforced": True,
                    "mode": "upstream",
                    "upstream_scheme": "https",
                    "upstream_identity": endpoint.starsearch_identity,
                    "resolution": "local_frozen",
                }
            },
        )

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    searcher = Searcher(
        browser=None,
        health_registry=SearchEngineHealthRegistry(),
        proxy_provider=provider,
        proxy_lease=lease,
    )
    monkeypatch.setattr(searcher.scraper, "scrape", fake_scrape)

    results = await searcher.search("example", limit=1, scrape_results=True)

    assert scrape_calls[0]["proxy"] == endpoint.as_browser_proxy()
    assert results[0].metadata["egress"]["provider"]["endpoint"] == endpoint.label


@pytest.mark.asyncio
async def test_search_route_returns_selection_metadata(monkeypatch):
    from huginn.models import SearchMetadata, SearchOptions, SearchRequest, SearchResultItem
    from huginn.routers import search as search_router
    from huginn.state import get_state, reset_state

    captured = {}

    class FakeSearcher:
        def __init__(self, browser, fallback_chain=True, **kwargs):
            self.last_metadata = SearchMetadata(selected_engine="brave")

        async def search(self, **kwargs):
            captured.update(kwargs)
            return [SearchResultItem(metadata={"url": "https://example.com", "engine": "brave"})]

    reset_state()
    get_state().browser = object()
    monkeypatch.setattr(search_router, "Searcher", FakeSearcher)
    try:
        response = await search_router._do_search(
            SearchRequest(
                query="example",
                search_options=SearchOptions(engine="brave"),
                scrape_results=False,
            )
        )
    finally:
        reset_state()

    assert response.success is True
    assert response.metadata.selected_engine == "brave"
    assert captured["engine"] == "brave"


@pytest.mark.asyncio
async def test_search_route_returns_structured_engine_failure(monkeypatch):
    from huginn.models import SearchEngineAttempt, SearchEngineError, SearchMetadata, SearchRequest
    from huginn.routers import search as search_router
    from huginn.state import get_state, reset_state

    class FakeSearcher:
        def __init__(self, browser, fallback_chain=True, **kwargs):
            self.last_metadata = SearchMetadata(
                attempts=[
                    SearchEngineAttempt(
                        engine="bing",
                        status="error",
                        error=SearchEngineError(code="timeout", message="timed out"),
                    ),
                    SearchEngineAttempt(
                        engine="brave",
                        status="empty",
                        error=SearchEngineError(code="empty_results", message="empty"),
                    ),
                ]
            )

        async def search(self, **kwargs):
            return []

    reset_state()
    get_state().browser = object()
    monkeypatch.setattr(search_router, "Searcher", FakeSearcher)
    try:
        response = await search_router._do_search(SearchRequest(query="example"))
    finally:
        reset_state()

    assert response.success is False
    assert response.error_code == "search_engines_unavailable"
    assert [attempt.error.code for attempt in response.metadata.attempts] == [
        "timeout",
        "empty_results",
    ]


@pytest.mark.asyncio
async def test_search_route_fails_closed_when_proxy_inventory_is_exhausted():
    from huginn.models import SearchRequest
    from huginn.routers import search as search_router
    from huginn.state import get_state, reset_state

    endpoint = ProxyEndpoint.parse("http://account:secret@proxy.example:8080")
    provider = StaticProxyProvider([endpoint], failure_threshold=1, cooldown_seconds=60)
    provider.report_failure(endpoint, "proxy authentication failed")
    reset_state()
    get_state().browser = object()
    get_state().proxy_provider = provider
    try:
        response = await search_router._do_search(SearchRequest(query="example"))
    finally:
        reset_state()

    assert response.success is False
    assert response.error_code == "proxy_unavailable"
    assert "cooling down" in response.error


QUESTION = "Does melatonin improve sleep onset latency in adults"
JUNK = [{"title": "DOES definition", "link": "https://dictionary.example/does", "snippet": "Does is a verb."}] * 5
GOOD = [{"title": "Melatonin and sleep onset", "link": "https://journal.example/1", "snippet": "Adults slept."}]

GOOD_PAGE = (
    '<li class="b_algo"><h2><a href="https://journal.example/1">Melatonin and sleep onset</a></h2>'
    "<p>Adults slept.</p></li>"
)


JAPANESE = [{"title": "東京タワーの観光ガイド", "link": "https://tokyo.example/", "snippet": "展望台の案内"}]


class TestResultsFit:
    @pytest.mark.parametrize(
        ("query", "results", "share"),
        [
            (QUESTION, GOOD, 1),
            (QUESTION, JUNK, 0),
            (QUESTION, GOOD * 5 + JUNK, 0.5),
            ("prometheus", JUNK, 0),
            ("melatonin", GOOD, 1),
            ("東京タワー観光", JUNK, 0),
            ("東京タワー観光", JAPANESE, 1),
            ("東京タワー 観光 python", JAPANESE, 1),
            ("猫", JAPANESE, 0),
            ("แมว", [{"title": "ทำไมแมวถึงร้อง", "link": "", "snippet": None}], 1),
            ("Москва", JUNK, 0),
            ("what is the", JUNK, 1),
        ],
    )
    def test_results_must_share_the_question_words(self, query, results, share):
        assert fitting_share(query, results) == share

    def test_one_shared_word_is_not_enough(self):
        python = [{"title": "Python (snake)", "link": "https://wiki.example/Python", "snippet": "A genus."}]
        assert fitting_share("python timeout", python) == 0


async def _search(monkeypatch, answers, query=None, **kwargs):
    async def fake_search(engine, query, limit, *, proxy=None, params=None, **_):
        return answers[engine]

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    searcher = Searcher(browser=None, health_registry=SearchEngineHealthRegistry())
    return searcher, await searcher.search(query or QUESTION, scrape_results=False, **kwargs)


MIXED = [
    {"title": "Dictionary", "link": "https://a.example/none", "snippet": "A list of verbs."},
    {"title": "Sleep", "link": "https://a.example/partial", "snippet": "Beds."},
    {"title": "Melatonin and sleep onset", "link": "https://a.example/full", "snippet": "Adults slept."},
    {"title": "Improving sleep latency", "link": "https://a.example/full-2", "snippet": "Melatonin."},
]


async def test_results_that_fit_come_first(monkeypatch):
    _, results = await _search(monkeypatch, {"duckduckgo": MIXED})
    assert [(r.metadata["url"][18:], r.metadata["fit"]) for r in results] == [
        ("full", "full"), ("full-2", "full"), ("partial", "partial"), ("none", "none"),
    ]
    _, two = await _search(monkeypatch, {"duckduckgo": MIXED}, limit=2)
    assert [r.metadata["fit"] for r in two] == ["full", "full"]


async def test_page_that_shares_no_word_is_listed_and_not_read(monkeypatch):
    read = []

    async def scrape(url, **_):
        read.append(url[18:])
        return ScrapeData(markdown="Text", metadata={"status_code": 200})

    async def fake_search(*_, **__):
        return MIXED

    monkeypatch.setattr(starsearch_scrape, "search_web", fake_search)
    searcher = Searcher(browser=None, health_registry=SearchEngineHealthRegistry())
    searcher.scraper = MagicMock(scrape=scrape)
    results = await searcher.search(QUESTION)
    assert read == ["full", "full-2", "partial"]
    assert [bool(r.markdown) for r in results] == [True, True, True, False]
    assert results[-1].metadata["snippet"] == "A list of verbs."


def test_forms_of_a_word_are_one_word():
    sinking = [{"title": "Sinking of the Titanic", "link": "https://a.example/", "snippet": ""}]
    assert fitting_share("On what date did the Titanic sink?", sinking) == 1


async def test_engine_without_the_one_word_asked_for_is_passed_over(monkeypatch):
    searcher, results = await _search(monkeypatch, {"duckduckgo": JUNK, "bing": GOOD}, query="melatonin")
    assert results[0].metadata["engine"] == "bing"


async def test_engine_that_answers_another_question_is_passed_over(monkeypatch):
    searcher, results = await _search(monkeypatch, {"duckduckgo": JUNK, "bing": GOOD})
    assert results[0].metadata["engine"] == "bing"
    assert searcher.last_metadata.attempts[0].error.code == "irrelevant_results"
    assert searcher.last_metadata.engines["duckduckgo"].consecutive_failures == 1
    assert searcher.last_metadata.low_relevance is False


@pytest.mark.parametrize(("good", "low"), [(1, True), (2, True), (3, False)])
async def test_three_fitting_results_in_ten_are_enough(monkeypatch, good, low):
    answers = {"duckduckgo": GOOD * good + JUNK[:1] * (10 - good), "bing": []}
    searcher, _ = await _search(monkeypatch, answers)
    assert searcher.last_metadata.low_relevance is low


@pytest.mark.parametrize("better", ["bing", "duckduckgo"])
async def test_best_of_the_poor_results_is_kept(monkeypatch, better):
    answers = {"duckduckgo": JUNK, "bing": JUNK, better: GOOD * 2 + JUNK}
    searcher, results = await _search(monkeypatch, answers)
    assert results[0].metadata["engine"] == better
    assert searcher.last_metadata.low_relevance is True


async def test_poor_results_are_marked_when_there_is_nothing_better(monkeypatch):
    searcher, results = await _search(monkeypatch, {"duckduckgo": JUNK, "bing": JUNK})
    assert results[0].metadata["engine"] == "duckduckgo"
    assert searcher.last_metadata.selected_engine == "duckduckgo"
    assert searcher.last_metadata.low_relevance is True


async def test_bot_check_of_an_engine_is_named_and_not_asked_again(monkeypatch):
    asked = []

    async def fetch(addr, url, **_):
        asked.append(url)
        page = GOOD_PAGE if "bing" in url else "<body>Unfortunately, bots use DuckDuckGo too.</body>"
        return page, None, {}

    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch)
    searcher = Searcher(browser=None, health_registry=SearchEngineHealthRegistry())
    results = await searcher.search(QUESTION, scrape_results=False)
    assert results[0].metadata["engine"] == "bing"
    assert searcher.last_metadata.attempts[0].error.code == "captcha_detected"
    assert len([url for url in asked if "duckduckgo" in url]) == 1


async def test_page_with_no_results_is_still_only_empty(monkeypatch):
    async def fetch(addr, url, **_):
        return "<body>No results found for your words.</body>", None, {}

    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch)
    searcher = Searcher(browser=None, health_registry=SearchEngineHealthRegistry())
    await searcher.search(QUESTION, scrape_results=False)
    assert searcher.last_metadata.attempts[0].error.code == "empty_results"


NOTHING = '<body><ol id="b_results"><li class="b_no"><h1>There are no results for <strong>x</strong></h1></li></ol></body>'
UNREADABLE = "<body><h1>Search</h1><p>A new design, where pages with no results look another way.</p></body>"


@pytest.fixture
def search_pages(monkeypatch):
    """A search in which each engine shows the page given for it. All of them share one health record."""
    health = SearchEngineHealthRegistry()
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")

    async def run(query, engine="auto", **pages):
        async def fetch(addr, url, **_):
            return pages["bing" if "bing.com" in url else "duckduckgo"], None, {}

        monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch)
        searcher = Searcher(browser=None, health_registry=health)
        await searcher.search(query, scrape_results=False, engine=engine)
        return searcher.last_metadata

    run.health = health
    return run


@pytest.mark.parametrize("page", [NOTHING, GOOD_PAGE], ids=["no results", "results that do not fit"])
async def test_answers_without_use_pause_no_engine_for_the_next_caller(search_pages, page):
    for query in ("zzqx one", "zzqx two", "zzqx three"):
        metadata = await search_pages(query, bing=page, duckduckgo=NOTHING)
        assert [attempt.status for attempt in metadata.attempts] == ["empty", "empty" if page is NOTHING else "error"]
    assert {engine.consecutive_failures for engine in metadata.engines.values()} == {0}
    assert metadata.engines["bing"].attempts == 3


async def test_page_that_does_not_say_there_are_no_results_counts_against_the_engine(search_pages):
    for query in ("zzqx one", "zzqx two"):
        metadata = await search_pages(query, bing=UNREADABLE, duckduckgo=NOTHING)
    assert metadata.attempts[1].error.code == "upstream_error"
    assert metadata.engines["bing"].status == "open"
    assert metadata.engines["duckduckgo"].status == "healthy"


FOUND = {
    "bing": '<ol id="b_results"><li class="b_algo"><h2><a href="https://journal.example/1">Melatonin and sleep onset</a></h2></li></ol>',
    "duckduckgo": '<div class="result results_links web-result"><a class="result__a" href="https://journal.example/1">'
    "Melatonin and sleep onset</a></div>",
}
UNRELATED = {name: page.replace("Melatonin and sleep onset", "Cheap flights to Rome") for name, page in FOUND.items()}


@pytest.mark.parametrize(("poor", "good"), [("bing", "duckduckgo"), ("duckduckgo", "bing")])
@pytest.mark.parametrize("code", ["empty_results", "irrelevant_results"])
async def test_engine_with_a_poor_answer_where_another_one_fits_is_blamed(search_pages, poor, good, code):
    search_pages.health.record_failure(good, 0, "timeout")  # So the other one goes first.
    pages = {poor: NOTHING if code == "empty_results" else UNRELATED[poor], good: FOUND[good]}
    # Two callers with one question share the search, and it is still one poor answer.
    metadata, _ = await asyncio.gather(*(search_pages("melatonin sleep", **pages) for _ in range(2)))
    assert [attempt.engine for attempt in metadata.attempts] == [poor, good]
    blamed = search_pages.health.snapshot()[poor]
    assert (blamed.attempts, blamed.consecutive_failures, blamed.last_error_code) == (1, 1, code)
    metadata = await search_pages("melatonin onset", **pages)
    assert [attempt.engine for attempt in metadata.attempts] == [good]


def test_broken_address_does_not_lose_the_other_results():
    card = '<div class="snippet" data-type="web"><a class="l1" href="{}"><div class="title">T</div></a></div>'
    html = card.format("https://[broken") + card.format("https://example.com/a")
    assert [r["link"] for r in starsearch_scrape._parse_brave_serp(html, 5)] == ["https://example.com/a"]


async def test_brave_that_hides_every_link_says_so_and_keeps_its_health(monkeypatch):
    card = '<div class="snippet" data-type="web"><a class="l1" href="/go/v1#x{}"><div class="title">T</div></a></div>'
    asked = []

    async def fetch(addr, url, **_):
        asked.append(url)
        return card.format(1) + card.format(2), None, {}

    health = SearchEngineHealthRegistry(failure_threshold=1)
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch)
    searcher = Searcher(browser=None, health_registry=health)
    assert await searcher.search(QUESTION, engine="brave") == []
    answer = search_router._nothing_found(searcher.last_metadata)
    assert (answer.success, answer.error_code, answer.error[:12]) == (False, "links_hidden", "Links hidden")
    assert len(asked) == 1  # No hidden link is followed.
    assert health.snapshot()["brave"].status == "untried"


def test_brave_result_hidden_behind_its_redirect_is_dropped():
    card = '<div class="snippet" data-type="web"><a class="l1" href="{}"><div class="title">T</div></a></div>'
    html = card.format("/go/v1#token") + card.format("https://example.com/a")
    assert [r["link"] for r in starsearch_scrape._parse_brave_serp(html, 5)] == ["https://example.com/a"]


@pytest.mark.parametrize(
    ("html", "status", "code", "asked"),
    [
        ("<body>Service unavailable</body>", 503, "upstream_error", 1),
        ("<body>Slow down</body>", 429, "rate_limited", 1),
        ("<body></body>", 200, "upstream_error", 1),
        ("", 200, "upstream_error", 1),
        (GOOD_PAGE, 500, "upstream_error", 1),
        (GOOD_PAGE + "Unfortunately, bots use DuckDuckGo too.", 200, "captcha_detected", 1),
        (RuntimeError("get_content failed"), 429, "rate_limited", 1),
        (RuntimeError("get_content failed"), 200, "upstream_error", 1),
        (RuntimeError("no session"), None, "upstream_error", 3),
    ],
)
async def test_failed_page_of_an_engine_is_no_empty_search(monkeypatch, html, status, code, asked):
    calls = []

    async def fetch(addr, url, *, navigation, **_):
        calls.append(url)
        if status:  # Without one the engine was never contacted, so trying again asks nobody twice.
            navigation.update(status=status, asked=True)
        if isinstance(html, Exception):
            raise html
        return html, None, {}

    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    monkeypatch.setattr(starsearch_scrape, "_fetch_page", fetch)
    monkeypatch.setattr(starsearch_scrape.asyncio, "sleep", AsyncMock())
    searcher = Searcher(browser=None, health_registry=SearchEngineHealthRegistry())
    await searcher.search(QUESTION, engine="bing", scrape_results=False)
    assert searcher.last_metadata.attempts[0].error.code == code
    assert len(calls) == asked


async def test_unrelated_results_for_a_japanese_question_are_passed_over(monkeypatch):
    searcher, results = await _search(monkeypatch, {"duckduckgo": JUNK, "bing": JAPANESE}, query="東京タワー観光")
    assert results[0].metadata["engine"] == "bing"
    assert searcher.last_metadata.low_relevance is False


@pytest.mark.parametrize("broken", [{"title": ["unexpected"], "link": "https://a.example/"}, {"title": "x", "link": 0}, "text"])
async def test_malformed_result_does_not_stop_the_search(monkeypatch, broken):
    searcher, results = await _search(monkeypatch, {"duckduckgo": [broken], "bing": GOOD})
    assert results[0].metadata["engine"] == "bing"
    assert searcher.last_metadata.attempts[0].error.code == "upstream_error"
    assert searcher.last_metadata.engines["duckduckgo"].consecutive_failures == 1
