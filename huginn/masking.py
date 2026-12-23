"""Takes the secrets that a caller sent out of what is stored and shown."""

import functools
import html
import json
import re
from html.entities import html5
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Type
from urllib.parse import quote, quote_plus, unquote, unquote_plus

from pydantic import BaseModel
from pydantic.alias_generators import to_camel

from .models import (
    Action,
    ActionType,
    CrawlRequest,
    DistillOptions,
    DistillRequest,
    FlockRequest,
    FlockResultItem,
    Location,
    OutputFormat,
    ProxyMode,
    ScrapeData,
    ScrapeOptions,
    ScrapeRequest,
)
from .web_address import cut, parts_of, without_credentials

MASK = "***"
_SHORTEST_SECRET = 8  # A shorter one stands in too many ordinary words.
_LONGER_THAN_A_WORD = 16
# Parts of the path of many webhooks, and no key. Links of ordinary pages have them too, so "/services" stays there.
_NO_KEYS = frozenset("services webhook webhooks workflow workflows triggers incoming callback callbacks integrations".split())
_MARKS = "/=?&#:;@"  # What parts an address.
_MARK = re.compile(rf"([{_MARKS}])")
_MARK_OR_CODE = re.compile(rf"([{_MARKS}]|%(?:2F|3D|3F|26|23|3A|3B|40))", re.IGNORECASE)
_PIECES_OF_A_KEY = 4  # That many of them at most, or a long address would give too many secrets to search for.
_CAN_BE_A_MARK = re.compile(rf"[{_MARKS}%\\]")
_LEVELS = 3  # Of addresses in an address. Without an end, a long one could give thousands of long secrets to search for.
# What the name of a secret holds, as a whole word or anywhere in it.
_SECRET_WORDS = frozenset("key sig auth oauth session sid code pass pwd jwt hmac otp pin ticket bearer cookie saml".split())
_SECRET_PARTS = re.compile(
    "token|secret|passw|passphrase|signature|credential|apikey|accesskey|authkey|privatekey|sess(?:ion)?id|authcode"
    "|authori[sz]ation|authentication"
)

# What stands before the secret in the value of an Authorization header.
_SCHEMES = frozenset("basic bearer digest token".split())


def _pairs(part: str) -> List[Tuple[str, str, str]]:
    """The name, "=" and value of each pair in a query or a fragment, which starts with its mark. One without "=" is all name."""
    return [pair.partition("=") for pair in part[1:].split("&")]


def _without_values(address: str) -> str:
    """The address without user name, password and the values of its query and fragment. The names stay.

    A part of the query that has no name is masked whole, because nobody can say what it is.
    """
    site, path, query, fragment = cut(without_credentials(address))
    in_query = [name + sign + (value and MASK) if sign else name and MASK for name, sign, value in _pairs(query)]
    in_fragment = [name + sign + (value and MASK) for name, sign, value in _pairs(fragment)]
    return site + path + query[:1] + "&".join(in_query) + fragment[:1] + "&".join(in_fragment)


def without_values(address: str) -> str:
    """The address as it is shown: without the values of its query and fragment, and without its secrets in any other place."""
    return GivenAddresses([address]).hide(address)


def _names_a_secret(name: str) -> bool:
    """Whether a value of this name is a secret: `api_key` and `X-Amz-Signature` are one, `keyword` and `author` are not."""
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", unquote(name).rpartition("?")[2])  # As in "#/login?token=".
    return any(word.lower() in _SECRET_WORDS for word in words) or bool(_SECRET_PARTS.search("".join(words).lower()))


def _forms(value: str) -> set[str]:
    """A value as it was given and as it is meant. None of them when it is too short for a secret."""
    meant = unquote(value)
    return {value, meant, unquote_plus(value)} if len(meant) >= _SHORTEST_SECRET else set()


def _without_scheme(value: str) -> str:
    """The credential in the value of an Authorization header, as it was given. Any other value stays whole."""
    scheme, *credential = re.split(r"(?: |\+|%20)+", value, maxsplit=1)
    return credential[0] if credential and unquote(scheme).lower() in _SCHEMES else value


def _secrets_of(address: str) -> set[str]:
    """The user name, the password and each value whose name says that it is a secret, also of an address in the address."""
    found: set[str] = set()
    level = [address]
    for _ in range(_LEVELS + 1):
        values = []
        for site, _, query, fragment in map(cut, level):
            for part in site.partition("//")[2].rpartition("@")[0].split(":", 1):
                found |= _forms(part)
            for name, _, value in _pairs(query) + _pairs(fragment):
                values.append(value)
                if _names_a_secret(name):
                    found |= _forms(value) | _forms(_without_scheme(value))
        level = [unquote(value) for value in values if value]
    return found


