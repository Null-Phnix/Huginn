"""Long pages are read in parts, or by question, without losing or repeating text."""

import threading
import time
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from huginn import cache, reading
from huginn.api import create_app
from huginn.config import HuginnConfig
from huginn.models import ScrapeData, ScrapeRequest
from huginn.reading import outline, read_part, read_relevant
from huginn.routers import scrape as scrape_router
from huginn.routers.scrape import _cache_context, _read_as_asked
from huginn.scraper import Scraper
from huginn.state import get_state

GUIDE = "\n\n".join(
    [
        "# Guide",
        "Welcome to the guide.",
        "## Install",
        "Run the installer. It asks for a folder.",
        "## Cancel a task",
        "Call cancel on the task. The running task raises CancelledError.",
        "## Licence",
        "The software is free to share.",
    ]
)


class TestParts:
    @pytest.mark.parametrize("size", [20, 45, 10_000])
    def test_parts_join_back_into_the_page(self, size):
        parts, start = [], 0
        while start is not None:
            text, info = read_part(GUIDE, start, size)
            assert len(text) <= size
            parts.append(text)
            assert info["next_start_char"] is None or start < info["next_start_char"] < len(GUIDE)
            start = info["next_start_char"]
        assert "".join(parts) == GUIDE

    def test_part_ends_at_a_paragraph(self):
        assert read_part(GUIDE, 0, 45)[0].endswith("\n\n")

    def test_sentence_is_not_cut_at_a_line_break_of_a_pdf(self):
        page = "First one ends here. Payers must withhold 24% of such \npayments. This is called backup \nwithholding."
        assert read_part("x" * 30 + page, 0, 90)[0].endswith("ends here. ")
        assert read_part(page, 0, 85)[0].endswith("payments. ")

    @pytest.mark.parametrize("end", [". ", ".\n", "? ", "! ", '." ', ".) "])
    def test_kinds_of_sentence_end(self, end):
        page = "word " * 10 + "last" + end + "Next words\nthat go on and on"
        assert read_part(page, 0, 70)[0].endswith("last" + end)

    @pytest.mark.parametrize("mark", ["- ", "* ", "| ", "2. ", "  - "])
    def test_list_or_table_line_is_kept_whole(self, mark):
        page = f"{mark}St. John has a long row\n" * 6
        text, _ = read_part(page, 0, len(page) // 2 + 12)
        assert text.endswith("row\n")

    def test_one_long_word_still_moves_forward(self):
        assert read_part("x" * 50, 0, 20)[1]["next_start_char"] == 20

    def test_first_part_of_a_long_page_has_an_outline(self):
        assert "outline" in read_part(GUIDE, 0, 45)[1]
        assert "outline" not in read_part(GUIDE, 45, 45)[1]

    def test_start_past_the_end_is_empty_and_final(self):
        text, info = read_part(GUIDE, 99_999, 45)
        assert (text, info["next_start_char"]) == ("", None)

    def test_outline_offset_leads_to_the_heading(self):
        entry = next(e for e in outline(GUIDE) if e["heading"] == "Cancel a task")
        assert GUIDE[entry["start_char"] :].startswith("## Cancel a task")

    def test_comment_in_a_code_block_is_not_a_heading(self):
        assert [e["heading"] for e in outline("# Real\n\n```\n# comment\n```\n\n# Also")] == ["Real", "Also"]

    @pytest.mark.parametrize(
        "block",
        [
            "````\n```\n# comment\n````",
            "~~~\n```\n# comment\n~~~",
            "```\n~~~\n# comment\n```",
            "```py\n```py\n# comment\n```",
            "  ```\n# comment\n   ```",
            "```\n    ```\n# comment\n`````",
        ],
    )
    def test_code_block_ends_only_at_its_own_fence(self, block):
        page = f"# Real\n\n{block}\n\n# Also"
        assert [e["heading"] for e in outline(page)] == ["Real", "Also"]
        assert read_relevant(page, "comment", 500)[1]["passages"][0]["heading"] == "Real"

    def test_inline_code_line_opens_no_block(self):
        assert [e["heading"] for e in outline("``` a ``` b\n\n# Also")] == ["Also"]

    def test_huge_heading_is_cut(self):
        assert len(outline("# " + "word " * 9_000)[0]["heading"]) == 200


class TestLargePages:
    """Each of these took time with the square of its length."""

    @pytest.mark.parametrize(
        "page",
        [
            "```\ncode\n```\n\n# Title\n\n" * 20_000,
            "# " + "word " * 100_000,
            "# " + " " * 400_000 + "x",
        ],
        ids=["fences", "one heading", "spaces"],
    )
    def test_time_is_bounded(self, page):
        began = time.process_time()
        read_relevant(page, "title word", 8_000)
        outline(page)
        assert time.process_time() - began < 5


class TestQuery:
    def test_passage_that_fits_is_returned_alone(self):
        text, info = read_relevant(GUIDE, "How do I cancel tasks?", 200)
        assert "CancelledError" in text
        assert "installer" not in text
        assert info["passages"][0]["heading"] == "Cancel a task"

    def test_range_points_at_the_passage(self):
        text, info = read_relevant(GUIDE, "licence", 200)
        found = info["passages"][0]
        assert GUIDE[found["start_char"] : found["end_char"]] == text

    def test_passages_keep_page_order(self):
        text, _ = read_relevant(GUIDE, "licence installer", 500)
        assert text.index("installer") < text.index("Licence")
        assert "[...]" in text

    def test_rare_word_beats_a_common_one(self):
        page = "\n\n".join(f"## Part {n}\n\nThe server asks a server for work {n}." for n in range(20))
        page += "\n\n## Odd\n\nIt uses zstd."
        assert "zstd" in read_relevant(page, "server work zstd", 60)[0]

    def test_plural_finds_the_singular(self):
        assert "installer" in read_relevant(GUIDE, "installers", 200)[0]

    def test_budget_is_kept(self):
        assert len(read_relevant("# A\n\n" + "cat sat. " * 2_000, "cat", 2_000)[0]) <= 2_000

    @pytest.mark.parametrize("page", ["needle " + "x" * 600, "x " * 400 + "needle", "x" * 5_000 + " needle"])
    def test_match_in_a_passage_longer_than_the_budget_is_found(self, page):
        text, info = read_relevant(page, "needle", 500)
        assert "needle" in text
        assert len(text) <= 500
        assert page[info["passages"][0]["start_char"] : info["passages"][0]["end_char"]] == text

    def test_best_passage_is_not_passed_over_for_a_short_one(self):
        page = "# A\n\n" + "zebra lion " * 60 + "\n\n# B\n\nA lion."
        assert "zebra" in read_relevant(page, "zebra lion", 500)[0]

    @pytest.mark.parametrize("room", [0, 8, 9, 10, 11, 12])
    def test_gap_marks_count_toward_the_budget(self, room):
        section = "# Cat\n\n" + "cat " * 60 + "\n\n"
        page = section + "# Dog\n\nwoof\n\n" + section
        text, _ = read_relevant(page, "cat", 2 * len(section) + room)
        assert len(text) <= 2 * len(section) + room
        assert (text.count(section) == 2) is (room >= len("\n\n[...]\n\n"))

    @pytest.mark.parametrize("second", ["Beta", "Alpha"])
    def test_neighbouring_sections_keep_their_own_ranges(self, second):
        page = f"# Alpha\ncat\n\n# {second}\ncat"
        text, info = read_relevant(page, "cat", 500)
        assert text == page
        assert [(p["start_char"], p["end_char"], p["heading"]) for p in info["passages"]] == [
            (0, 13, "Alpha"),
            (13, len(page), second),
        ]

    def test_indented_code_stays_code(self):
        page = "# A\n\nText.\n\n# B\n\n" + "word " * 170 + "\n\n    print('needle')\n"
        text, info = read_relevant(page, "needle", 500)
        assert "\n    print('needle')\n" in "\n" + text
        assert "".join(page[p["start_char"] : p["end_char"]] for p in info["passages"]) == text

    @pytest.mark.parametrize("question", ["What does this mean?", "What's this?", "Why don't they?"])
    def test_common_words_do_not_pick_a_passage(self, question):
        assert read_relevant("This page does not fit. It's a test, isn't it.", question, 500)[0] == ""

    def test_no_match_gives_the_outline_and_no_text(self):
        text, info = read_relevant(GUIDE, "volcano", 200)
        assert text == ""
        assert info["outline"]

    def test_empty_page(self):
        assert read_relevant("", "cat", 200)[0] == ""


class TestRequest:
    def test_plain_request_is_unchanged(self):
        data = ScrapeData(markdown=GUIDE, metadata={"url": "u"})
        assert _read_as_asked(ScrapeRequest(url="https://x.example"), data) is data

    def test_cut_leaves_the_cached_page_whole(self):
        data = ScrapeData(markdown=GUIDE * 20, metadata={"url": "u"})
        cut = _read_as_asked(ScrapeRequest(url="https://x.example", max_chars=500), data)
        assert len(cut.markdown) <= 500
        assert cut.metadata["reading"]["next_start_char"]
        assert data.markdown == GUIDE * 20
        assert "reading" not in data.metadata

    def test_every_part_uses_one_cache_entry(self):
        whole = ScrapeRequest(url="https://x.example")
        for option in ({"max_chars": 500}, {"start_char": 9}, {"query": "cat"}, {"page_version": "v"}, {"link_text_only": True}):
            assert _cache_context(ScrapeRequest(url="https://x.example", **option)) == _cache_context(whole)

    @pytest.mark.parametrize("option", [
        {"start_char": True}, {"start_char": False}, {"query": " \t\n"}, {"page_version": ""},
        {"page_version": " \t"}, {"page_version": "", "start_char": 9}, {"page_version": "", "formats": ["html"]},
    ])
    def test_value_that_says_nothing_is_refused(self, option):
        with pytest.raises(ValidationError):
            ScrapeRequest(url="https://x.example", **option)

    def test_limit_alone_leaves_other_formats_as_they_are(self):
        """blackreach-mcp sends max_chars with every request."""
        data = ScrapeData(html="<p>x</p>", metadata={"url": "u"})
        assert _read_as_asked(ScrapeRequest(url="https://x.example", formats=["html"], max_chars=500), data) is data

    @pytest.mark.parametrize("option", [{"start_char": 9}, {"query": "cat"}, {"page_version": "v"}, {"link_text_only": True}])
    def test_reading_options_need_markdown(self, option):
        with pytest.raises(ValidationError, match="need the markdown format"):
            ScrapeRequest(url="https://x.example", formats=["html"], **option)
        ScrapeRequest(url="https://x.example", formats=["html", "markdown"], **option)

    @pytest.mark.parametrize("option", [{"max_chars": 500}, {"query": "cat"}])
    @pytest.mark.parametrize("markdown", ["", None])
    def test_empty_page_still_has_its_numbers(self, option, markdown):
        cut = _read_as_asked(ScrapeRequest(url="https://x.example", **option), ScrapeData(markdown=markdown))
        assert cut.markdown == ""
        assert cut.metadata["reading"]["total_chars"] == 0

    def test_query_and_start_char_are_refused_together(self):
        with pytest.raises(ValidationError, match="not both"):
            ScrapeRequest(url="https://x.example", query="cat", start_char=9)


def test_addresses_that_differ_in_case_are_two_pages():
    assert cache.make_cache_key("https://x.example/Ab", ()) != cache.make_cache_key("https://x.example/ab", ())


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("HTTPS://X.Example/a", "https://x.example/a", True),
        ("https://x.example/page?", "https://x.example/page", False),
        ("https://x.example/page#", "https://x.example/page", False),
        ("https://Ann:Pw@x.example/", "https://ann:pw@x.example/", False),
        ("https://Ann@X.example/", "https://Ann@x.example/", True),
        ("https://x.example?Q=A", "https://x.example?q=a", False),
    ],
)
def test_only_scheme_and_host_ignore_case(one, other, same):
    assert (cache.make_cache_key(one, ()) == cache.make_cache_key(other, ())) is same


