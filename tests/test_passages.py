"""Which passages of a page are handed over: what stands first goes in, lists of sources stay out."""

import time

import pytest

from huginn.link_text import link_text
from huginn.models import ScrapeData, ScrapeRequest
from huginn.page_structure import without_addresses
from huginn.reading import read_relevant
from huginn.routers.scrape import PageChangedError, _read_as_asked

SIZES = [500, 1_000, 2_500, 8_000, 20_000]
TITLE = "Mount Alba - Wiki"
INTRO = "**Mount Alba** is the highest peak of the island. It rises to 4,321 metres above the sea."
ROWS = ["| Mount Alba | |", "| --- | --- |", "| Height | 4,321 m |", "| Range | Northern Hills |", "| First climb | 1902 |"]
# Sections about other things, longer than any size together.
BODY = "\n\n".join(
    f"## Route {n}\n\n" + f"The climb number {n} is steep and long, and the path is marked with red stones. " * 6 for n in range(60)
)


def page(*parts):
    return "\n\n".join(parts)


def read(markdown, query, size=2_500, title=TITLE, links=True):
    """The text and its ranges, after a check that each range is the exact place of its text."""
    linkless = None if links else link_text(markdown)
    text, info = read_relevant(markdown, query, size, title, linkless)
    markdown = markdown if links else linkless.text
    assert len(text) <= size
    assert info["total_chars"] == len(markdown)
    joined, last = "", None
    for place in info["passages"]:
        assert last is None or place["start_char"] >= last
        joined += "\n\n[...]\n\n" if last is not None and place["start_char"] != last else ""
        joined += markdown[place["start_char"] : place["end_char"]]
        last = place["end_char"]
    assert joined == text
    return text, info


class TestWhatStandsFirst:
    @pytest.mark.parametrize("size", SIZES)
    def test_introduction_and_info_table_go_in_at_every_size(self, size):
        name = "## Name\n\nThe name comes from a word for dawn."
        text, _ = read(page("\n".join(ROWS), INTRO, BODY, name), "What has the name to do with dawn?", size)
        assert "highest peak" in text
        assert "| Height | 4,321 m |" in text
        assert "a word for dawn" in text

    def test_text_before_the_first_section_is_under_the_page_title(self):
        _, info = read(page("\n".join(ROWS), INTRO, BODY), "Is the path steep?")
        assert info["passages"][0]["heading"] == TITLE
        assert info["passages"][-1]["heading"].startswith("Route")

    def test_title_of_the_scraped_page_is_used(self):
        data = ScrapeData(markdown=page(INTRO, BODY), metadata={"title": TITLE})
        cut = _read_as_asked(ScrapeRequest(url="https://x.example", query="steep path"), data)
        assert cut.metadata["reading"]["passages"][0]["heading"] == TITLE

    @pytest.mark.parametrize("size", SIZES)
    def test_long_introduction_leaves_room_for_the_best_passage(self, size):
        long_intro = "\n\n".join([INTRO, *["The island and its peak have a long story. " * 10] * 60])
        text, _ = read(page(long_intro, BODY, "## Name\n\nThe name comes from a word for dawn."), "dawn", size)
        assert text.startswith("**Mount Alba**")
        assert "a word for dawn" in text

    @pytest.mark.parametrize("size", SIZES)
    def test_introduction_ends_with_a_sentence(self, size):
        markdown = page(" ".join([INTRO, *["Its peak has a long story."] * 900]), BODY)
        _, info = read(markdown, "red stones", size)
        first = info["passages"][0]
        assert markdown[first["start_char"] : first["end_char"]].rstrip().endswith(".")

    def test_introduction_of_one_long_sentence_does_not_run_into_the_table(self):
        sentence = INTRO.replace(".", ",") + " a long story, no end," * 220 + " and that is all."
        text, _ = read(page(sentence, "\n".join(ROWS), BODY), "height", 20_000)
        assert text.count("| Height | 4,321 m |") == 1

    def test_introduction_without_spaces_ends_with_a_sentence(self):
        markdown = page("阿尔巴山是岛上最高的山。" * 900, BODY)
        _, info = read(markdown, "red stones")
        first = info["passages"][0]
        assert markdown[first["start_char"] : first["end_char"]].endswith("。")

    def test_page_without_headings_is_not_one_long_introduction(self):
        story = "\n\n".join(["The island and its peak have a long story. " * 10] * 60)
        _, info = read(page(INTRO, story, "The name comes from a word for dawn."), "dawn", 20_000)
        assert info["passages"][0]["end_char"] <= 4_000

    def test_notice_above_the_introduction_is_passed_over(self):
        notice = "This article contains special characters. You may see boxes."
        text, _ = read(page(notice, INTRO, BODY), "Is the path steep?", 500)
        assert "highest peak" in text
        assert "special characters" not in text

    def test_line_above_the_info_table_is_not_the_introduction(self):
        other = "For the ship of this name, see the page Mount Alba (ship)."
        text, _ = read(page(other, "\n".join(ROWS), INTRO, BODY), "Is the path steep?")
        assert "highest peak" in text
        assert "ship" not in text

    def test_row_of_a_table_that_was_taken_apart_is_not_the_introduction(self):
        row = "Traffic of Mount Alba |Cable cars, buses. Closed in winter for all visitors."
        assert "Cable cars" not in read(page(row, INTRO, BODY), "Is the path steep?")[0]

    def test_nothing_goes_in_when_no_word_is_found(self):
        text, info = read(page("\n".join(ROWS), INTRO, BODY), "volcano")
        assert text == ""
        assert info["outline"]