def _forms_of_all(values: Iterable[str]) -> set[str]:
    return set().union(*map(_forms, values))


def _pieces(text: str, value_can_start_with: str = "") -> set[str]:
    """What stands between the marks of one part of an address, without the names of values, as "a" and "key" in "a;v=key".

    Nobody can say whether a mark parts two pieces or belongs to a key, as in "v%3Dkey%2Fkey". So each run of a few
    pieces is taken too, of the text as it was given and as it is meant.
    """
    pieces = set()
    for written in {text, unquote(text), unquote(unquote(text))}:
        for mark in (_MARK, _MARK_OR_CODE):
            found = mark.split(written)  # A piece, the mark behind it, the next piece, and so on.
            signs = ["", *map(unquote, found[1::2]), "", ""]
            for number, piece in enumerate(found[::2]):
                before, behind, after = signs[number : number + 3]
                at = 2 * number
                # In "v=key=;w=1" the second "=" fills up the key, and names nothing.
                has_value = "".join(found[at + 2 : at + 3]) or (after and after in value_can_start_with)
                if before == "=" or behind != "=" or not has_value:
                    pieces.update("".join(found[at : at + 2 * count + 1]) for count in range(_PIECES_OF_A_KEY))
    return pieces


def _secrets_of_webhook(address: str) -> Tuple[set[str], set[str]]:
    """All that stands behind the site, the path of it, and each part of both, because any of them can be the key.

    Then those of the parts that go from a page also when they look like a word, where they stand in an address.
    """
    _, path, query, fragment = cut(address)
    behind = path + query + fragment
    parts = path.split("/")
    values = [value if sign else name for name, sign, value in _pairs(query) + _pairs(fragment)]
    in_path = set().union(*map(_pieces, parts))
    pairs = query[1:].split("&") + fragment[1:].split("&")
    in_values = set().union(*(_pieces(pair, value_can_start_with="/?#:@") for pair in pairs))
    whole = [text for one in (behind, path) for text in (one, one.rstrip("/"), one.strip("/"))]
    return (
        _forms_of_all([address if behind.strip("/") else "", *whole, *parts, *values, *in_path, *in_values]),
        _forms_of_all([*values, *in_values, *(piece for piece in in_path if unquote(piece).lower() not in _NO_KEYS)]),
    )


def _looks_like_a_word(part: str) -> bool:
    return len(part) < _LONGER_THAN_A_WORD and part[1:] == part[1:].lower() and not any(sign in _MARKS or sign == "+" or sign.isdigit() for sign in part)


def _is_in_an_address(text: str, start: int, end: int) -> bool:
    """Whether the word there touches a mark of an address, as in "/word", "k=word", "%252Fword", "&#x2F;word" or "word?wait=1".

    A "?", ":" or ";" behind it is one only when more follows, because a sentence has them too.
    """
    if not (_CAN_BE_A_MARK.search(text, max(0, start - 16), start) or _CAN_BE_A_MARK.search(text, end, end + 16)):
        return False
    before = _as_meant(text[max(0, start - 16) : start])
    behind = _as_meant(text[end : end + 16])
    return before[-1:] in {*_MARKS} or re.match(r"[/=&#@]|[?:;][\w/=&%]", behind) is not None


def _as_meant(text: str) -> str:
    """A few characters of a page without the codes of JSON, an address, HTML and Markdown."""
    text = re.sub(r"\\+(?:u00|x)([0-9A-Fa-f]{2})", lambda code: chr(int(code[1], 16)), text)
    # Only a whole code of HTML. html.unescape() also takes the start of "&notify=1" for one.
    text = re.sub(r"&(#\d+|#[xX][0-9A-Fa-f]+|\w+);", lambda code: _character_of(code[0], code[1]), unquote(unquote(text)))
    return re.sub(rf"\\+(?=[{_MARKS}])", "", text)


def _character_of(code: str, name: str) -> str:
    return html.unescape(code) if name.startswith("#") else html5.get(f"{name};", code)