class TestContinuation:
    """Parts come from one text, or the caller is told that they do not."""

    @pytest.fixture
    async def read(self, monkeypatch):
        page = {"markdown": GUIDE * 20}

        async def scrape(self, **_):
            return ScrapeData(markdown=page["markdown"], metadata={"status_code": 200})

        monkeypatch.setattr(Scraper, "scrape", scrape)
        monkeypatch.setattr(get_state(), "browser", object())
        await cache.invalidate_cache()
        async with AsyncClient(transport=ASGITransport(app=create_app(HuginnConfig())), base_url="http://127.0.0.1") as client:

            async def run(**options):
                body = {"url": "https://parts.example/guide", "max_chars": 500, **options}
                return (await client.post("/v1/probe", json=body)).json()

            run.page = page
            yield run
        await cache.invalidate_cache()

    @staticmethod
    def _next(answer):
        reading = answer["data"]["metadata"]["reading"]
        return {"start_char": reading["next_start_char"], "page_version": reading["page_version"]}

    async def test_parts_of_one_page_join(self, read):
        answer = await read()
        text = answer["data"]["markdown"]
        while start := self._next(answer)["start_char"]:
            answer = await read(**self._next(answer))
            assert self._next(answer)["start_char"] is None or self._next(answer)["start_char"] > start
            assert answer["warnings"] == []
            text += answer["data"]["markdown"]
        assert text == GUIDE * 20

    async def test_log_tells_a_changed_page_from_a_cache_hit(self, read, monkeypatch):
        first = await read()
        log = AsyncMock()
        monkeypatch.setattr(get_state(), "replay_log", log)
        assert (await read(**self._next(first)))["success"] is True
        await read(**{**self._next(first), "page_version": "0" * 16})
        await cache.invalidate_cache()
        await read(**{**self._next(first), "page_version": "0" * 16})  # not from the cache this time
        assert [call.kwargs["status"] for call in log.log_scrape.await_args_list] == ["cache_hit", "error", "error"]

    @pytest.mark.parametrize("private", [{}, {"cookies": {"a": "b"}}])
    async def test_changed_page_is_not_joined_to_the_old_one(self, read, private):
        first = await read(**private)
        read.page["markdown"] = "New line.\n\n" + GUIDE * 20
        await cache.invalidate_cache()  # the entry expired
        answer = await read(**self._next(first), **private)
        assert (answer["success"], answer["error_code"], answer["data"]) == (False, "page_changed", None)

    async def test_cached_page_is_checked_too(self, read):
        await read()
        answer = await read(start_char=10, page_version="another")
        assert answer["error_code"] == "page_changed"

    async def test_version_alone_is_checked(self, read):
        answer = await read(page_version="another", max_chars=None)
        assert answer["error_code"] == "page_changed"

    async def test_part_without_a_version_comes_with_a_warning(self, read):
        answer = await read(start_char=10)
        assert answer["success"] is True
        assert "page_version" in answer["warnings"][0]

    async def test_page_is_not_searched_on_the_event_loop(self, read, monkeypatch):
        ran_on = []
        real = scrape_router._read_as_asked
        monkeypatch.setattr(
            scrape_router, "_read_as_asked", lambda *args: ran_on.append(threading.current_thread()) or real(*args)
        )
        await read()
        assert ran_on and threading.main_thread() not in ran_on


