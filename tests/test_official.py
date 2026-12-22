"""Official APIs give the same page when a site refuses the browser, and say so."""

import asyncio
import time
from email.utils import formatdate
from unittest.mock import MagicMock

import httpx
import pytest

import huginn
from huginn import official
from huginn.models import OutputFormat, ScrapeData, ScrapeRequest
from huginn.routers.scrape import _page_response
from huginn.scraper import Scraper, UnsupportedStarSearchOptionError

QUESTION = "https://stackoverflow.com/questions/42/how-to-purr"


def stack(answer_count=1, given=1):
    answer = {"question_id": 42, "score": 7, "is_accepted": True, "body": '<p>Call <a href="/a/1">purr</a>.</p>'}
    return {
        "/answers": {"items": [answer] * given},
        "/questions/42": {"items": [{"question_id": 42, "title": "How to &quot;purr&quot;?", "body": "<p>I try.</p>", "answer_count": answer_count}]},
    }


NOTHING_FOUND = {
    "wikipedia": {"pages": []},
    "esearch": {"esearchresult": {"idlist": [], "count": "0"}},
    "search/excerpts": {"items": []},
}
# A question that brings each source in, and no other one that answers.
ASKED_OF = {"wikipedia": "cats purr", "esearch": "do vaccines purr", "search/excerpts": "bash purr"}


class TestAddresses:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (QUESTION, ("stackoverflow", "42")),
            ("https://unix.stackexchange.com/q/7", ("unix", "7")),
            ("https://stackoverflow.com/questions/42/how-to-purr/43#43", ("stackoverflow", "42")),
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

    @pytest.mark.parametrize(
        "url",
        [
            "https://pubmed.ncbi.nlm.nih.gov/?term=cat",
            "https://example.com/123/",
            "https://alice:Secret@stackoverflow.com/questions/42",
            "https://stackoverflow.com:8443/questions/42",
            "https://pubmed.ncbi.nlm.nih.gov:8443/123/",
            "https://pubmed.ncbi.nlm.nih.gov/123/citations/",
            "https://pmc.ncbi.nlm.nih.gov/articles/PMC12/figure/F1/",
            "https://pmc.ncbi.nlm.nih.gov/articles/PMC12/pdf/main.pdf",
            "https://evil.example/pmc.ncbi.nlm.nih.gov/articles/PMC12/",
        ],
    )
    def test_other_pages_have_none(self, url):
        assert official.reader_for(url) is None