def _ways_to_write(secret: str) -> set[str]:
    """A secret as a page or a program can write it: in an address, in HTML, in Markdown and in JSON."""
    in_addresses = {quote(secret, safe=""), quote(secret, safe="/"), quote_plus(secret)}
    in_addresses |= {re.sub("%..", lambda code: code[0].lower(), text) for text in in_addresses}
    ways = {secret, *in_addresses, *(quote(text, safe="") for text in in_addresses)}
    ways |= {html.escape(text, quote=quotes) for text in ways for quotes in (True, False)}
    ways |= {text.replace("&#x27;", "&#39;").replace("&quot;", "&#34;") for text in ways}
    ways |= {re.sub(r"([_*])", r"\\\1", text) for text in ways}
    for _ in range(2):  # JSON can stand in the text of other JSON, as in a stored result.
        ways |= {text.replace("/", "\\/") for text in ways}
        ways |= {json.dumps(text, ensure_ascii=ascii_only)[1:-1] for text in ways for ascii_only in (True, False)}
    return ways


def _core_of(secret: str) -> str:
    """The longest run of letters and digits. Every way to write the secret keeps it, so a text without it has none of them."""
    return max(re.findall(r"[A-Za-z0-9]+", secret), key=len, default="")


def _fields_of(*models: Type[BaseModel]) -> frozenset[str]:
    return frozenset(name for model in models for name in model.model_fields)


_IN_REQUESTS = _fields_of(ScrapeRequest, CrawlRequest, DistillRequest, FlockRequest, ScrapeOptions)
# The other way to write a field, as a client of Firecrawl does.
_OWN_NAMES = {to_camel(name): name for name in _IN_REQUESTS if "_" in name.strip("_")}
# The fields of a request that take a word of Huginn's own, and those words.
_CHOICES = ("formats", "format", "render_mode", "proxy", "type", "direction")
_CHOSEN = frozenset(
    [choice.value for kind in (OutputFormat, ActionType, ProxyMode) for choice in kind]
    + "auto full starsearch light json jsonl sse up down left right".split()
)
_IN_PAGES = frozenset(ScrapeData.model_fields)
_IN_ITEMS = frozenset(FlockResultItem.model_fields)
_IN_METADATA = frozenset(
    "url source_url url_reported redirected title description language status_code status_code_reported render_mode backend "
    "content_type egress error error_type blocked_by circuit_open notes selector_hints unsupported_formats "
    "pages_without_text page_count reading official_source".split()
)
_IN_CHANGES = frozenset("previous_hash current_hash diff changed".split())
# What Huginn says there in its own words.
_WORDS_IN_METADATA = frozenset("status_code render_mode backend error_type blocked_by unsupported_formats".split())


