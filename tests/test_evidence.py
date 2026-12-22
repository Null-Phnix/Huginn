"""Evidence is quoted from pages that were read, and every unread page is named."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from huginn import evidence as evidence_module
from huginn import official, scraper
from huginn.api import create_app
from huginn.evidence import Candidate, gather, spread_over_sites
from huginn.models import (
    ScrapeData,
    ScrapeResponse,
    SearchMetadata,
    SearchResponse,
    SearchResultItem,
)
from huginn.official import Found, Hit, NothingToSearchError, OfficialSourceError
from huginn.routers import evidence as evidence_router
from huginn.routers.scrape import _do_scrape, _page_response
from huginn.starsearch_scrape import StarSearchTimeoutError
from huginn.state import get_state
from huginn.utils import UnreadablePageError
from tests.stand_in_site import browser


def page(url, text="Cats purr."):
    reading = {"passages": [{"start_char": 0, "end_char": 10, "heading": "Cats"}]}
    return ScrapeResponse(
        success=True, data=ScrapeData(markdown=text, metadata={"url": url, "title": "Cats", "reading": reading})
    )


def reader(**answers):
    """A fetch that reads every page, except where *answers* says otherwise."""
    opened = []

    async def fetch(url):
        opened.append(url)
        answer = answers.get(url.rsplit("/", 1)[-1], page(url))
        if isinstance(answer, Exception):
            raise answer
        return answer

    fetch.opened = opened
    return fetch


def urls(*names):
    return [Candidate(f"https://{name}.example/{name}") for name in names]


class TestSpread:
    def test_a_site_is_listed_at_most_twice(self):
        found = [Candidate(f"https://{host}x.example/{n}") for n, host in enumerate(["", "www.", "", ""])]
        assert [c.url[-1] for c in spread_over_sites(found)] == ["0", "1"]

    def test_repeated_address_is_listed_once(self):
        assert len(spread_over_sites(urls("a", "a"))) == 1

    def test_broken_address_does_not_lose_the_others(self):
        found = [Candidate("https://[invalid"), *urls("a")]
        assert [c.url for c in spread_over_sites(found)] == ["https://[invalid", "https://a.example/a"]


class TestGather:
    @pytest.mark.parametrize(("version", "given"), [("abc", "abc"), ("", None), ("  ", None), (5, None)])
    async def test_version_nobody_can_send_back_is_left_out(self, version, given):
        answer = page("https://a.example/a")
        answer.data.metadata["reading"]["page_version"] = version
        sources, _ = await gather(urls("a", "b"), reader(a=answer), 2)
        assert [s.page_version for s in sources] == [given, None]

    @pytest.mark.parametrize("reading", [{"passages": None}, ["not", "a", "mapping"], {"passages": "text"}])
    async def test_malformed_page_does_not_lose_the_others(self, reading):
        broken = page("https://a.example/a")
        broken.data.metadata["reading"] = reading
        sources, skipped = await gather(urls("a", "b"), reader(a=broken), 2)
        assert [s.url[8] for s in sources] == ["b"]
        assert skipped[0].url == "https://a.example/a"

    async def test_failed_page_is_named_and_replaced(self):
        fetch = reader(b=ScrapeResponse(success=False, error="HTTP 403"), c=RuntimeError("boom"))
        sources, skipped = await gather(urls("a", "b", "c", "d", "e"), fetch, 3)
        assert [s.url[8] for s in sources] == ["a", "d", "e"]
        assert [(s.url[8], s.reason) for s in skipped] == [("b", "HTTP 403"), ("c", "RuntimeError")]

    async def test_password_in_an_address_is_not_repeated(self):
        async def fetch(url):
            raise RuntimeError(f"no {url}")

        _, skipped = await gather([Candidate("https://alice:Secret@a.example/")], fetch, 1)
        assert (skipped[0].url, skipped[0].reason) == ("https://a.example/", "RuntimeError")

    async def test_spare_pages_are_not_opened(self):
        fetch = reader()
        await gather(urls("a", "b", "c", "d"), fetch, 2)
        assert len(fetch.opened) == 2

    async def test_failed_page_is_replaced_while_another_still_loads(self):
        third_opened = asyncio.Event()

        async def fetch(url):
            if url[8] == "a":
                await third_opened.wait()
            if url[8] == "b":
                return ScrapeResponse(success=False, error="HTTP 403")
            third_opened.set()
            return page(url)

        sources, _ = await asyncio.wait_for(gather(urls("a", "b", "c"), fetch, 2), 5)
        assert [s.url[8] for s in sources] == ["a", "c"]

    async def test_slow_page_gives_way_and_still_loads_to_the_end(self, monkeypatch):
        monkeypatch.setattr(evidence_module, "SLOW_AFTER", 0.01)
        let_go, loaded = asyncio.Event(), asyncio.Event()

        async def fetch(url):
            if url[8] == "a":
                await let_go.wait()
                loaded.set()
            return page(url)

        sources, skipped = await asyncio.wait_for(gather(urls("a", "b", "c"), fetch, 2), 5)
        assert [s.url[8] for s in sources] == ["b", "c"]
        assert [(s.url[8], "still loading" in s.reason) for s in skipped] == [("a", True)]
        let_go.set()
        await asyncio.wait_for(loaded.wait(), 5)

    async def test_slow_page_is_waited_for_when_nothing_can_replace_it(self, monkeypatch):
        monkeypatch.setattr(evidence_module, "SLOW_AFTER", 0.01)

        async def fetch(url):
            if url[8] == "a":
                await asyncio.sleep(0.05)
            return page(url)

        sources, skipped = await gather(urls("a", "b"), fetch, 2)
        assert ([s.url[8] for s in sources], skipped) == (["a", "b"], [])

    async def test_caller_that_leaves_stops_the_pages(self):
        opened, stopped = asyncio.Event(), asyncio.Event()

        async def fetch(url):
            opened.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        asking = asyncio.create_task(gather(urls("a"), fetch, 1))
        await opened.wait()
        asking.cancel()
        await asyncio.wait_for(stopped.wait(), 5)

    @pytest.mark.parametrize("text", ["", "  \n", None])
    async def test_page_without_a_fitting_passage_is_replaced(self, text):
        sources, skipped = await gather(urls("a", "b"), reader(a=page("https://a.example/a", text)), 1)
        assert [s.url[8] for s in sources] == ["b"]
        assert "No passage" in skipped[0].reason

    async def test_two_addresses_of_one_page_are_one_source(self):
        same = "https://real.example/page"
        fetch = reader(a=page(same), b=page(f"{same}#part"))
        sources, skipped = await gather(urls("a", "b", "c"), fetch, 2, per_site=2)
        assert [s.url for s in sources] == [same, "https://c.example/c"]
        assert skipped[0].url == "https://b.example/b"
        assert "already a source" in skipped[0].reason

    async def test_password_in_a_repeated_address_is_not_repeated(self):
        found = [*urls("a"), Candidate("https://alice:Secret@b.example/b"), *urls("c")]
        _, skipped = await gather(found, reader(b=page("https://a.example/a")), 2, per_site=2)
        assert [s.url for s in skipped] == ["https://b.example/b"]

    async def test_page_read_after_enough_others_is_named(self, monkeypatch):
        """The stand-in for a slow page is ready in the same moment as that page."""
        monkeypatch.setattr(evidence_module, "SLOW_AFTER", 0.01)
        stand_in_opened = asyncio.Event()

        async def fetch(url):
            if url[8] == "b":
                stand_in_opened.set()
            await stand_in_opened.wait()
            return page(url)

        sources, skipped = await asyncio.wait_for(gather(urls("a", "b"), fetch, 1), 5)
        assert [s.url[8] for s in sources] == ["a"]
        assert [(s.url[8], s.reason) for s in skipped] == [("b", "Enough other pages had already been read")]

    async def test_redirects_do_not_get_around_the_limit_for_a_site(self):
        fetch = reader(**{name: page(f"https://www.one.example/{name}") for name in "abc"})
        sources, skipped = await gather(urls("a", "b", "c", "d"), fetch, 3, per_site=2)
        assert [s.url[-1] for s in sources] == ["a", "b", "d"]
        assert "from this site" in skipped[0].reason

    async def test_pages_the_caller_named_are_all_kept(self):
        same = page("https://real.example/page")
        sources, _ = await gather(urls("a", "b"), reader(a=same, b=same), 2)
        assert len(sources) == 2

    async def test_pages_are_read_side_by_side_within_the_limit(self):
        running = peak = 0

        async def fetch(url):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return page(url)

        await gather(urls(*"abcdefgh"), fetch, 8)
        assert peak == evidence_module.CONCURRENCY


@pytest.fixture
async def ask(monkeypatch):
    asked = {"pages": []}

    async def search(req):
        asked["search"] = req
        return asked.get("found") or SearchResponse(
            success=True,
            data=[SearchResultItem(metadata={"url": f"https://{n}.example/{n}", "title": n}) for n in "abc"],
        )

    async def scrape(request, req, config):
        asked["pages"].append(req)
        if req.url == asked.get("broken"):
            return ScrapeResponse(success=False, error="Invalid URL")
        return page(asked.get("lands_on") or req.url)

    monkeypatch.setattr(evidence_router, "_do_search", search)
    monkeypatch.setattr(evidence_router, "_do_scrape", scrape)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:

        async def run(**body):
            response = await client.post("/v1/evidence", json={"query": "do cats purr", **body})
            assert response.status_code == 200, response.text
            return response.json()

        run.asked = asked
        run.client = client
        yield run


class TestRoute:
    async def _refused(self, ask, **body):
        response = await ask.client.post("/v1/evidence", json={"query": "do cats purr", **body})
        assert response.status_code == 422, response.text
        assert "search" not in ask.asked
        assert ask.asked["pages"] == []

    async def test_empty_list_of_pages_is_refused_and_not_searched(self, ask):
        await self._refused(ask, urls=[])

    @pytest.mark.parametrize("query", ["", "   ", "\t", "\n \n"])
    async def test_question_of_spaces_is_refused(self, ask, query):
        await self._refused(ask, query=query)

    @pytest.mark.parametrize("value", [True, False])
    async def test_true_is_not_a_number_of_pages(self, ask, value):
        await self._refused(ask, max_sources=value)

    async def test_every_given_page_is_read_up_to_its_own_limit(self, ask):
        """blackreach-mcp always sends max_sources, so it cannot be refused beside urls."""
        pages = [f"https://z{n}.example/z" for n in range(21)]
        answer = await ask(urls=pages[:20], max_sources=1)
        assert [s["url"] for s in answer["sources"]] == pages[:20]
        ask.asked["pages"].clear()
        await self._refused(ask, urls=pages)

    async def test_broken_search_result_is_named_and_the_rest_is_read(self, ask):
        ask.asked["found"] = SearchResponse(
            success=True,
            data=[SearchResultItem(metadata={"url": u}) for u in ("https://[invalid", "https://a.example/a")],
        )
        ask.asked["broken"] = "https://[invalid"
        answer = await ask()
        assert [s["url"] for s in answer["sources"]] == ["https://a.example/a"]
        assert [s["url"] for s in answer["skipped"]] == ["https://[invalid"]

    async def test_result_that_shares_no_word_is_not_read(self, ask):
        found = [{"url": "https://a.example/a", "fit": "partial"}, {"url": "https://b.example/b", "fit": "none"}]
        ask.asked["found"] = SearchResponse(success=True, data=[SearchResultItem(metadata=item) for item in found])
        answer = await ask()
        assert [page.url for page in ask.asked["pages"]] == ["https://a.example/a"]
        assert "share no word" in answer["skipped"][0]["reason"]

    async def test_page_that_timed_out_does_not_make_the_next_caller_wait(self, ask, monkeypatch):
        monkeypatch.setattr(evidence_module, "_too_slow", {})
        read_page, slow = evidence_router._do_scrape, "https://a.example/a"

        async def scrape(request, req, config):
            answer = await read_page(request, req, config)
            code = UnreadablePageError.because(StarSearchTimeoutError("navigate", "NavigationTimeout"), slow).code
            return ScrapeResponse(success=False, error="Timed out", error_code=code) if req.url == slow else answer

        async def opened(**body):
            ask.asked["pages"].clear()
            answer = await ask(**body)
            return slow in [page.url for page in ask.asked["pages"]], answer

        monkeypatch.setattr(evidence_router, "_do_scrape", scrape)
        assert (await opened())[0] is True

        again, answer = await opened()
        assert again is False
        assert [(s["url"], "timed out a short while ago" in s["reason"]) for s in answer["skipped"]] == [(slow, True)]
        assert [s["url"] for s in answer["sources"]] == ["https://b.example/b", "https://c.example/c"]

        assert (await opened(urls=[slow]))[0] is True  # The caller asked for this very page.
        assert (await opened(timeout_per_page=60_000))[0] is True  # It gets more time than before.
        monkeypatch.setattr(evidence_module, "SLOW_PAGE_REST", 0.0)
        assert (await opened(timeout_per_page=90_000))[0] is True
        assert (await opened())[0] is True  # The rest is over.

    async def test_page_that_got_no_turn_is_not_slow(self, ask, monkeypatch):
        """Huginn's own polite wait took all the time, so nothing is known about the page."""
        monkeypatch.setattr(evidence_module, "_too_slow", {})
        monkeypatch.setattr(get_state(), "browser", browser())
        limits = MagicMock(acquire_or_wait=lambda domain: asyncio.Event().wait())
        monkeypatch.setattr(scraper, "get_domain_rate_limiter", lambda: limits)
        read_page, waits = evidence_router._do_scrape, "https://a.example/a"

        async def scrape(request, req, config):
            return await (_do_scrape if req.url == waits else read_page)(request, req, config)

        monkeypatch.setattr(evidence_router, "_do_scrape", scrape)
        for _ in range(2):
            [left_out] = (await ask(timeout_per_page=1_000))["skipped"]
            assert left_out["url"] == waits
            assert "had no turn" in left_out["reason"]

    async def test_question_is_used_to_search_and_to_read(self, ask):
        answer = await ask(max_sources=2, chars_per_source=900)
        assert [s["url"] for s in answer["sources"]] == ["https://a.example/a", "https://b.example/b"]
        assert answer["sources"][0]["passages"][0]["heading"] == "Cats"
        assert ask.asked["search"].scrape_results is False
        first = ask.asked["pages"][0]
        assert (first.query, first.max_chars, first.link_text_only) == ("do cats purr", 900, True)

    async def test_given_pages_are_read_and_nothing_is_searched(self, ask):
        answer = await ask(urls=["https://z.example/z"], max_sources=5)
        assert [s["url"] for s in answer["sources"]] == ["https://z.example/z"]
        assert "search" not in ask.asked

    @pytest.mark.parametrize(
        "found",
        [
            SearchResponse(success=False, error="all down", error_code="search_engines_unavailable"),
            SearchResponse(
                success=True,
                data=[SearchResultItem(metadata={"url": "https://junk.example/"})],
                metadata=SearchMetadata(low_relevance=True),
            ),
            SearchResponse(
                success=True, data=[SearchResultItem(metadata={"url": "https://junk.example/", "fit": "none"})]
            ),
        ],
    )
    async def test_official_sources_stand_in_for_a_useless_search(self, ask, monkeypatch, found):
        ask.asked["found"] = found
        hits = AsyncMock(return_value=Found([Hit("https://wiki.example/Cat", "Cat", "")]))
        monkeypatch.setattr(evidence_router.official, "search", hits)
        answer = await ask()
        assert [s["url"] for s in answer["sources"]] == ["https://wiki.example/Cat"]
        assert answer["searched"] == "official_sources"

        hits.return_value = Found([])
        answer = await ask()
        assert (answer["success"], answer["error_code"]) == (False, found.error_code or "no_fitting_results")
        assert answer["searched"] == "official_sources"
        assert "official sources have none" in answer["error"]
        assert ask.asked["pages"][-1].url == "https://wiki.example/Cat"

        hits.side_effect = NothingToSearchError("no word to search")
        answer = await ask()
        assert (answer["searched"], answer["error_code"]) == ("web", found.error_code or "no_fitting_results")

        hits.side_effect = OfficialSourceError("Every official source failed")
        answer = await ask()
        assert answer["error_code"] == (found.error_code or "official_sources_unavailable")
        assert "Every official source failed" in answer["error"]

    async def test_official_source_that_failed_is_named_beside_the_answer(self, ask, monkeypatch):
        ask.asked["found"] = SearchResponse(success=False, error="all down", error_code="search_failed")
        found = Found([Hit("https://wiki.example/Cat", "Cat", "")], ("PubMed: The API answered HTTP 500",), ("PubMed",))
        monkeypatch.setattr(evidence_router.official, "search", AsyncMock(return_value=found))
        answer = await ask()
        assert answer["success"]
        assert answer["warnings"][1:] == ["An official source was left out. PubMed: The API answered HTTP 500"]

    async def test_unread_pages_still_say_where_they_were_found(self, ask):
        ask.asked["found"] = SearchResponse(
            success=True, data=[SearchResultItem(metadata={"url": "https://a.example/a"})]
        )
        ask.asked["broken"] = "https://a.example/a"
        answer = await ask()
        assert (answer["error_code"], answer["searched"]) == ("no_evidence", "web")

    @pytest.mark.parametrize(
        "found",
        [
            SearchResponse(success=False, error="all down"),
            SearchResponse(
                success=True,
                data=[SearchResultItem(metadata={"url": "https://junk.example/"})],
                metadata=SearchMetadata(low_relevance=True),
            ),
        ],
    )
    async def test_proxy_rules_out_the_official_sources(self, ask, monkeypatch, found):
        ask.asked["found"] = found
        hits = AsyncMock(return_value=Found([Hit("https://wiki.example/Cat", "Cat", "")]))
        monkeypatch.setattr(evidence_router.official, "search", hits)
        monkeypatch.setattr(evidence_router, "get_proxy_provider", lambda config: MagicMock(mode="static"))
        answer = await ask()
        assert (answer["success"], answer["searched"]) == (False, "web")
        assert "not searched when a proxy is set" in answer["error"]
        assert answer["sources"] == []
        hits.assert_not_called()

    async def test_one_page_found_twice_is_one_source(self, ask):
        ask.asked["lands_on"] = "https://real.example/page"
        assert len((await ask())["sources"]) == 1
        assert len((await ask(urls=["https://a.example/a", "https://b.example/b"]))["sources"]) == 2

    async def test_search_without_a_usable_address_is_useless_too(self, ask, monkeypatch):
        ask.asked["found"] = SearchResponse(success=True, data=[SearchResultItem(metadata={"title": "no address"})])
        hits = AsyncMock(return_value=Found([Hit("https://wiki.example/Cat", "Cat", "")]))
        monkeypatch.setattr(evidence_router.official, "search", hits)
        assert (await ask())["searched"] == "official_sources"


