"""Clean up page HTML before it becomes markdown, and tell a page from a bot wall."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

# A wall shows a sentence or two. An article about bot walls is longer than this.
_WALL_MAX_TEXT = 1500
# (who, needs both) pairs: text in the raw HTML, and text a visitor sees.
# An empty sentence: the marker is enough, when it is not itself text on the page.
# None: the visitor must see no text at all, because these services put their script
# on ordinary pages too.
_WALL_MARKERS = (
    # Turnstile also sits on ordinary login forms, so its script alone proves nothing.
    ("cloudflare", "challenges.cloudflare.com", "just a moment"),
    ("cloudflare", "challenges.cloudflare.com", "cookies to continue"),
    ("cloudflare", "challenges.cloudflare.com", "verify you are human"),
    ("cloudflare", "/cdn-cgi/challenge-platform/", "cookies to continue"),
    ("cloudflare", "cf-error-details", "you have been blocked"),
    ("datadome", "captcha-delivery.com", ""),
    ("perimeterx", "px-captcha", None),
    ("perimeterx", "px-captcha", "press & hold"),
    ("perimeterx", "px-captcha", "access to this page has been denied"),
    ("akamai", "errors.edgesuite.net", "access denied"),
    ("imperva", "_incapsula_resource", None),
    ("imperva", "_incapsula_resource", "incapsula incident id"),
    ("proof-of-work", "/_pow/solve", ""),
    ("duckduckgo", "", "unfortunately, bots use duckduckgo too"),
    ("unknown", "", "enable javascript and cookies to continue"),
    ("unknown", "", "verify you are human"),
    ("unknown", "", "are you a robot"),
    ("unknown", "", "pardon our interruption"),
    ("unknown", "", "unusual traffic from your computer network"),
)


# A form with a check box in it can say these too, beside its own fields.
_FORM_SENTENCES = {"verify you are human", "are you a robot"}
_TYPED_INPUTS = ("text", "email", "password", "search", "tel", "url", "number")


def _can_be_used(field: Tag) -> bool:
    """False when the field, or anything around it, is hidden or switched off."""
    for tag in (field, *field.parents):
        style = "".join((tag.get("style") or "").lower().split())
        if tag.has_attr("hidden") or tag.has_attr("disabled"):
            return False
        if "display:none" in style or "visibility:hidden" in style:
            return False
    return True


def _has_form_to_fill(soup: BeautifulSoup) -> bool:
    """True for a form a person types in. A challenge has only hidden fields."""
    return any(
        (field.name == "textarea" or (field.get("type") or "text").lower() in _TYPED_INPUTS)
        # Check-box widgets keep their answer in a text area of this name.
        and not (field.get("name") or "").endswith("-response")
        and _can_be_used(field)
        for field in soup.select("form input, form textarea")
    )


def bot_wall(html: str, soup: BeautifulSoup) -> Optional[str]:
    """Name the service whose challenge page this is, or None for a real page."""
    # get_text leaves out script and style. It keeps noscript, where a challenge
    # often puts its sentence.
    shown = f"{soup.title.get_text() if soup.title else ''} {(soup.body or soup).get_text(' ')}"
    text = " ".join(shown.lower().split())
    if len(text) > _WALL_MAX_TEXT:
        return None
    source = html.lower()
    silent = not (soup.body or soup).get_text(strip=True)
    for vendor, marker, sentence in _WALL_MARKERS:
        if marker not in source:
            continue
        if sentence is None:
            seen = silent
        elif sentence:
            seen = re.search(rf"\b{re.escape(sentence)}\b", text) is not None
        else:
            seen = marker not in text
        if seen:
            if sentence in _FORM_SENTENCES and _has_form_to_fill(soup):
                continue
            return vendor
    return None


def shows_nothing(soup: Tag) -> bool:
    """True when a visitor would see a blank page: no text and no picture."""
    pictures = ["img", "svg", "canvas", "video", "iframe"]
    if soup.body:
        return not soup.body.get_text(strip=True) and not soup.body.find(pictures)
    # With no body, the title and the rest of the head are still not on the page.
    seen = (*(text for text in soup.strings if text.strip()), *soup.find_all(pictures))
    return all(any(tag.name in ("head", "title") for tag in node.parents) for node in seen)


def has_elements(html: str) -> bool:
    """True when the document holds anything inside its html, head and body tags."""
    frame = {"html", "head", "body"}
    return BeautifulSoup(html, "html.parser").find(lambda tag: tag.name not in frame) is not None


# What documentation sites put beside a heading to link to it.
_PERMALINK_MARKS = {"¶", "#", "§", "🔗", "\u200b"}


def page_base_url(soup: BeautifulSoup, landed_url: str) -> str:
    """The address relative links start from: <base href>, or the page itself."""
    base = soup.find("base", href=True)
    link = absolute_link(base["href"], landed_url) if base else None
    # A browser ignores a base it cannot build web addresses from.
    return link if link and link.startswith(("http://", "https://")) else landed_url


def absolute_link(href: str, base_url: str) -> Optional[str]:
    """The full http(s) or mailto address, or None when nothing can follow it."""
    href = href.strip()
    if not href or href.startswith("#"):
        return None
    try:
        link = urljoin(base_url, href)
        parts = urlsplit(link)
        # A password in an address would end up in results and be inherited by links.
        web = parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc
        reachable = (parts.scheme == "mailto" and not parts.netloc) or web
        parts.port  # Raises for a port that is no number.
    except ValueError:
        return None
    return link if reachable else None


def absolute_links(root: Tag, base_url: str) -> list[str]:
    """Every distinct link under *root*, in page order."""
    links = (absolute_link(a["href"], base_url) for a in root.find_all("a", href=True))
    return list(dict.fromkeys(link for link in links if link))


def make_links_absolute(root: Tag, base_url: str) -> None:
    """Rewrite links and image sources in place. A link nothing can follow keeps its text."""
    for anchor in root.find_all("a", href=True):
        if anchor.decomposed:  # It stood inside a permalink that is gone.
            continue
        link = absolute_link(anchor["href"], base_url)
        if link:
            anchor["href"] = link
        elif anchor.get_text(strip=True) in _PERMALINK_MARKS:
            anchor.decompose()
        else:
            anchor.unwrap()
    for image in root.find_all("img", src=True):
        source = image["src"].strip()
        if not source:
            del image["src"]  # It would become the address of the page.
        elif not source.startswith("data:"):
            address = absolute_link(source, base_url)
            if address:
                image["src"] = address
            else:
                del image["src"]


def _span(cell: Tag, name: str) -> int:
    """A colspan or rowspan, kept inside the limits a browser applies."""
    value = str(cell.get(name) or "").strip()
    if not value.isdecimal():
        return 1
    # int() refuses a number of thousands of digits.
    digits = value.lstrip("0")
    if not digits and name == "rowspan":
        return 1000  # Zero means all the rows that are left.
    return int(digits or 1) if len(digits) <= 3 else 1000


def _row_widths(rows: list[list[Tag]]) -> list[int]:
    """Columns each row covers, with cells that reach down from a row above."""
    widths = [0] * len(rows)
    for index, cells in enumerate(rows):
        for cell in cells:
            for covered in range(index, min(index + _span(cell, "rowspan"), len(rows))):
                widths[covered] += _span(cell, "colspan")
    return widths


def _is_layout_table(table: Tag) -> bool:
    """True for a table that places things on the page and holds no data grid."""
    role = table.get("role")
    if role in ("table", "grid", "treegrid"):
        return False
    if role in ("presentation", "none") or table.find("table"):
        return True
    if table.find(["th", "thead", "caption"]):
        return False
    rows = [cells for row in table.find_all("tr") if (cells := row.find_all("td"))]
    # An empty cell over several columns is an indent. Hacker News has one per story.
    if any(_span(td, "colspan") > 1 and shows_nothing(td) for cells in rows for td in cells):
        return True
    # A grid with no header row covers the same number of columns in every row.
    widths = _row_widths(rows)
    return len(widths) < 2 or len(set(widths)) > 1 or widths[0] == 1


def unwrap_layout_tables(root: Tag) -> None:
    """Turn layout tables into plain blocks. Markdown cannot nest them, and a
    page such as Hacker News becomes rows of empty cells."""
    # Judge every table first: unwrapping an inner one would change the outer one.
    layout = [table for table in root.find_all("table") if _is_layout_table(table)]
    for table in layout:
        own = [tag for tag in table.find_all(["tbody", "tr", "td"]) if tag.find_parent("table") is table]
        for tag in own:
            if tag.name == "td":
                tag.insert_after(" ")
            tag.name = {"td": "span", "tr": "div", "tbody": "div"}[tag.name]
        table.name = "div"