class TestInfoTable:
    LONG = ROWS[:2] + [f"| Fact {n} of the peak | [value {n}](https://x.example/{'v' * 60}) and {'some words ' * (n % 7) ** 2}|" for n in range(80)]

    @pytest.mark.parametrize("size", [500, 700, 1_000, 2_500, 8_000])
    @pytest.mark.parametrize("query", ["Is the path steep?", "fact words", "value"])
    def test_rows_are_whole(self, size, query):
        markdown = page("\n".join(self.LONG), INTRO, BODY)
        _, info = read(markdown, query, size)
        for place in info["passages"]:
            for offset in (place["start_char"], place["end_char"]):
                line = markdown[markdown.rfind("\n", 0, offset) + 1 :].split("\n", 1)[0]
                assert not line.startswith("|") or markdown[offset - 1 : offset] in ("\n", ""), offset

    def test_row_that_the_question_names_goes_in_before_the_others(self):
        facts = [f"| Fact {n} | value {n} |" for n in range(80)]
        rows = [*ROWS[:2], *facts[:40], "| Discharge | 77 cubic metres |", *facts[40:]]
        rivers = "\n\n".join(f"## River {n}\n\n" + "The discharge changes: discharge falls in winter. " * 5 for n in range(9))
        text, _ = read(page("\n".join(rows), INTRO, BODY, rivers), "What is the discharge?", 1_000)
        assert "| Discharge | 77 cubic metres |" in text

    @pytest.mark.parametrize("links", [True, False])
    @pytest.mark.parametrize(
        "row",
        [
            "| A view of the steep path | |",
            "| Signature of the path | ![](https://x.example/signature.svg) |",
            "| Seal of the path | [![](https://x.example/seal.png)](https://x.example/seal) |",
            "| **Path** | ** ** |",
        ],
    )
    def test_row_without_a_value_never_goes_in(self, row, links):
        markdown = page("\n".join([*ROWS[:3], row, *ROWS[3:]]), INTRO)
        text, _ = read(markdown, "Is the path steep? What is its height?", 20_000, links=links)
        assert "| Height | 4,321 m |" in text and "| Range | Northern Hills |" in text
        assert "path" not in text.lower()
        assert "| Mount Alba |" not in text

    @pytest.mark.parametrize("size", SIZES)
    def test_row_the_question_does_not_name_pushes_out_no_passage(self, size):
        rows = [*ROWS[:2], *(f"| Fact {n} | value {n} |" for n in range(200))]
        text, _ = read(page("\n".join(rows), INTRO, BODY), "Is the path steep?", size)
        without_table, _ = read(page(INTRO, BODY), "Is the path steep?", size)
        assert text.count("steep") >= without_table.count("steep")

    def test_other_rows_go_in_before_a_passage_that_only_repeats_the_title(self):
        story = "\n\n".join(f"## Story {n}\n\n" + "People tell a story about Mount Alba. " * 8 for n in range(60))
        text, _ = read(page("\n".join(ROWS), INTRO, story), "How tall is Mount Alba?")
        assert "| Height | 4,321 m |" in text

    def test_other_rows_leave_room_for_the_passages(self):
        rows = [*ROWS[:2], *(f"| Fact {n} | value {n} |" for n in range(200))]
        story = "\n\n".join(f"## Story {n}\n\n" + "People tell a story about Mount Alba. " * 8 for n in range(60))
        text, _ = read(page("\n".join(rows), INTRO, story), "How tall is Mount Alba?")
        assert 300 < sum(len(line) + 1 for line in text.splitlines() if line.startswith("| Fact")) <= 500

    def test_row_longer_than_the_size_is_passed_over(self):
        giant = "| Map | " + "a place, " * 400 + "|"
        text, _ = read(page("\n".join([*ROWS[:2], giant, *ROWS[2:]]), INTRO, BODY), "steep path")
        assert "| Height | 4,321 m |" in text
        assert "a place" not in text

    def test_long_row_that_fits_best_does_not_hide_the_passages(self):
        giant = "| Glacier | " + "the glacier and more, " * 400 + "|"
        markdown = page("\n".join([*ROWS[:2], giant, *ROWS[2:]]), INTRO, BODY)
        assert len(read(markdown, "glacier stones", 8_000)[0]) > 7_000

    def test_row_is_not_cut_for_the_room_that_is_left(self):
        row = "| Ice | " + "a glacier, " * 60 + "|"
        markdown = page("\n".join([*ROWS[:2], row, *ROWS[2:]]), INTRO, "## Glacier\n\n" + "Glacier by glacier. " * 15)
        text, _ = read(markdown, "glacier", 1_000)
        assert "Glacier by glacier" in text
        assert "a glacier," not in text

    def test_page_that_fits_goes_in_whole(self):
        rows = [ROWS[2], "| --- | --- |", *(f"| Fact {n} | value {n} |" for n in range(90))]
        markdown = page("\n".join(rows), INTRO, "## Path\n\nThe path is steep.")
        assert read(markdown, "Is the path steep?", len(markdown))[0] == markdown

    def test_other_tables_are_cut_between_rows(self):
        years = [f"| {n} | rain {n} | snow {n}, {'a little ' * (n % 2) * 33}|" for n in range(1900, 2020)]
        table = "\n".join(["| Year | Rain | Snow |", "| --- | --- | --- |", *years])
        text, _ = read(page(INTRO, BODY, "## Weather", table), "rain and snow in 1955", 1_500)
        lines = [line for line in text.splitlines() if "rain" in line or "snow" in line or "little" in line]
        assert len(lines) > 3
        assert all(line.startswith("|") and line.endswith("|") for line in lines)