class TestStackExchange:
    async def test_question_and_answers_read_as_one_page(self, api):
        api.update(stack())
        page = await official.reader_for(QUESTION)()
        assert page.title == 'How to "purr"?'
        assert "## Answer (7 votes, accepted)" in page.markdown
        assert "[purr](https://stackoverflow.com/a/1)" in page.markdown
        assert page.notes == ()

    @pytest.mark.parametrize(("given", "hidden"), [(1, 8), (5, 4)])
    async def test_left_out_answers_are_counted(self, api, given, hidden):
        api.update(stack(answer_count=9, given=given))
        page = await official.reader_for(QUESTION)()
        assert page.notes == (f"{hidden} more answers are not shown.",)
        assert "not shown" not in page.markdown  # it could be quoted

    async def test_links_point_at_the_site_that_was_asked(self, api):
        api.update(stack())
        page = await official.reader_for("https://unix.stackexchange.com/questions/42")()
        assert "https://unix.stackexchange.com/a/1" in page.markdown

    async def test_answer_that_was_not_accepted_does_not_say_so(self, api):
        api.update(stack())
        api["/answers"]["items"][0]["is_accepted"] = False
        assert "accepted" not in (await official.reader_for(QUESTION)()).markdown

    async def test_headings_alone_are_no_page(self, api):
        api.update(stack())
        api["/questions/42"]["items"][0]["body"] = "<p> </p>"
        api["/answers"]["items"][0]["body"] = ""
        with pytest.raises(official.OfficialSourceError, match="no text"):
            await official.reader_for(QUESTION)()

    async def test_answers_are_kept_when_the_question_has_no_text(self, api):
        api.update(stack())
        del api["/questions/42"]["items"][0]["body"]
        page = await official.reader_for(QUESTION)()
        assert page.notes == ("Stack Exchange gave the question without its text.",)
        assert "Call [purr]" in page.markdown

    @pytest.mark.parametrize("part", ["/questions/42", "/answers"])
    @pytest.mark.parametrize("number", [7, None, 42.0, "42"])
    async def test_text_of_another_question_is_an_error(self, api, part, number):
        api.update(stack())
        api[part]["items"][0]["question_id"] = number
        with pytest.raises(official.OfficialSourceError, match="another question|no usable question_id"):
            await official.reader_for(QUESTION)()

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
        api["/questions/42"] = official._RefusedError(refused)
        with pytest.raises(official._RefusedError):
            await official._get_stack("questions/42", {})
        with pytest.raises(official.OfficialSourceError, match="pause"):
            await official._get_stack("questions/42", {})


    @pytest.mark.parametrize("waits", [("1200", "5"), ("5", "1200"), ("1200", None)])
    async def test_longest_pause_asked_for_is_kept(self, monkeypatch, waits):
        """Both requests are on their way before either answer comes."""
        monkeypatch.setattr(official, "_stack_quiet_until", 0.0)
        began, answers, sent = time.monotonic(), [asyncio.Event(), asyncio.Event()], []

        async def get(url, params=None):
            turn = len(sent)
            sent.append(url)
            await answers[turn].wait()
            headers = {"Retry-After": waits[turn]} if waits[turn] else {}
            request = httpx.Request("GET", url)
            raise official._RefusedError(httpx.Response(429, headers=headers, request=request))

        monkeypatch.setattr(official, "_get", get)
        asking = [asyncio.create_task(official._get_stack("questions/42", {})) for _ in waits]
        await asyncio.sleep(0)
        assert len(sent) == 2
        for answer, task in zip(answers, asking):
            answer.set()
            with pytest.raises(official._RefusedError):
                await task
        assert 1190 < official._stack_quiet_until - began < 1210

    def test_retry_after_is_a_number_or_a_date(self):
        an_hour_on = formatdate(time.time() + 3600, usegmt=True)
        assert 3590 < official._seconds(an_hour_on) < 3610
        assert [official._seconds(text) for text in ("90", "", "soon")] == [90, 0, 0]

    async def test_other_error_that_names_the_limit_starts_no_pause(self, api):
        request = httpx.Request("GET", "https://a")
        body = {"error_name": "bad_parameter", "error_message": "not a throttle_violation"}
        refused = httpx.Response(400, json=body, request=request)
        api["/questions/42"] = official._RefusedError(refused)
        with pytest.raises(official._RefusedError):
            await official._get_stack("questions/42", {})
        assert official._stack_quiet_until == 0.0