def test_broken_address_still_has_a_key():
    assert cache.make_cache_key("http://[broken", ())


@pytest.mark.parametrize("filler", ["foo\t", "foo,", "foo/"])
def test_word_at_a_cut_is_still_found(filler):
    for length in range(220, 230):
        text, info = read_relevant(filler * length + "needle", "needle", 900)
        assert "needle" in text, length


@pytest.mark.parametrize("size", [0, -5])
def test_no_room_is_an_error_and_not_an_endless_loop(size):
    with pytest.raises(ValueError, match="at least 1"):
        read_relevant("article", "article", size)


async def test_long_error_page_is_cut_as_asked(monkeypatch):
    page = ScrapeData(markdown=GUIDE * 20, metadata={"status_code": 404})
    monkeypatch.setattr(Scraper, "scrape", AsyncMock(return_value=page))
    monkeypatch.setattr(get_state(), "browser", object())
    async with AsyncClient(transport=ASGITransport(app=create_app(HuginnConfig())), base_url="http://127.0.0.1") as client:
        body = {"url": "https://x.example/gone", "max_chars": 500, "start_char": 10, "page_version": "0" * 16}
        answer = (await client.post("/v1/probe", json=body)).json()
    assert (answer["success"], answer["error_code"]) == (False, "not_found")
    assert 0 < len(answer["data"]["markdown"]) <= 500