def sources(count=40, link="https://alba.example/height-of-mount-alba"):
    return "\n".join(f'{n}. ↑ ["The height of Mount Alba"]({link}/{n} "Height of Mount Alba"). *News*. 2001.' for n in range(1, count))


class TestSources:
    PAGE = page(INTRO, BODY, "## Survey\n\nThe height of the peak was measured by plane.")

    @pytest.mark.parametrize("size", SIZES)
    @pytest.mark.parametrize("heading", ["## References", "## Quellenangaben", "**Sources of this text**"])
    def test_list_of_sources_is_left_out_whatever_its_name(self, heading, size):
        text, _ = read(page(self.PAGE, heading, sources()), "What is the height of Mount Alba?", size)
        assert "measured by plane" in text
        assert "↑" not in text

    def test_books_below_a_telling_heading_are_left_out(self):
        books = "\n".join(f"- Hill, Ann ({1950 + n}). *The height of Mount Alba*. Peak Press." for n in range(9))
        text, _ = read(page(self.PAGE, "## Bibliography", "### Books", books), "height of Mount Alba", 20_000)
        assert "Peak Press" not in text

    def test_list_with_years_below_another_heading_stays(self):
        films = "\n".join(f"- *The Peak {n}* ({1950 + n}), a film shot on the glacier" for n in range(9))
        assert "The Peak 3" in read(page(self.PAGE, "## Films", films), "film glacier path")[0]

    def test_advice_below_notes_stays(self):
        notes = "## Notes\n\n- Carry a rope on the glacier.\n- Start early in the day.\n- Tell a friend."
        assert "Carry a rope" in read(page(self.PAGE, notes), "rope glacier path")[0]

    def test_question_for_sources_gets_them(self):
        text, _ = read(page(self.PAGE, "## References", sources()), "Which references give the height of Mount Alba?")
        assert "↑" in text

    def test_source_of_a_river_is_no_question_for_sources(self):
        markdown = page(self.PAGE, "The source of the river is a lake.", "## References", sources())
        assert "↑" not in read(markdown, "Where is the source of the river of Mount Alba?", 20_000)[0]

    def test_sources_go_in_when_nothing_else_fits(self):
        markdown = page(self.PAGE, "## References", sources(), '40. ↑ ["Glacier retreat"](https://x.example/g). 2004.')
        assert "Glacier retreat" in read(markdown, "glacier retreat")[0]