class TestLibraryOfMedicine:
    @pytest.mark.parametrize(
        "answer",
        [
            [], [{"documents": []}], [{"documents": [{"passages": []}]}], {"documents": None},
            [{"documents": [{"id": "PMC12", "passages": [{"infons": {"type": "front"}, "text": "Only a title"}]}]}],
            [{"documents": [{"id": "13", "passages": [{"infons": {"type": "paragraph"}, "text": "Dogs bark."}]}]}],
        ],
    )
    async def test_answer_without_an_article_is_an_error(self, api, answer):
        api["PMC12"] = answer
        with pytest.raises(official.OfficialSourceError):
            await official.reader_for("https://pmc.ncbi.nlm.nih.gov/articles/PMC12/")()

    async def test_article_has_headings_and_no_reference_list(self, api):
        def passage(kind, text, section="BODY"):
            return {"infons": {"type": kind, "section_type": section}, "text": text}

        api["PMC12"] = [{"documents": [{"id": "12", "passages": [
            passage("front", "Cats"), passage("title_1", "Methods"), passage("paragraph", "We listened."),
            passage("fig_title_caption", "Fig 1. A cat."), passage("ref", "Dog 1999", "REF"),
        ]}]}]
        page = await official.reader_for("https://pmc.ncbi.nlm.nih.gov/articles/PMC12/")()
        assert page.markdown == "# Cats\n\n## Methods\n\nWe listened.\n\nFig 1. A cat."

    async def test_article_closed_to_programs_is_an_error(self, api):
        api["PMC12"] = "No record can be found"
        with pytest.raises(official.OfficialSourceError, match="does not offer"):
            await official.reader_for("https://pmc.ncbi.nlm.nih.gov/articles/PMC12/")()

    @pytest.mark.parametrize("text", ["Service down\n\nPlease come back later", "1. J.\n\nOther\n\nPMID: 55", "1. J.\n\nPMID: 5",
                                      "1. J.\n\nOther\n\nPMID: 6\n\n2. J.\n\nCats\n\nPMID: 5"])
    async def test_text_that_is_not_the_record_is_an_error(self, api, text):
        api["efetch"] = text
        with pytest.raises(official.OfficialSourceError):
            await official.reader_for("https://pubmed.ncbi.nlm.nih.gov/5/")()

    @pytest.mark.parametrize("ending", ["\n", "\r\n"])
    async def test_abstract_starts_with_its_title(self, api, ending):
        api["efetch"] = ending.join(["1. J Cat. 2020.", "", "Purring in", "cats.", "", "Miaou A.", "", "Cats purr.", "", "PMID: 5 [Indexed]", ""])
        page = await official.reader_for("https://pubmed.ncbi.nlm.nih.gov/5/")()
        assert page.title == "Purring in cats."
        assert page.markdown.startswith("# Purring in cats.\n\n1. J Cat. 2020.")

    async def test_requests_are_spaced_out(self, monkeypatch):
        starts = []

        async def get(url, params=None):
            starts.append(time.monotonic())

        monkeypatch.setattr(official, "_get", get)
        monkeypatch.setattr(official, "_NCBI_PAUSE", 0.05)
        waiting = [asyncio.create_task(official._get_ncbi("u")) for _ in range(5)]
        await asyncio.sleep(0)
        waiting.pop().cancel()
        time.sleep(0.2)  # The loop was busy, so every waiting caller wakes at once.
        await asyncio.gather(*waiting)
        assert len(starts) == 4
        assert all(later - earlier >= 0.049 for earlier, later in zip(starts, starts[1:]))

    @pytest.mark.parametrize(
        "broken",
        [
            {"esearch": {"esearchresult": {"ERROR": "Search Backend failed"}}},
            {"esearch": {"esearchresult": {"ERROR": "Search Backend failed", "idlist": []}}},
            {"esearch": {"esearchresult": {}}},
            {"esearch": {"esearchresult": {"idlist": ["", "x"], "count": "2"}}},
            {"esearch": {"esearchresult": {"idlist": ["1"], "count": "1"}}, "esummary": {"result": {"1": {"uid": "2", "title": "Dogs"}}}},
            {"esearch": {"error": "API rate limit exceeded"}},
            {"esearch": {"esearchresult": {"idlist": ["1"], "count": "1"}}, "esummary": {"result": {}}},
            {"esearch": {"esearchresult": {"idlist": ["1"], "count": "1"}}, "esummary": {"result": {"1": {"error": "gone"}}}},
        ],
    )
    async def test_failed_search_is_not_an_empty_one(self, api, broken):
        api.update(broken)
        with pytest.raises(official.OfficialSourceError):
            await official._search_pubmed("cats purr", 5)

    async def test_records_that_are_missing_do_not_lose_the_others(self, api):
        api["esearch"] = {"esearchresult": {"idlist": ["1", "2"], "count": "2"}}
        api["esummary"] = {"result": {"2": {"title": "Cats purr"}}}
        assert [hit.title for hit in await official._search_pubmed("cats purr", 5)] == ["Cats purr"]


