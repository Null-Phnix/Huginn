"""Real pages and questions: a passage that held the answer when this was written still holds it.

Run this file with Python to print the table, before and after.
"""

import csv
import re
from functools import lru_cache
from pathlib import Path

import pytest

from huginn.link_text import link_text
from huginn.page_structure import without_addresses
from huginn.reading import read_relevant

PAGES = Path(__file__).parent / "fixtures" / "passages"
SIZES = (2_500, 5_000, 8_000)
FORMS = ("scrape", "evidence")  # The markdown with its links, and link text only.
with open(PAGES / "questions.tsv", encoding="utf-8", newline="") as table:
    QUESTIONS = list(csv.DictReader(table, delimiter="\t", quoting=csv.QUOTE_NONE))


@lru_cache(maxsize=None)
def saved(page):
    markdown = (PAGES / f"{page}.md").read_text(encoding="utf-8")
    return markdown, link_text(markdown)


def answered(row, form, size):
    """Is the answer in the text handed over? An address that holds it is no answer."""
    markdown, linkless = saved(row["page"])
    text, _ = read_relevant(markdown, row["question"], size, row["title"], linkless if form == "evidence" else None)
    return bool(re.search(row["answer"], re.sub(r"\s+", " ", without_addresses(text).replace("\0", ""))))


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("row", QUESTIONS, ids=[f"{row['page']}-{number}" for number, row in enumerate(QUESTIONS)])
def test_answer_is_handed_over(row, form, size):
    if row[f"{form}_{size}"] == "no":
        pytest.skip("a known miss")
    assert answered(row, form, size)


def main():
    for size in SIZES:
        before = [row[f"before_{size}"] == "yes" for row in QUESTIONS]
        for form in FORMS:
            now = [answered(row, form, size) for row in QUESTIONS]
            print(f"{size} {form}: before {sum(before)}, now {sum(now)}, of {len(QUESTIONS)}")
            for row, was, found in zip(QUESTIONS, before, now):
                if found != was:
                    print("   ", "won " if found else "lost", row["page"], "|", row["question"])


if __name__ == "__main__":
    main()