class GivenAddresses:
    """Takes the secrets in the addresses that a caller gave out of what was read there, before it is stored.

    A value whose name says that it is a secret goes wherever it stands, when it has 8 characters or more.
    So does any user name and password before the site of such an address. A string that is just such an
    address loses all values. Any other value, such as the words of a search, is what the page is about,
    so it stays in the text.

    The path of a webhook goes too, when it has 8 characters or more with its first slash, and each such part
    of it. In what a page says, a part that looks like a word goes only where it touches a mark of an address,
    because "completed" in a sentence is seldom a key.

    hide() is for what a user or a page wrote. The other methods know a record of Huginn. They keep its names
    and its own words, also when a secret is the same word.
    """

    def __init__(self, addresses: Iterable[Any], webhooks: Iterable[Any] = ()):
        webhooks = {webhook for webhook in webhooks if isinstance(webhook, str)}
        given = sorted(webhooks.union(address for address in addresses if isinstance(address, str)), key=len, reverse=True)
        self._shown = {address: without_path(address) if address in webhooks else _without_values(address) for address in given}
        named = set().union(*map(_secrets_of, given))
        in_webhooks, parts = (set().union(*found) for found in zip((set(), set()), *map(_secrets_of_webhook, webhooks)))
        self._in_logs = {secret: _core_of(secret) for secret in named | in_webhooks}
        self._cores = {secret: core for secret, core in self._in_logs.items() if secret in named or not _looks_like_a_word(secret)}
        self._words = {word: _core_of(word) for word in parts if word not in self._cores}
        self._ways = functools.cache(_ways_to_write)  # For this object only, so that no secret stays in the memory.
        self._sites = sorted({site for address in given if (site := parts_of(address).netloc.rpartition("@")[2])})
        self._login = re.compile(rf"(?<=//|\\/)[^/?#\s\"'<>\\]+@(?=(?:{'|'.join(map(re.escape, self._sites))})(?![\w.-]))")

    @classmethod
    def of_request(cls, request: Any, url: Any = None, webhook: Any = None) -> "GivenAddresses":
        """All that a request names, with its webhook, and those that are kept beside it. A stored request can have any shape."""
        request = with_own_names(request)
        urls = request.get("urls")
        return cls([url, request.get("url"), *(urls if isinstance(urls, list) else [])], [webhook, request.get("webhook_url")])

    def hide(self, found: Any) -> Any:
        """The same strings, numbers, lists and dicts without the secrets, also in the names."""
        if isinstance(found, dict):
            return self._hide_in_dict(found)
        if isinstance(found, list):
            return [self.hide(value) for value in found]
        if isinstance(found, str):
            return self._without_secrets_of_a_page(self._shown.get(found, found))
        is_number = isinstance(found, (int, float)) and not isinstance(found, bool)
        return MASK if is_number and str(found) in self._cores else found

    def hide_values(self, record: Any, of_huginn: Iterable[str] = (), **within: Callable[[Any], Any]) -> Any:
        """A record whose names are all Huginn's. The values of those in *of_huginn* stay, and *within* says how to look into others."""
        if not isinstance(record, dict):
            return self.hide(record)
        return {
            name: value if name in of_huginn else within.get(name, self.hide)(value) for name, value in record.items()
        }

    def hide_page(self, page: Any) -> Any:
        """A ScrapeData, as a dict. Its picture is not searched."""
        return self._hide_fields(
            page, _IN_PAGES, ("screenshot",), metadata=self.hide_metadata,
            change_tracking=lambda changes: self._hide_fields(changes, _IN_CHANGES),
        )

    def hide_metadata(self, metadata: Any) -> Any:
        return self._hide_fields(metadata, _IN_METADATA, _WORDS_IN_METADATA)

    def hide_result(self, result: Any) -> Any:
        """The result of a job of any type, with its pages or its data."""

        def each(hide: Callable[[Any], Any]) -> Callable[[Any], Any]:
            return lambda found: [hide(one) for one in found] if isinstance(found, list) else self.hide(found)

        def item(one: Any) -> Any:
            return self._hide_fields(one, _IN_ITEMS, ("error_code",), data=self.hide_page)

        return self.hide_values(result, results=each(item), sources=each(item), pages=each(self.hide_page))

    def hide_request(self, request: Any, keep_webhook: bool = False) -> Dict[str, Any]:
        """The request as it is stored and shown, with Huginn's own names for its fields. Its webhook address is whole or only a site.

        Nothing else is left of one that is nested too deep.
        """
        request = with_own_names(request)
        try:
            masked = self._hide_options(request)
        except RecursionError:
            masked = {}
        if not request.get("webhook_url"):
            return masked
        whole = {**masked, "webhook_url": request["webhook_url"]}
        return whole if keep_webhook else without_webhook(whole)

    def _hide_options(self, options: Any) -> Any:
        """A request or its scrape options. A name or a word of Huginn stays only in its place, and not in the headers of a caller."""
        if not isinstance(options, dict):
            return self.hide(options)

        def record(*models: Type[BaseModel]) -> Callable[[Any], Any]:
            return lambda found: self._hide_fields(found, _fields_of(*models), **choices)

        def actions(found: Any) -> Any:
            return [record(Action)(action) for action in found] if isinstance(found, list) else self.hide(found)

        choices = dict.fromkeys(_CHOICES, self._hide_choice)
        return self._hide_fields(
            _without_sent_values(options), _IN_REQUESTS, **choices,
            actions=actions, scrape_options=self._hide_options, extract=record(DistillOptions), location=record(Location),
        )

    def _hide_choice(self, chosen: Any) -> Any:
        if isinstance(chosen, list):
            return [self._hide_choice(one) for one in chosen]
        return chosen if isinstance(chosen, str) and chosen in _CHOSEN else self.hide(chosen)

    def _hide_fields(self, record: Any, fields: frozenset[str], of_huginn: Iterable[str] = (), **within: Any) -> Any:
        """Like hide_values(), for a record that can have names beside its *fields*."""
        if not isinstance(record, dict):
            return self.hide(record)
        known = {name: value for name, value in record.items() if name in fields}
        others = {name: value for name, value in record.items() if name not in fields}
        return {**self.hide_values(known, of_huginn, **within), **self.hide(others)}

    def hide_in_log(self, text: str) -> str:
        """The text of an error or a summary. It is not what a page says, so an address in it loses all values."""
        return self._without_secrets(self._with_shown_addresses(text), self._in_logs)

    def hide_in_name(self, text: str) -> str:
        """A name that the caller chose. An address in it loses all values, and a word of a webhook's path can stay."""
        return self._without_secrets_of_a_page(self._with_shown_addresses(text))

    def _with_shown_addresses(self, text: str) -> str:
        for address, shown in self._shown.items():
            for before, after in {address: shown, json.dumps(address)[1:-1]: json.dumps(shown)[1:-1]}.items():
                text = text.replace(before, after)
        return text

    def _hide_in_dict(self, found: Dict[Any, Any]) -> Dict[Any, Any]:
        hidden: Dict[Any, Any] = {}
        for name, value in found.items():
            name = shown = self.hide(name)
            number = 2
            while shown in hidden:  # Two addresses can look the same without their secrets.
                shown = f"{name} ({number})"
                number += 1
            hidden[shown] = self.hide(value)
        return hidden

    def _without_secrets_of_a_page(self, text: str) -> str:
        return self._without_secrets(text, self._cores, self._words)

    def _without_secrets(self, text: str, cores: Dict[str, str], words: Optional[Dict[str, str]] = None) -> str:
        """Takes the *cores* out of a text, and the *words* where they stand in an address.

        All are found before one is replaced, because "***" hides what stood beside the next one.
        """
        if any(f"@{site}" in text for site in self._sites):
            text = self._login.sub("", text)
        # One byte for each character, because a page can hold millions of places.
        hidden = bytearray(len(text))
        self._mark(hidden, text, cores)
        self._mark(hidden, text, words or {}, _is_in_an_address)
        shown, end = [], 0
        for place in re.finditer(b"\x01+", hidden):
            shown += [text[end : place.start()], f"/{MASK}" if text[place.start()] == "/" else MASK]
            end = place.end()
        return "".join(shown) + text[end:]

    def _mark(self, hidden: bytearray, text: str, cores: Dict[str, str], fits: Callable[[str, int, int], bool] = lambda *_: True):
        """Plain searches first, because most texts hold no secret and a pattern of all ways to write them is slow."""
        for way in {way for secret, core in cores.items() if core in text for way in self._ways(secret)}:
            start, marks = text.find(way), b"\x01" * len(way)
            while start >= 0:
                if fits(text, start, start + len(way)):
                    hidden[start : start + len(way)] = marks
                start = text.find(way, start + 1)


