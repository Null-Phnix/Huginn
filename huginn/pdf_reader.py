"""Read one PDF from standard input and write its text as JSON.

documents.py runs this file as a process of its own. PyMuPDF must not run on two
threads of one process, and a broken file can crash it. It also takes half a
second to load, so nothing else in Huginn imports it at the top.
"""

import json
import os
import sys
from typing import Any


class UnreadablePdfError(Exception):
    """The file is a PDF, but no text can be taken from it."""


def read(body: bytes) -> dict[str, Any]:
    """The title, the text of each page, and the links, or UnreadablePdfError."""
    import fitz

    try:
        document = fitz.open(stream=body, filetype="pdf")
    except (RuntimeError, ValueError) as exc:
        raise UnreadablePdfError("PDF is damaged and cannot be opened") from exc
    with document:
        if document.needs_pass:
            raise UnreadablePdfError("PDF is locked with a password")
        flags = fitz.TEXTFLAGS_TEXT | fitz.TEXT_DEHYPHENATE
        pages = [page.get_text("text", flags=flags).strip() for page in document]
        addresses = (link.get("uri") or "" for page in document for link in page.get_links())
        links = [a for a in addresses if a.startswith(("http://", "https://", "mailto:"))]
        title = ((document.metadata or {}).get("title") or "").strip()
    if not any(pages):
        raise UnreadablePdfError(f"PDF has {len(pages)} pages and no text layer (a scan)")
    return {"title": title, "pages": pages, "links": list(dict.fromkeys(links))}


def main() -> None:
    # Python puts this file's folder first, where cache.py or state.py would hide
    # a module of the same name that a library wants.
    sys.path.pop(0)
    # MuPDF prints its warnings to standard output, so keep that for the answer alone.
    answer_to = os.fdopen(os.dup(1), "w", encoding="utf-8", errors="surrogatepass")
    os.dup2(2, 1)
    try:
        answer = read(sys.stdin.buffer.read())
    except UnreadablePdfError as exc:
        answer = {"error": str(exc)}
    with answer_to:
        json.dump(answer, answer_to)


if __name__ == "__main__":
    main()