class TestNavigation:
    MENU = "\n".join(f"- [Steep path {n}](https://x.example/{n})" for n in range(12))

    @pytest.mark.parametrize("place", ["above", "below", "after the sources"])
    def test_menu_is_left_out(self, place):
        parts = {
            "above": [self.MENU, INTRO, BODY],
            "below": [INTRO, BODY, self.MENU],
            "after the sources": [INTRO, BODY, "## References", sources(), "## More", "| Paths | |\n| --- | --- |\n| All | " + self.MENU.replace("\n", " ") + " |"],
        }[place]
        text, _ = read(page(*parts), "steep path", 20_000)
        assert "red stones" in text
        assert "Steep path 3" not in text

    def test_links_between_the_texts_stay(self):
        text, _ = read(page(INTRO, "## Huts", "\n".join(f"- [Hut {n}](https://x.example/{n})" for n in range(5)), BODY), "hut path")
        assert "Hut 3" in text

    def test_list_is_the_content_of_a_page_that_is_mostly_links(self):
        links = "\n".join(f"- [Country number {n}](https://x.example/{n})" for n in range(300))
        assert "Country number 7]" in read(page("A list of the countries in the world, by name.", links), "country number 7 of the world")[0]

    def test_table_of_contents_is_left_out(self):
        contents = "\n".join(f"- Route {n}" for n in range(60))
        text, _ = read(page(INTRO, contents, BODY), "route", 20_000)
        assert "- Route 3" not in text


class TestScore:
    @pytest.mark.parametrize(
        "link",
        [
            "[here](https://x.example/zebra)",
            '[here](https://x.example/a "The zebra")',
            '[here](https://x.example/a_(zebra)_b "The \\"zebra\\" page")',
            "![](https://x.example/zebra.png)",
            "<https://x.example/zebra>",
        ],
    )
    def test_address_and_title_of_a_link_do_not_count(self, link):
        assert read(f"# A\n\nLook {link} for more.", "zebra")[0] == ""

    def test_text_of_a_link_counts(self):
        assert "[zebra]" in read("# A\n\nThe [zebra](https://x.example/a) eats.", "zebra")[0]

    def test_brackets_in_code_are_no_address(self):
        assert "zebra" in read("# A\n\ncalls[0](zebra)", "zebra")[0]

    def test_blanked_page_keeps_its_offsets(self):
        markdown = page("\n".join(TestInfoTable.LONG), sources())
        blanked = without_addresses(markdown)
        assert len(blanked) == len(markdown)
        assert "x.example" not in blanked and "Height of" not in blanked

    def test_words_that_only_ask_do_not_pick_a_passage(self):
        filler = "\n\n".join(f"## Part {n}\n\nThe sea is blue here." for n in range(20)) + "\n\nMany did have it."
        text, _ = read(page(filler, "## Bells\n\nThe tower holds six bells."), "How many bells did they have?", 80, "")
        assert "six bells" in text

    def test_room_that_is_left_gets_a_piece_of_the_next_passage(self):
        section = "The zebra eats grass in the morning. " * 18
        text, _ = read(page(INTRO, BODY, "## A", section, "## B", section), "zebra", 1_000)
        assert len(text) > 900