PAUSED = SearchResponse(success=False, error="all paused", error_code="circuit_open", retry_after_seconds=22)


@pytest.fixture
def wikipedia(monkeypatch):
    """The titles that each search gives, by its words, and the address of each search."""
    shelf = {"asked": []}

    async def get(url, params):
        shelf["asked"].append(url)
        titles = shelf.get(params["q"], [])
        if isinstance(titles, Exception):
            raise titles
        pages = [{"key": t.replace(" ", "_"), "title": t, "excerpt": params["q"], "description": None} for t in titles]
        return httpx.Response(200, json={"pages": pages})

    monkeypatch.setattr(official, "_get", get)
    monkeypatch.setattr(official, "_quiet_until", {})
    return shelf


class TestWithoutWebSearch:
    """The real choice of official pages, with the answers of Wikipedia given."""

    @pytest.fixture(autouse=True)
    def paused(self, ask, monkeypatch):
        ask.asked["found"] = PAUSED

        async def scrape(request, req, config):
            name = unquote(req.url.rsplit("/", 1)[-1]).replace("_", " ")
            answer = page(req.url, f"All about {name}.")
            answer.data.metadata["title"] = name
            return answer

        monkeypatch.setattr(evidence_router, "_do_scrape", scrape)

    async def test_answer_says_that_no_web_search_was_made_and_when_to_try_again(self, ask, wikipedia):
        wikipedia["Eiffel Tower"] = ["Eiffel Tower"]
        answer = await ask(query="When was the Eiffel Tower built?")
        [warning] = answer["warnings"]
        assert "Web search is not available" in warning
        assert "English Wikipedia" in warning
        assert "22 seconds" in warning
        assert answer["retry_after_seconds"] == 22

    async def test_answer_of_a_web_search_has_no_warning(self, ask, wikipedia):
        ask.asked["found"] = None
        answer = await ask()
        assert (answer["searched"], answer["warnings"], answer["retry_after_seconds"]) == ("web", [], None)

    async def test_search_that_found_nothing_fitting_is_not_called_unavailable(self, ask, wikipedia):
        ask.asked["found"] = SearchResponse(success=True, data=[])
        wikipedia["Eiffel Tower"] = ["Eiffel Tower"]
        [warning] = (await ask(query="When was the Eiffel Tower built?"))["warnings"]
        assert warning.startswith("The web search found no page that fits")

    async def test_german_question_is_asked_in_german(self, ask, wikipedia):
        wikipedia["Kölner Dom"] = ["Kölner Dom"]
        answer = await ask(query="In welchem Jahr wurde der Kölner Dom fertiggestellt und wie hoch ist er?")
        assert [s["title"] for s in answer["sources"]] == ["Kölner Dom"]
        assert "German Wikipedia" in answer["warnings"][0]
        assert {url.split("/")[2] for url in wikipedia["asked"]} == {"de.wikipedia.org"}

    async def test_page_that_names_nothing_of_the_question_is_refused(self, ask, wikipedia):
        """Wikipedia finds a word anywhere on a page, such as in a list of books."""
        wikipedia["Kölner Dom"] = ["Wolf Schneider", "Kölner Dom"]
        answer = await ask(query="Wie hoch ist der Kölner Dom?")
        assert [s["title"] for s in answer["sources"]] == ["Kölner Dom"]
        [skipped] = answer["skipped"]
        assert skipped["url"].endswith("/Wolf_Schneider")
        assert "name Kölner Dom" in skipped["reason"]

    async def test_question_about_two_people_gives_both(self, ask, wikipedia):
        """One search for both gives the page of one, and pages where they meet."""
        wikipedia["Marie Curie Albert Einstein older"] = ["Albert Einstein", "Solvay Conference", "Mileva Marić"]
        wikipedia["Marie Curie"] = ["Marie Curie", "Marie Curie Actions"]
        wikipedia["Albert Einstein"] = ["not asked"]
        answer = await ask(query="Is Marie Curie or Albert Einstein older?", max_sources=2)
        assert [s["title"] for s in answer["sources"]] == ["Albert Einstein", "Marie Curie"]
        assert len(wikipedia["asked"]) == 2

    async def test_pages_about_several_names_do_not_push_out_the_best_ones(self, ask, wikipedia):
        wikipedia["river longer Nile Amazon"] = ["List of rivers with Nile", "Nile basin"]
        wikipedia.update({"Nile": ["Nile"], "Amazon": ["Amazon"]})
        answer = await ask(query="Which river is longer, the Nile or the Amazon?")
        titles = {s["title"] for s in answer["sources"]}
        assert titles == {"List of rivers with Nile", "Nile basin", "Nile", "Amazon"}

    async def test_failed_search_for_one_name_is_told_beside_the_other(self, ask, wikipedia):
        wikipedia["Marie Curie Albert Einstein older"] = ["Albert Einstein"]
        wikipedia["Marie Curie"] = OfficialSourceError("The API could not be reached")
        answer = await ask(query="Is Marie Curie or Albert Einstein older?")
        assert [s["title"] for s in answer["sources"]] == ["Albert Einstein"]
        assert "asked for Marie Curie: The API could not be reached" in answer["warnings"][1]


