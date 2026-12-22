"""Read one PDF from standard input and write its text as JSON.

documents.py runs this file as a process of its own. PyMuPDF must not run on two
threads of one process, and a broken file can crash it. A small file can also
unpack to many gigabytes, so the process gets a limit: `pdf_reader.py <MB>`.
PyMuPDF takes half a second to load, so nothing else in Huginn imports it at the top.
"""

import json
import os
import re
import sys
from typing import Any


class UnreadablePdfError(Exception):
    """The file is a PDF, but no text can be taken from it."""


def _limit_memory(megabytes: int) -> None:
    """Raises UnreadablePdfError when the system could limit the memory and does not."""
    if sys.platform in ("win32", "darwin"):
        return  # They have no such limit. The time limit still ends the process.
    import resource

    most = megabytes << 20
    try:
        resource.setrlimit(resource.RLIMIT_AS, (most, most))
    except (ValueError, OSError) as exc:
        now, _ = resource.getrlimit(resource.RLIMIT_AS)
        if now == resource.RLIM_INFINITY or now > most:
            raise UnreadablePdfError("PDF was not read, because the system did not limit the memory for it") from exc


def _is_out_of_memory(exc: BaseException) -> bool:
    """MuPDF says it as a RuntimeError, such as "calloc (4104 x 1 bytes) failed"."""
    return isinstance(exc, MemoryError) or bool(re.search(r"alloc\b.*failed", str(exc)))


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


def main(megabytes: int) -> None:
    # Python puts this file's folder first, where cache.py or state.py would hide
    # a module of the same name that a library wants.
    sys.path.pop(0)
    # MuPDF prints its warnings to standard output, so keep that for the answer alone.
    answer_to = os.fdopen(os.dup(1), "w", encoding="utf-8", errors="surrogatepass")
    os.dup2(2, 1)
    try:
        _limit_memory(megabytes)
        answer = json.dumps(read(sys.stdin.buffer.read()))
    except UnreadablePdfError as exc:
        answer = json.dumps({"error": str(exc)})
    except (MemoryError, RuntimeError) as exc:
        if not _is_out_of_memory(exc):
            raise
        answer = json.dumps({"error": f"This PDF needs more memory than the {megabytes} MB that Huginn gives a PDF"})
    with answer_to:
        answer_to.write(answer)


if __name__ == "__main__":
    main(int(sys.argv[1]))