class TestSearch:
    async def test_order_of_the_source_stays_and_what_does_not_fit_is_left_out(self, api):
        api["wikipedia"] = {"pages": [
            {"key": "Cat", "title": "Cat", "excerpt": "cats <b>purr</b>", "description": None},
            {"key": "Purr", "title": "Purr", "excerpt": "why cats purr at night", "description": "sound"},
            {"key": "Night", "title": "Night", "excerpt": "dark", "description": None},
            {"key": "Dog", "title": "Dog", "excerpt": "Dogs bark at night, and cats do not", "description": None},
        ]}
        hits = (await official.search("Why do cats purr at night?")).hits
        assert [hit.title for hit in hits] == ["Cat", "Purr", "Night"]

    async def test_every_source_failing_is_an_error_and_finding_nothing_is_not(self, api):
        with pytest.raises(official.OfficialSourceError, match="Every official source failed"):
            await official.search("cats purr")
        api.update(NOTHING_FOUND)
        assert (await official.search("cats purr")).hits == []

    async def test_first_fitting_excerpt_of_a_question_counts(self, api):
        api.update(NOTHING_FOUND)
        api["search/excerpts"] = {"items": [
            {"question_id": 1, "title": "Noise", "body": body} for body in ("x", "bash cats purr", "cats purr in bash")
        ]}
        assert [hit.snippet for hit in (await official.search("bash cats purr")).hits] == ["bash cats purr"] * 2

    @pytest.mark.parametrize("empty", [{}, "", None, False])
    @pytest.mark.parametrize("source", list(NOTHING_FOUND))
    async def test_something_else_than_a_list_is_a_failure(self, api, source, empty):
        api[source] = {
            "wikipedia": {"pages": empty},
            "esearch": {"esearchresult": {"idlist": empty, "count": "0"}},
            "search/excerpts": {"items": empty},
        }[source]
        with pytest.raises(official.OfficialSourceError, match="Every official source failed"):
            await official.search(ASKED_OF[source])

    @pytest.mark.parametrize("number", [None, False, True, 0, "7"])
    async def test_question_without_a_number_is_no_result(self, api, number):
        api["search/excerpts"] = {"items": [{"question_id": number, "title": "bash purr", "body": ""}]}
        with pytest.raises(official.OfficialSourceError):
            await official.search("bash purr")

    def test_blocks_end_a_word_and_bold_does_not(self):
        assert official._plain("<p>needle</p><p>nex<b>t</b></p>one<br/>two &amp; three") == "needle next one two & three"

    async def test_malformed_result_of_one_source_does_not_lose_the_others(self, api):
        api.update(NOTHING_FOUND)
        api["wikipedia"] = {"pages": [{"key": "Cat", "title": ["Cat"], "excerpt": "cats purr"}]}
        api["search/excerpts"] = {"items": [{"question_id": 1, "title": "bash purr", "body": ""}]}
        assert len((await official.search("bash purr")).hits) == 2

    @pytest.mark.parametrize(
        ("key", "path"), [("Why?_(band)", "Why%3F_(band)"), ("100%_cat", "100%25_cat"), ("AC/DC", "AC/DC")]
    )
    async def test_title_marks_stay_in_the_address(self, api, key, path):
        api.update(NOTHING_FOUND)
        api["wikipedia"] = {"pages": [{"key": key, "title": "cats purr", "excerpt": "", "description": None}]}
        assert [hit.url for hit in (await official.search("cats purr")).hits] == [f"https://en.wikipedia.org/wiki/{path}"]

    async def test_failed_sources_do_not_lose_the_others(self, api):
        api["search/excerpts"] = {"items": [
            {"question_id": 1, "title": "bash purr", "body": "x"}, {"question_id": 1, "title": "bash purr", "body": "y"},
        ]}
        hits = (await official.search("bash purr")).hits
        assert sorted(hit.url for hit in hits) == ["https://stackoverflow.com/q/1", "https://unix.stackexchange.com/q/1"]

    async def test_repeated_address_keeps_the_place_of_its_first_result(self, api):
        """Stack Overflow lists a question again when one of its answers fits too."""
        api["search/excerpts"] = {"items": [
            {"question_id": 1, "title": "bash purr first", "body": ""},
            {"question_id": 2, "title": "bash purr second", "body": ""},
            {"question_id": 1, "title": "bash purr an answer", "body": ""},
        ]}
        hits = [hit for hit in (await official.search("bash purr", 9)).hits if "stackoverflow" in hit.url]
        assert [(hit.url[-1], hit.title) for hit in hits] == [("1", "bash purr first"), ("2", "bash purr second")]

    async def test_small_words_are_not_sent(self, api):
        api.update(NOTHING_FOUND)
        await official.search("How do I limit a service's memory with MemoryMax?")
        assert {params.get("q") or params.get("term") for _, params in api["asked"]} == {"limit service memory MemoryMax"}

    async def test_question_of_small_words_is_not_sent(self, api):
        with pytest.raises(official.NothingToSearchError):
            await official.search("what is it")
        assert api["asked"] == []