@pytest.mark.parametrize(("page", "size"), [("a strawberry", 10), ("a strawberry next", 12)])
def test_word_that_fits_the_budget_is_not_cut(page, size):
    assert read_relevant(page, "strawberry", size)[0].strip().endswith("strawberry")
    assert read_part(page, 2, size)[0].startswith("strawberry")


@pytest.mark.parametrize("question", ["berry", "straw", "rry"])
def test_piece_of_a_cut_word_is_no_match(question):
    for size in (5, 7):
        assert read_relevant("a strawberry", question, size)[0] == ""


def test_whole_word_wins_over_the_same_piece_of_another():
    page = "strawberry and a berry"
    text, info = read_relevant(page, "berry", 5)
    assert (text, info["passages"][0]["start_char"]) == ("berry", page.rindex("berry"))
    assert read_relevant("x" * 900 + "needle", "needle", 900)[0] == ""


def test_part_may_end_right_after_a_word():
    assert read_part("a strawberry next", 0, 12)[0] == "a strawberry"


def test_small_budget_does_not_cut_the_whole_page(monkeypatch):
    scored = []
    real = reading._scores

    def scores(passages, markdown, query):
        scored.append(len(passages))
        return real(passages, markdown, query)

    monkeypatch.setattr(reading, "_scores", scores)
    page = "a b c d e " * 20_000 + "needle " + "a b c d e " * 20_000
    text, info = read_relevant(page, "needle", 7)
    assert text.strip() == "needle"
    place = info["passages"][0]
    assert page[place["start_char"] : place["end_char"]] == text
    assert max(scored) < len(page) / 300
