"""Real pages and questions: a passage that held the answer when this was written still holds it.

Run this file with Python to print the table, before and after.
"""

import csv
import re
from pathlib import Path

import pytest

from huginn.page_structure import without_addresses
from huginn.reading import read_relevant

PAGES = Path(__file__).parent / "fixtures" / "passages"
SIZES = (2_500, 8_000)
with open(PAGES / "questions.tsv", encoding="utf-8", newline="") as table:
    QUESTIONS = list(csv.DictReader(table, delimiter="\t", quoting=csv.QUOTE_NONE))


def answered(row, size):
    """Is the answer in the text handed over? An address that holds it is no answer."""
    markdown = (PAGES / f"{row['page']}.md").read_text(encoding="utf-8")
    text, _ = read_relevant(markdown, row["question"], size, row["title"])
    return bool(re.search(row["answer"], re.sub(r"\s+", " ", without_addresses(text).replace("\0", ""))))


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("row", QUESTIONS, ids=[f"{row['page']}-{number}" for number, row in enumerate(QUESTIONS)])
def test_answer_is_handed_over(row, size):
    if row[f"after_{size}"] == "no":
        pytest.skip("a known miss")
    assert answered(row, size)


def main():
    for size in SIZES:
        before = sum(row[f"before_{size}"] == "yes" for row in QUESTIONS)
        now = [answered(row, size) for row in QUESTIONS]
        print(f"{size}: before {before}, now {sum(now)}, of {len(QUESTIONS)}")
        for row, found in zip(QUESTIONS, now):
            if found != (row[f"before_{size}"] == "yes"):
                print("   ", "won " if found else "lost", row["page"], "|", row["question"])


if __name__ == "__main__":
    main()
