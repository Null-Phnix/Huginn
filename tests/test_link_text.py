"""Links and images leave their text behind, and everything else stays as it is on the page."""

import time

import pytest

from huginn.link_text import link_text


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("See [the peak](https://x.example/a) now.", "See the peak now."),
        ('See [the peak](/a_(b) "The \\"high\\" (old) peak") now.', "See the peak now."),
        ("The [acid](https://x.example/(Z)-3-((amino)thio)_acid).", "The acid."),
        ('A [file](https://x.example/my file.pdf "The file").', "A file."),
        ("[[5]](#cite)", "[5]"),
        ("![A view](https://x.example/a.png) Snow", "A view Snow"),
        ("![](https://x.example/a.png) Snow", " Snow"),
        ('[![A view](/a.png)](/page "View")', "A view"),
        ("[\n\n### Snow\n\nIt falls.\n\n](/page)", "\n\n### Snow\n\nIt falls.\n\n"),
        ("an open [bracket, then [the peak](/a)", "an open [bracket, then the peak"),
    ],
)
def test_text_stays_without_address_and_title(markdown, text):
    assert link_text(markdown).text == text


@pytest.mark.parametrize(
    "markdown",
    [
        "<https://x.example/a>",
        "<https://x.example/[a](/b)>",
        "calls[0](zebra)",
        "[ ] to do, [x] done, [5]",
        "\\[a](/b)",
        "Write `[a](/b)` or ``[a](/b) ` [a](/b)``.",
        "```md\n[a](/b)\n\n[a](/b)\n```\n",
        "~~~ `x`\n[a](/b)\n```\n[a](/b)\n~~~\n",
        "- ```\n  [a](/b)\n\n  [a](/b)\n  ```\n",
        "> ```\n> [a](/b)\n> ```\n",
        "```\n[a](/b) in a block that nothing closes",
    ],
)
def test_code_and_plain_addresses_stay(markdown):
    assert link_text(markdown).text == markdown


@pytest.mark.parametrize("code", ["```\n[a](/b)\n```\n", "```x``` and ", "a lone ` mark\n\n", "`x` "])
def test_links_after_code_are_found(code):
    assert link_text(f"{code}[the peak](/a) `\n").text == f"{code}the peak `\n"


def test_places_point_at_the_same_characters():
    markdown = "# [Snow](/s)\n\nIt [falls](/f \"Fall\") on ![](/i.png)the [![peak](/p)](/q).\n"
    result = link_text(markdown)
    for word in ("Snow", "It", "falls", "on", "the", "peak", ".\n"):
        assert result.text[result.place(markdown.index(word)) :].startswith(word)
    assert result.place(markdown.index("/f")) == result.text.index(" on")
    assert result.place(len(markdown)) == len(result.text)


@pytest.mark.parametrize(
    "unit", ["[", "`", "``` a\n", "[a](/b)", "`` ` ", "![[](/", "~~~\n````x\n", "](/(", "](/(a) ", "](/a b", "](/(a)", '[a](/b "', "<a:", "> > ", "\n"]
)
def test_two_megabytes_take_seconds(unit):
    began = time.process_time()
    link_text(unit * (2_000_000 // len(unit)))
    assert time.process_time() - began < 10
