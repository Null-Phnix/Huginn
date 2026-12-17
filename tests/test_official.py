"""Official APIs give the same page when a site refuses the browser, and say so."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from huginn import official
from huginn.models import OutputFormat, ScrapeData, ScrapeRequest
from huginn.routers.scrape import _page_response
from huginn.scraper import Scraper

QUESTION = "https://stackoverflow.com/questions/42/how-to-purr"


def reply(body):
    request = httpx.Request("GET", "https://api.example")
    if isinstance(body, str):
        return httpx.Response(200, text=body, request=request)
    return httpx.Response(200, json=body, request=request)


@pytest.fixture
def api(monkeypatch):
    """Answers by the part of the address that is listed first; records each request."""
    answers, asked = {}, []

    async def get(url, params=None):
        asked.append((url, params or {}))
        for part, answer in answers.items():
            if part in url:
                if isinstance(answer, Exception):
                    raise answer
                return reply(answer)
        raise httpx.ConnectError("no answer set")

    monkeypatch.setattr(official, "_get", get)
    monkeypatch.setattr(official, "_NCBI_PAUSE", 0)
    monkeypatch.setattr(official, "_stack_quiet_until", 0.0)
    answers["asked"] = asked
    return answers


def stack(answer_count=1):
    return {
        "/answers": {"items": [{"score": 7, "is_accepted": True, "body": '<p>Call <a href="/a/1">purr</a>.</p>'}]},
        "/questions/42": {"items": [{"title": "How to &quot;purr&quot;?", "body": "<p>I try.</p>", "answer_count": answer_count}]},
    }


class TestAddresses:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (QUESTION, ("stackoverflow", "42")),
            ("https://unix.stackexchange.com/q/7", ("unix", "7")),
            ("https://stackoverflow.com/questions/tagged/python", None),
            ("https://stackoverflow.com.evil.example/questions/42", None),
            ("https://evil.example/stackoverflow.com/questions/42", None),
        ],
    )
    def test_stack_question(self, url, expected):
        assert official._stack_question(url) == expected

    @pytest.mark.parametrize(
        "url",
        ["https://pubmed.ncbi.nlm.nih.gov/123/", "https://pmc.ncbi.nlm.nih.gov/articles/PMC12/?lang=en",
         "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC12"],
    )
    def test_library_of_medicine_pages_have_a_reader(self, url):
        assert official.reader_for(url)

    @pytest.mark.parametrize("url", ["https://pubmed.ncbi.nlm.nih.gov/?term=cat", "https://example.com/123/"])
    def test_other_pages_have_none(self, url):
        assert official.reader_for(url) is None


class TestStackExchange:
    async def test_question_and_answers_read_as_one_page(self, api):
        api.update(stack())
        page = await official.reader_for(QUESTION)()
        assert page.title == 'How to "purr"?'
        assert "## Answer (7 votes, accepted)" in page.markdown
        assert "[purr](https://stackoverflow.com/a/1)" in page.markdown
        assert "more answers" not in page.markdown

    async def test_left_out_answers_are_counted(self, api):
        api.update(stack(answer_count=9))
        assert "(4 more answers are not shown.)" in (await official.reader_for(QUESTION)()).markdown

    async def test_links_point_at_the_site_that_was_asked(self, api):
        api.update(stack())
        page = await official.reader_for("https://unix.stackexchange.com/questions/42")()
        assert "https://unix.stackexchange.com/a/1" in page.markdown

    async def test_answers_are_kept_when_the_question_has_no_text(self, api):
        api.update(stack())
        del api["/questions/42"]["items"][0]["body"]
        page = await official.reader_for(QUESTION)()
        assert "gave this post without its text" in page.markdown
        assert "Call [purr]" in page.markdown

    async def test_unknown_question_is_an_error(self, api):
        api.update({"/answers": {"items": []}, "/questions/42": {"items": []}})
        with pytest.raises(official.OfficialSourceError):
            await official.reader_for(QUESTION)()


    @pytest.mark.parametrize("extra", [{"backoff": 30}, {"quota_remaining": 0}])
    async def test_pause_it_asks_for_is_kept(self, api, extra):
        api["/questions/42"] = {**stack()["/questions/42"], **extra}
        await official._get_stack("questions/42", {})
        with pytest.raises(official.OfficialSourceError, match="pause"):
            await official._get_stack("questions/42", {})
        assert len(api["asked"]) == 1

    async def test_refusal_for_too_many_requests_starts_a_pause(self, api):
        refused = httpx.Response(400, json={"error_name": "throttle_violation"}, request=httpx.Request("GET", "https://a"))
        api["/questions/42"] = httpx.HTTPStatusError("400", request=refused.request, response=refused)
        with pytest.raises(httpx.HTTPStatusError):
            await official._get_stack("questions/42", {})
        with pytest.raises(official.OfficialSourceError, match="pause"):
            await official._get_stack("questions/42", {})


class TestLibraryOfMedicine:
    @pytest.mark.parametrize(
        "answer", [[], [{"documents": []}], [{"documents": [{"passages": []}]}], {"documents": None}]
    )
    async def test_answer_without_an_article_is_an_error(self, api, answer):
        api["PMC12"] = answer
        with pytest.raises(official.OfficialSourceError):
            await official.reader_for("https://pmc.ncbi.nlm.nih.gov/articles/PMC12/")()

    async def test_article_has_headings_and_no_reference_list(self, api):
        def passage(kind, text, section="BODY"):
            return {"infons": {"type": kind, "section_type": section}, "text": text}

        api["PMC12"] = [{"documents": [{"passages": [
            passage("front", "Cats"), passage("title_1", "Methods"), passage("paragraph", "We listened."),
            passage("fig_title_caption", "Fig 1. A cat."), passage("ref", "Dog 1999", "REF"),
        ]}]}]
        page = await official.reader_for("https://pmc.ncbi.nlm.nih.gov/articles/PMC12/")()
        assert page.markdown == "# Cats\n\n## Methods\n\nWe listened.\n\nFig 1. A cat."

    async def test_article_closed_to_programs_is_an_error(self, api):
        api["PMC12"] = "No record can be found"
        with pytest.raises(official.OfficialSourceError, match="does not offer"):
            await official.reader_for("https://pmc.ncbi.nlm.nih.gov/articles/PMC12/")()

    async def test_abstract_starts_with_its_title(self, api):
        api["efetch"] = "1. J Cat. 2020.\n\nPurring in\ncats.\n\nMiaou A.\n\nCats purr.\n"
        page = await official.reader_for("https://pubmed.ncbi.nlm.nih.gov/5/")()
        assert page.title == "Purring in cats."
        assert page.markdown.startswith("# Purring in cats.\n\n1. J Cat. 2020.")

    async def test_requests_are_spaced_out(self, monkeypatch):
        starts = []

        async def get(url, params=None):
            starts.append(time.monotonic())

        monkeypatch.setattr(official, "_get", get)
        monkeypatch.setattr(official, "_NCBI_PAUSE", 0.05)
        await asyncio.gather(*(official._get_ncbi("u") for _ in range(3)))
        assert starts[2] - starts[0] >= 0.09


class TestSearch:
    async def test_results_that_fit_come_first_and_others_are_left_out(self, api):
        api["wikipedia"] = {"pages": [
            {"key": "Cat", "title": "Cat", "excerpt": "cats <b>purr</b>", "description": None},
            {"key": "Purr", "title": "Purr", "excerpt": "why cats purr at night", "description": "sound"},
            {"key": "Night", "title": "Night", "excerpt": "dark", "description": None},
        ]}
        hits = await official.search("Why do cats purr at night?")
        assert [hit.title for hit in hits] == ["Purr", "Cat"]

    async def test_failed_sources_do_not_lose_the_others(self, api):
        api["search/excerpts"] = {"items": [
            {"question_id": 1, "title": "cats purr", "body": "x"}, {"question_id": 1, "title": "cats purr", "body": "y"},
        ]}
        hits = await official.search("cats purr")
        assert sorted(hit.url for hit in hits) == ["https://stackoverflow.com/q/1", "https://unix.stackexchange.com/q/1"]

    async def test_small_words_are_not_sent(self, api):
        await official.search("How do I limit a service's memory with MemoryMax?")
        assert {params.get("q") or params.get("term") for _, params in api["asked"]} == {"limit service memory MemoryMax"}


    async def test_question_of_small_words_is_not_sent(self, api):
        assert await official.search("what is it") == []
        assert api["asked"] == []


@pytest.fixture
def blocked(monkeypatch):
    """A scraper whose browser meets a bot check on every page."""
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")
    wall = ScrapeData(markdown="", metadata={"blocked_by": "cloudflare", "status_code": 403, "url": QUESTION})
    monkeypatch.setattr("huginn.starsearch_scrape.scrape", AsyncMock(return_value=wall))
    browser = MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=False)

    async def run(url=QUESTION, formats=(OutputFormat.MARKDOWN,), **kwargs):
        return await Scraper(browser).scrape(url, formats=list(formats), max_retries=0, **kwargs)

    return run


class TestScraper:
    async def test_refused_page_is_read_officially_and_says_so(self, blocked, api):
        api.update(stack())
        data = await blocked()
        assert "Answer (7 votes" in data.markdown
        assert data.metadata["render_mode"] == "official_api"
        assert data.metadata["official_source"] == "stackexchange"
        assert data.metadata["browser_blocked_by"] == "cloudflare"

    async def test_refusal_stands_when_the_api_fails(self, blocked, api):
        assert (await blocked()).metadata["blocked_by"] == "cloudflare"

    async def test_refusal_stands_when_there_is_no_api(self, blocked, api):
        assert (await blocked("https://example.com/")).metadata["blocked_by"] == "cloudflare"
        assert api["asked"] == []

    @pytest.mark.parametrize(
        "options",
        [
            {"proxy": {"server": "http://p.example:1"}},
            {"cookies": {"a": "b"}},
            {"actions": [{"type": "click", "selector": "a"}]},
            {"include_tags": ["main"]},
            {"exclude_tags": ["aside"]},
            {"change_tracking": True},
            {"formats": [OutputFormat.HTML]},
        ],
    )
    async def test_request_the_api_cannot_serve_stays_refused(self, blocked, api, options):
        api.update(stack())
        data = await blocked(**options)
        assert data.metadata["blocked_by"] == "cloudflare"
        assert api["asked"] == []

    async def test_formats_the_api_does_not_have_are_named(self, blocked, api):
        api.update(stack())
        data = await blocked(formats=[OutputFormat.MARKDOWN, OutputFormat.LINKS])
        assert data.links is None
        assert data.metadata["unsupported_formats"] == ["links"]
        response = await _page_response(ScrapeRequest(url=QUESTION), data)
        assert response.warnings == ["The text came from the site's own API, so these formats are missing: links."]
