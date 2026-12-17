"""Evidence is quoted from pages that were read, and every unread page is named."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from huginn import evidence as evidence_module
from huginn.api import create_app
from huginn.evidence import Candidate, gather, spread_over_sites
from huginn.models import (
    ScrapeData,
    ScrapeResponse,
    SearchMetadata,
    SearchResponse,
    SearchResultItem,
)
from huginn.official import Hit
from huginn.routers import evidence as evidence_router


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


class TestGather:
    async def test_failed_page_is_named_and_replaced(self):
        fetch = reader(b=ScrapeResponse(success=False, error="HTTP 403"), c=RuntimeError("boom"))
        sources, skipped = await gather(urls("a", "b", "c", "d", "e"), fetch, 3)
        assert [s.url[8] for s in sources] == ["a", "d", "e"]
        assert [(s.url[8], s.reason) for s in skipped] == [("b", "HTTP 403"), ("c", "RuntimeError: boom")]

    async def test_spare_pages_are_not_opened(self):
        fetch = reader()
        await gather(urls("a", "b", "c", "d"), fetch, 2)
        assert len(fetch.opened) == 2

    async def test_page_without_a_fitting_passage_is_no_source(self):
        sources, skipped = await gather(urls("a"), reader(a=page("https://a.example/a", "")), 1)
        assert sources == []
        assert "No passage" in skipped[0].reason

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
        return page(req.url)

    monkeypatch.setattr(evidence_router, "_do_search", search)
    monkeypatch.setattr(evidence_router, "_do_scrape", scrape)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:

        async def run(**body):
            response = await client.post("/v1/evidence", json={"query": "do cats purr", **body})
            assert response.status_code == 200, response.text
            return response.json()

        run.asked = asked
        yield run


class TestRoute:
    async def test_question_is_used_to_search_and_to_read(self, ask):
        answer = await ask(max_sources=2, chars_per_source=900)
        assert [s["url"] for s in answer["sources"]] == ["https://a.example/a", "https://b.example/b"]
        assert answer["sources"][0]["passages"][0]["heading"] == "Cats"
        assert ask.asked["search"].scrape_results is False
        first = ask.asked["pages"][0]
        assert (first.query, first.max_chars) == ("do cats purr", 900)

    async def test_given_pages_are_read_and_nothing_is_searched(self, ask):
        answer = await ask(urls=["https://z.example/z"], max_sources=5)
        assert [s["url"] for s in answer["sources"]] == ["https://z.example/z"]
        assert "search" not in ask.asked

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
    async def test_official_sources_stand_in_for_a_useless_search(self, ask, monkeypatch, found):
        ask.asked["found"] = found
        hits = AsyncMock(return_value=[Hit("https://wiki.example/Cat", "Cat", "")])
        monkeypatch.setattr(evidence_router.official, "search", hits)
        answer = await ask()
        assert [s["url"] for s in answer["sources"]] == ["https://wiki.example/Cat"]
        assert answer["searched"] == "official_sources"

        hits.return_value = []
        answer = await ask()
        assert (answer["success"], answer["error_code"]) == (False, "no_fitting_results")

    async def test_proxy_rules_out_the_official_sources(self, ask, monkeypatch):
        ask.asked["found"] = SearchResponse(success=False, error="all down")
        hits = AsyncMock(return_value=[Hit("https://wiki.example/Cat", "Cat", "")])
        monkeypatch.setattr(evidence_router.official, "search", hits)
        monkeypatch.setattr(evidence_router, "get_proxy_provider", lambda config: MagicMock(mode="static"))
        assert (await ask())["success"] is False
        hits.assert_not_called()