@pytest.fixture
def blocked(monkeypatch):
    """A scraper whose browser meets a bot check on every page."""
    monkeypatch.setenv("HUGINN_STARSEARCH_TCP", "127.0.0.1:1")

    async def wall(url, **_):
        metadata = {"blocked_by": "cloudflare", "status_code": 403, "url_reported": run.reported}
        metadata["url"] = url if run.lands_on is None else run.lands_on
        return ScrapeData(markdown="", metadata=metadata)

    monkeypatch.setattr("huginn.starsearch_scrape.scrape", wall)
    browser = MagicMock(backend="starsearch", allow_playwright_fallback=False, allow_private_network=False)

    async def run(url=QUESTION, formats=(OutputFormat.MARKDOWN,), **kwargs):
        return await Scraper(browser).scrape(url, formats=list(formats), max_retries=0, **kwargs)

    run.lands_on, run.reported = None, True
    return run


class TestScraper:
    async def test_refused_page_is_read_officially_and_says_so(self, blocked, api):
        api.update(stack())
        data = await blocked()
        assert "Answer (7 votes" in data.markdown
        assert data.metadata["render_mode"] == "official_api"
        assert data.metadata["official_source"] == "stackexchange"
        assert data.metadata["browser_blocked_by"] == "cloudflare"
        assert data.metadata["browser_status_code"] == 403

    async def test_text_is_of_the_page_that_refused(self, blocked, api):
        """An address can lead to another question. Its text would be a wrong answer."""
        api.update(stack())
        blocked.lands_on = QUESTION
        data = await blocked("https://stackoverflow.com/questions/7/moved")
        assert len(api["asked"]) == 2
        assert all("questions/42" in url for url, _ in api["asked"])
        assert "Answer (7 votes" in data.markdown
        assert (data.metadata["url"], data.metadata["redirected"]) == (QUESTION, True)
        assert data.metadata["source_url"] == "https://stackoverflow.com/questions/7/moved"

    @pytest.mark.parametrize("lands_on", ["https://stackoverflow.com/nocaptcha", ""])
    async def test_refusal_stands_when_the_page_led_somewhere_unknown(self, blocked, api, lands_on):
        blocked.lands_on = lands_on
        assert (await blocked()).metadata["blocked_by"] == "cloudflare"
        assert api["asked"] == []

    async def test_refusal_stands_when_the_browser_did_not_say_where_it_was(self, blocked, api):
        blocked.reported = False
        assert (await blocked()).metadata["blocked_by"] == "cloudflare"
        assert api["asked"] == []

    async def test_what_is_missing_is_a_warning(self, blocked, api):
        api.update(stack(answer_count=9))
        response = await _page_response(ScrapeRequest(url=QUESTION), await blocked())
        assert response.warnings == ["8 more answers are not shown."]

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
            {"headers": {"X-Key": "v"}},
            {"actions": [{"type": "click", "selector": "a"}]},
            {"include_tags": ["main"]},
            {"exclude_tags": ["aside"]},
            {"change_tracking": True},
            {"formats": [OutputFormat.HTML]},
        ],
    )
    async def test_request_the_api_cannot_serve_stays_refused(self, blocked, api, options):
        api.update(stack())
        if "headers" in options:
            with pytest.raises(UnsupportedStarSearchOptionError):
                await blocked(**options)
            assert api["asked"] == []
            return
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


async def test_part_of_an_answer_is_no_answer(monkeypatch):
    transport = httpx.MockTransport(lambda request: httpx.Response(206, text="1. J.\n\nCats\n\nPMID: 5"))
    real = httpx.AsyncClient
    monkeypatch.setattr(official.httpx, "AsyncClient", lambda **options: real(**{**options, "transport": transport}))
    with pytest.raises(official.OfficialSourceError, match="206"):
        await official._get("https://api.example/")


