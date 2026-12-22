"""The text of a PDF that the browser was sent to, read as every other PDF is."""

from .documents import read_pdf


async def extract_pdf_text(pdf_bytes: bytes) -> str:
    """The text with a heading for each page. Raises DocumentError for a damaged file or a scan without text."""
    return (await read_pdf(pdf_bytes, "")).markdown
