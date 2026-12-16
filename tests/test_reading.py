"""Long pages are read in parts, or by question, without losing or repeating text."""

import pytest
from pydantic import ValidationError

from huginn import cache
from huginn.models import ScrapeData, ScrapeRequest
from huginn.reading import outline, read_part, read_relevant
from huginn.routers.scrape import _cache_context, _read_as_asked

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
            start = info["next_start_char"]
        assert "".join(parts) == GUIDE

    def test_part_ends_at_a_paragraph(self):
        assert read_part(GUIDE, 0, 45)[0].endswith("\n\n")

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


class TestQuery:
    def test_passage_that_fits_is_returned_alone(self):
        text, info = read_relevant(GUIDE, "How do I cancel tasks?", 200)
        assert "CancelledError" in text
        assert "installer" not in text
        assert info["passages"][0]["heading"] == "Cancel a task"

    def test_range_points_at_the_passage(self):
        text, info = read_relevant(GUIDE, "licence", 200)
        found = info["passages"][0]
        assert GUIDE[found["start_char"] : found["end_char"]].strip() == text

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
        for option in ({"max_chars": 500}, {"start_char": 9}, {"query": "cat"}):
            assert _cache_context(ScrapeRequest(url="https://x.example", **option)) == _cache_context(whole)

    def test_query_and_start_char_are_refused_together(self):
        with pytest.raises(ValidationError, match="not both"):
            ScrapeRequest(url="https://x.example", query="cat", start_char=9)


def test_addresses_that_differ_in_case_are_two_pages():
    assert cache.make_cache_key("https://x.example/Ab", ()) != cache.make_cache_key("https://x.example/ab", ())


def test_broken_address_still_has_a_key():
    assert cache.make_cache_key("http://[broken", ())