PAGE_OF_WIKIPEDIA = {"key": "Cat", "title": "cats purr", "excerpt": "", "description": None}


@pytest.mark.parametrize(
    "wrong",
    [{"key": None}, {"key": ""}, {"key": 0}, {"key": False}, {"title": ["cats purr"]}, {"excerpt": 7},
     {"description": {"topic": "strawberry"}}, {"description": 0}],
)
async def test_malformed_wikipedia_page_is_a_failure_and_no_empty_list(api, wrong):
    api["wikipedia"] = {"pages": [{**PAGE_OF_WIKIPEDIA, **wrong}]}
    with pytest.raises(official.OfficialSourceError, match="Every official source failed"):
        await official.search("strawberry cats purr")


@pytest.mark.parametrize("count", ["3", None, 0, "many"])
async def test_pubmed_that_counts_records_and_gives_none_is_a_failure(api, count):
    api["esearch"] = {"esearchresult": {"idlist": [], "count": count}}
    with pytest.raises(official.OfficialSourceError):
        await official._search_pubmed("cats purr", 5)


@pytest.mark.parametrize(
    ("part", "wrong"),
    [("/questions/42", {"title": ["x"]}), ("/questions/42", {"answer_count": "1"}), ("/questions/42", {"body": 7}),
     ("/answers", {"score": None}), ("/answers", {"score": ["7"]}), ("/answers", {"is_accepted": "no"})],
)
async def test_malformed_question_is_a_failure(api, part, wrong):
    answers = stack()
    answers[part]["items"][0].update(wrong)
    api.update(answers)
    with pytest.raises(official.OfficialSourceError):
        await official.reader_for(QUESTION)()


def test_every_block_ends_a_word():
    assert official._plain("<dl><dt>data</dt><dd>base</dd></dl>") == "data base"
    assert official._plain("<section>data</section><figure>base</figure>") == "data base"
    assert official._plain("<EM>data</EM><span class='x'>base</span><!-- no > text -->") == "database"


@pytest.mark.parametrize("status", [302, 404])
async def test_address_of_a_redirect_is_not_in_the_error(monkeypatch, status):
    headers = {"Location": "https://login.example/?token=Secret"}
    transport = httpx.MockTransport(lambda request: httpx.Response(status, headers=headers))
    real = httpx.AsyncClient
    monkeypatch.setattr(official.httpx, "AsyncClient", lambda **options: real(**{**options, "transport": transport}))
    monkeypatch.setattr(official, "_NCBI_PAUSE", 0)
    with pytest.raises(official.OfficialSourceError, match=str(status)) as info:
        await official.reader_for("https://pubmed.ncbi.nlm.nih.gov/123/")()
    assert "Secret" not in str(info.value)


async def test_text_of_a_failed_answer_is_not_in_the_error(api):
    api["efetch"] = KeyError("https://a.example/?token=Secret")
    with pytest.raises(official.OfficialSourceError, match="another shape") as info:
        await official.reader_for("https://pubmed.ncbi.nlm.nih.gov/123/")()
    assert "Secret" not in str(info.value)


async def test_api_that_cannot_be_reached_is_a_failed_source(monkeypatch):
    def unreachable(request):
        raise httpx.ConnectError("no route to https://a.example/?token=Secret")

    real = httpx.AsyncClient
    transport = httpx.MockTransport(unreachable)
    monkeypatch.setattr(official.httpx, "AsyncClient", lambda **options: real(**{**options, "transport": transport}))
    with pytest.raises(official.OfficialSourceError, match="could not be reached: ConnectError"):
        await official._get("https://api.example/")


def refused(status, **headers):
    return httpx.Response(status, headers=headers, request=httpx.Request("GET", "https://api.example"))