def with_own_names(request: Any) -> Dict[str, Any]:
    """The request with each field under Huginn's own name for it, also in its scrape options. One of any other shape gives {}.

    Of a field that is there under both names, the other one is left out.
    """
    if not isinstance(request, dict):
        return {}
    named = {name: value for name, value in request.items() if name not in _OWN_NAMES}
    for name, value in request.items():
        if name in _OWN_NAMES and named.get(_OWN_NAMES[name]) is None:
            named[_OWN_NAMES[name]] = value
    if isinstance(named.get("scrape_options"), dict):
        named["scrape_options"] = with_own_names(named["scrape_options"])
    return named


def without_path(address: str) -> str:
    """Only the scheme, host and port of an address. A webhook often has its key in the path."""
    parts = parts_of(address)
    host = parts.netloc.rpartition("@")[2]
    return f"{parts.scheme}://{host}/{MASK}" if host else MASK


def without_webhook(request: Dict[str, Any]) -> Dict[str, Any]:
    """A request that hide_request() gave, with only the site of its webhook."""
    webhook = request.get("webhook_url")
    return {**request, "webhook_url": without_path(webhook)} if webhook else request


def _without_sent_values(request: Dict[str, Any]) -> Dict[str, Any]:
    """The request without the values of headers and cookies, and without typed text.

    The names stay, so that the record still says what was sent along. No list
    of secret headers would be whole: a site can give its key header any name.
    """
    masked = dict(request)
    for field in ("headers", "cookies"):
        if request.get(field):
            masked[field] = dict.fromkeys(request[field], MASK) if isinstance(request[field], dict) else MASK
    # A stored request of an older version can have any shape, and it must not keep the others from being read.
    if isinstance(request.get("actions"), list):
        masked["actions"] = [
            {**action, "text": MASK} if isinstance(action, dict) and action.get("text") else action
            for action in request["actions"]
        ]
    return masked