class TestLinkTextOnly:
    LINKED = " ".join(f'The [climb {n}](https://x.example/{"c" * 90}/{n} "Climb {n}") is steep.' for n in range(400))
    MENU = "\n".join(f"- [Steep path {n}](https://x.example/{n})" for n in range(12))

    def test_size_counts_text_and_no_addresses(self):
        text, _ = read(page(INTRO, "## Climbs", self.LINKED), "steep climb", links=False)
        assert "x.example" not in text and "](" not in text
        assert text.count("is steep") > 3 * read(page(INTRO, "## Climbs", self.LINKED), "steep climb")[0].count("is steep")

    def test_links_stay_when_nobody_asks_for_text_only(self):
        assert "](https://x.example/" in read(page(INTRO, "## Climbs", self.LINKED), "steep climb")[0]

    def test_menus_and_sources_are_still_known_by_their_links(self):
        markdown = page(self.MENU, INTRO, BODY, "## Sources of this text", sources(), "## More", self.MENU)
        text, _ = read(markdown, "steep path height", 20_000, links=False)
        assert "red stones" in text
        assert "Steep path 3" not in text and "The height of Mount Alba" not in text

    def test_rows_and_introduction_are_found_at_their_new_places(self):
        linked = [row.replace("| Height", "| [Height](https://x.example/height)") for row in ROWS]
        markdown = page(self.MENU, "\n".join(linked), INTRO.replace("island", "[island](/island)"), BODY)
        text, _ = read(markdown, "What is the height?", 500, links=False)
        assert "| Height | 4,321 m |\n" in text
        assert "**Mount Alba** is the highest peak of the island. It rises" in text

    def test_caller_can_read_on_from_a_passage(self):
        """/v1/evidence gives the passages, and /v1/scrape the text around them."""
        data = ScrapeData(markdown=page(self.MENU, INTRO, "## Climbs", self.LINKED), metadata={"title": TITLE})
        found = _read_as_asked(ScrapeRequest(url="https://x.example", query="climb 300", link_text_only=True), data)
        reading = found.metadata["reading"]
        last = reading["passages"][-1]
        more = _read_as_asked(
            ScrapeRequest(
                url="https://x.example",
                start_char=last["start_char"],
                page_version=reading["page_version"],
                max_chars=5_000,
                link_text_only=True,
            ),
            data,
        )
        assert more.markdown.startswith(found.markdown[-(last["end_char"] - last["start_char"]) :])

    def test_offsets_of_the_page_with_links_are_refused(self):
        data = ScrapeData(markdown=self.LINKED)
        whole = _read_as_asked(ScrapeRequest(url="https://x.example", max_chars=500), data)
        request = ScrapeRequest(
            url="https://x.example", page_version=whole.metadata["reading"]["page_version"], link_text_only=True
        )
        with pytest.raises(PageChangedError):
            _read_as_asked(request, data)


def test_heading_that_is_a_link_is_given_as_it_stands():
    markdown = "# A\n\nx\n\n## [Zebra](https://x.example/z)\n\nThe zebra eats."
    headings = [read(markdown, "zebra", links=links)[1]["passages"][-1]["heading"] for links in (True, False)]
    assert headings == ["[Zebra](https://x.example/z)", "Zebra"]


@pytest.mark.parametrize(
    "unit",
    ["[", "[[]", '](/a "', "](/(", "- [a b](https://x.example/a)\n", "| a | b |\n", "| a b ", "- ^ a\n\ntext a. ", "- [[[", "a. ", ".*", "\n"],
)
def test_a_page_four_times_as_long_takes_about_four_times_as_long(unit):
    """And not sixteen times. Growth is the same on a slow machine, and seconds are not."""

    def took(size):
        markdown, tries = unit * (size // len(unit)), []
        for _ in range(2):  # The faster one, because the first also warms up.
            began = time.process_time()
            read_relevant(markdown, "title a word", 8_000, "Title")
            tries.append(time.process_time() - began)
        return min(tries)

    assert took(1_000_000) < 9 * took(250_000)