class Refusing:
    """Wikipedia, which refuses with these answers before it gives a page."""

    def __init__(self, monkeypatch, *refusals):
        self.refusals, self.asked_at, self.now = list(refusals), [], 1000.0
        monkeypatch.setattr(official, "_get", self._get)
        monkeypatch.setattr(official, "_quiet_until", {})
        monkeypatch.setattr(official.asyncio, "sleep", self._sleep)
        monkeypatch.setattr(official.time, "monotonic", lambda: self.now)

    async def _sleep(self, seconds):
        self.now += seconds

    async def _get(self, url, params=None):
        self.asked_at.append(self.now)
        if self.refusals:
            raise official._RefusedError(self.refusals.pop(0))
        page = {"key": "Cat", "title": "Cats purr", "excerpt": "", "description": None}
        return httpx.Response(200, json={"pages": [page]}, request=httpx.Request("GET", url))


class TestFailures:
    @pytest.mark.parametrize(
        ("refusal", "wait"), [(refused(500), 1), (refused(503), 1), (refused(429), 1), (refused(429, **{"Retry-After": "3"}), 3)]
    )
    async def test_refusal_that_can_pass_is_tried_once_more(self, monkeypatch, refusal, wait):
        api = Refusing(monkeypatch, refusal)
        assert len((await official.search("cats purr")).hits) == 1
        assert [at - 1000 for at in api.asked_at] == [0, wait]

    @pytest.mark.parametrize(("refusals", "asked"), [([refused(500)] * 3, 2), ([refused(404)], 1)])
    async def test_it_is_not_tried_for_ever(self, monkeypatch, refusals, asked):
        api = Refusing(monkeypatch, *refusals)
        with pytest.raises(official.OfficialSourceError):
            await official.search("cats purr")
        assert len(api.asked_at) == asked

    @pytest.mark.parametrize(
        ("refusals", "asked", "pause"),
        [([refused(429, **{"Retry-After": "90"})], 1, 90), ([refused(429)] * 2, 2, 60)],
    )
    async def test_host_gets_the_pause_it_wants(self, monkeypatch, refusals, asked, pause):
        api = Refusing(monkeypatch, *refusals)
        for reason in ("HTTP 429", f"pause of {pause} more seconds"):
            with pytest.raises(official.OfficialSourceError, match=reason):
                await official.search("cats purr")
        assert len(api.asked_at) == asked
        api.now += pause
        assert len((await official.search("cats purr")).hits) == 1

    async def test_failed_source_is_named_and_not_called_empty(self, api):
        api["esearch"] = NOTHING_FOUND["esearch"]
        api["wikipedia"] = official._RefusedError(refused(500))
        with pytest.raises(official.OfficialSourceError, match=r"these failed \(English Wikipedia: The API answered HTTP 500"):
            await official.search("do vaccines purr")

    async def test_failed_source_is_named_beside_the_hits_of_others(self, api):
        api["esearch"] = official._RefusedError(refused(500))
        api["wikipedia"] = {"pages": [{"key": "V", "title": "Vaccines", "excerpt": "", "description": None}]}
        found = await official.search("do vaccines purr")
        assert len(found.hits) == 1
        assert [failed[:30] for failed in found.failed] == ["PubMed: The API answered HTTP "]

    async def test_pubmed_keeps_its_spacing_when_it_is_tried_again(self, monkeypatch):
        api = Refusing(monkeypatch, refused(500))
        monkeypatch.setattr(official, "_ncbi_next_start", 0.0)
        monkeypatch.setattr(official, "_RETRY_PAUSE", 0.0)
        await official._get_ncbi("https://eutils.example/")
        assert api.asked_at[1] - api.asked_at[0] >= official._NCBI_PAUSE


@pytest.mark.parametrize(
    ("contact", "added"),
    [(None, ""), ("  ", ""), ("https://ops.example/huginn", "; https://ops.example/huginn"), ("a\r\nX-Key: (b)é", "; aX-Key: b")],
)
async def test_api_is_told_which_software_asks_and_no_contact_unless_set(monkeypatch, contact, added):
    seen = []

    def answer(request):
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(official.httpx, "AsyncClient", lambda **options: real(**{**options, "transport": transport}))
    monkeypatch.delenv("HUGINN_API_CONTACT", raising=False)
    if contact is not None:
        monkeypatch.setenv("HUGINN_API_CONTACT", contact)
    await official._get("https://api.example/")
    assert seen == [f"Huginn/{huginn.__version__} (+https://github.com/Null-Phnix/Huginn{added})"]
