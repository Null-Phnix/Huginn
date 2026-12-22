"""What a stored request says about itself without the secrets in it."""

from typing import Any, Dict

from .web_address import without_credentials

MASK = "***"


def without_secrets(request: Dict[str, Any]) -> Dict[str, Any]:
    """The request without the values of headers and cookies, typed text, and user names and passwords in addresses.

    The names stay, so that the record still says what was sent along. No list
    of secret headers would be whole: a site can give its key header any name.
    """
    masked = dict(request)
    for field in ("headers", "cookies"):
        if request.get(field):
            masked[field] = dict.fromkeys(request[field], MASK)
    if request.get("actions"):
        masked["actions"] = [{**action, "text": MASK} if action.get("text") else action for action in request["actions"]]
    if request.get("scrape_options"):
        masked["scrape_options"] = without_secrets(request["scrape_options"])
    if request.get("url"):
        masked["url"] = without_credentials(request["url"])
    if request.get("urls"):
        masked["urls"] = [without_credentials(url) for url in request["urls"]]
    return masked
