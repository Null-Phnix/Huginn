"""Keep what people search for, and signed addresses, out of the log."""

from __future__ import annotations

import logging

from .web_address import shown


def _shorten_addresses(record: logging.LogRecord) -> bool:
    """httpx logs each request with its query. That is the question, or a signed address."""
    if isinstance(record.args, tuple):
        # By name, so that this module does not have to load httpx.
        record.args = tuple(shown(str(arg)) if type(arg).__name__ == "URL" else arg for arg in record.args)
    return True


def hide_queries_in_request_log() -> None:
    """For every request this process sends with httpx. Calling it again changes nothing."""
    logging.getLogger("httpx").addFilter(_shorten_addresses)