async def test_a_long_answer_page_gives_its_answer_at_the_default_size(ask, monkeypatch):
    """At 2,500 characters this page came back without the command."""
    markdown = (Path(__file__).parent / "fixtures/passages/so_delete_remote_branch.md").read_text(encoding="utf-8")

    async def scrape(request, req, config):
        found = page(req.url, markdown)
        found.data.metadata = {"url": req.url, "title": "How do I delete a Git branch locally and remotely?"}
        return await _page_response(req, found.data)

    monkeypatch.setattr(evidence_router, "_do_scrape", scrape)
    question = "How do I delete a branch on a remote git repository from the command line?"
    [source] = (await ask(query=question, urls=["https://a.example/a"]))["sources"]
    assert "git push <remote_name> --delete <branch_name>" in source["text"]


async def test_parts_of_one_page_do_not_use_up_the_places_of_a_site():
    found = [Candidate(f"https://one.example/{path}") for path in ("a#one", "a#two", "b")]
    kept = spread_over_sites(found)
    assert [c.url for c in kept] == ["https://one.example/a#one", "https://one.example/b"]
    sources, _ = await gather(kept, reader_by_address, 2, per_site=2)
    assert len(sources) == 2


async def reader_by_address(url):
    return page(url)


@pytest.mark.parametrize("reading", [{"passages": []}, {}, None])
async def test_text_that_was_not_chosen_for_the_question_is_no_evidence(reading):
    unfiltered = page("https://a.example/a", "The whole page")
    unfiltered.data.metadata["reading"] = reading
    sources, skipped = await gather(urls("a", "b"), reader(a=unfiltered), 1)
    assert [s.url[8] for s in sources] == ["b"]


@pytest.mark.parametrize("address", [None, {}, ["https://a.example/"], 7, "https://bad host.example/"])
async def test_search_without_a_usable_address_is_no_empty_search(ask, monkeypatch, address):
    monkeypatch.setattr(evidence_router, "_may_go_around_the_browser", lambda config: False)
    broken, good = SearchResultItem(metadata={"url": address}), SearchResultItem(metadata={"url": "https://a.example/a"})
    ask.asked["found"] = SearchResponse(success=True, data=[broken])
    answer = await ask()
    assert (answer["error_code"], ask.asked["pages"]) == ("search_failed", [])
    ask.asked["found"] = SearchResponse(success=True, data=[broken, good])
    answer = await ask()
    assert [source["url"] for source in answer["sources"]] == ["https://a.example/a"]
    assert [skipped["url"] for skipped in answer["skipped"]] == ([address] if isinstance(address, str) else [])


async def test_text_of_a_library_is_not_in_the_reason():
    async def fetch(url):
        raise OSError("https://a.example/?token=Secret")

    _, skipped = await gather([Candidate("https://a.example/")], fetch, 1)
    assert skipped[0].reason == "OSError"
