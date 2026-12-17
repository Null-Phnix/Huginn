"""Turn country, language and time range into what each search engine's address takes.

Only options that were seen to change the results are used (checked 2026-12-16):

- DuckDuckGo: ``kl`` for a region and ``df`` for a time range. Its help page
  lists ``kl``, and its own search form offers both.
- Bing: the ``filters`` value of its own "Past week" links. It needs FORM too.
  ``cc`` and ``mkt`` gave an empty page, ``setlang`` changed only Bing's own
  words, and a fixed range of dates let newer pages through.
- Brave: none. It hides the addresses of its results, so nothing can be checked.

What an engine cannot do is named in the answer, with the reason.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from .models import IgnoredSearchFilter

# DuckDuckGo's regions, by country and language. The first one is used when the
# caller names no language.
_DDG_REGIONS: dict[str, dict[str, str]] = {
    "ar": {"es": "ar-es"},
    "at": {"de": "at-de"},
    "au": {"en": "au-en"},
    "be": {"nl": "be-nl", "fr": "be-fr"},
    "bg": {"bg": "bg-bg"},
    "br": {"pt": "br-pt"},
    "ca": {"en": "ca-en", "fr": "ca-fr"},
    "ch": {"de": "ch-de", "fr": "ch-fr"},
    "cl": {"es": "cl-es"},
    "cn": {"zh": "cn-zh"},
    "co": {"es": "co-es"},
    "cz": {"cs": "cz-cs"},
    "de": {"de": "de-de"},
    "dk": {"da": "dk-da"},
    "ee": {"et": "ee-et"},
    "es": {"es": "es-es", "ca": "es-ca"},
    "fi": {"fi": "fi-fi"},
    "fr": {"fr": "fr-fr"},
    "gb": {"en": "uk-en"},
    "gr": {"el": "gr-el"},
    "hk": {"zh": "hk-tzh"},
    "hr": {"hr": "hr-hr"},
    "hu": {"hu": "hu-hu"},
    "id": {"en": "id-en"},
    "ie": {"en": "ie-en"},
    "il": {"en": "il-en"},
    "in": {"en": "in-en"},
    "is": {"is": "is-is"},
    "it": {"it": "it-it"},
    "jp": {"ja": "jp-jp"},
    "kr": {"ko": "kr-kr"},
    "lt": {"lt": "lt-lt"},
    "lv": {"lv": "lv-lv"},
    "mx": {"es": "mx-es"},
    "my": {"en": "my-en"},
    "nl": {"nl": "nl-nl"},
    "no": {"no": "no-no"},
    "nz": {"en": "nz-en"},
    "pe": {"es": "pe-es"},
    "ph": {"en": "ph-en"},
    "pk": {"en": "pk-en"},
    "pl": {"pl": "pl-pl"},
    "pt": {"pt": "pt-pt"},
    "ro": {"ro": "ro-ro"},
    "ru": {"ru": "ru-ru"},
    "sa": {"ar": "xa-ar"},
    "se": {"sv": "se-sv"},
    "sg": {"en": "sg-en"},
    "si": {"sl": "sl-sl"},
    "sk": {"sk": "sk-sk"},
    "th": {"en": "th-en"},
    "tr": {"tr": "tr-tr"},
    "tw": {"zh": "tw-tzh"},
    "ua": {"uk": "ua-uk"},
    "us": {"en": "us-en", "es": "us-es"},
    "vn": {"en": "vn-en"},
    "za": {"en": "za-en"},
}

_PERIODS = {"d": "day", "w": "week", "m": "month", "y": "year"}
_BING_PERIODS = {"day": "ez1", "week": "ez2", "month": "ez3"}
_GOOGLE_RANGE = re.compile(r"cdr:1,cd_min:(\d{1,2})/(\d{1,2})/(\d{4}),cd_max:(\d{1,2})/(\d{1,2})/(\d{4})")
_ISO_RANGE = re.compile(r"(\d{4}-\d\d-\d\d)\.\.(\d{4}-\d\d-\d\d)")
_SECONDS_PER_DAY = 86_400


@dataclass(frozen=True)
class SearchFilters:
    """What the caller asked for. An empty text counts as not asked."""

    country: Optional[str] = None
    language: Optional[str] = None
    time_range: Optional[str] = None


@dataclass
class EngineFilters:
    """What one engine can do with the filters: address options, and the rest by name."""

    params: dict[str, str] = field(default_factory=dict)
    applied: list[str] = field(default_factory=list)
    ignored: list[IgnoredSearchFilter] = field(default_factory=list)

    def ignore(self, name: str, value: Optional[str], reason: str) -> None:
        if value:
            self.ignored.append(IgnoredSearchFilter(name=name, value=value, reason=reason))


def _time_range(text: str) -> Optional[str | tuple[date, date]]:
    """A period ("day", "week", "month", "year"), two dates, or None when not understood.

    Takes Google's ``tbs`` values, as Firecrawl does, the plain words, and
    ``2026-01-01..2026-01-31``.
    """
    text = text.strip().lower()
    short = text.removeprefix("qdr:")
    if short in _PERIODS:
        return _PERIODS[short]
    if text in _PERIODS.values():
        return text
    try:
        if match := _ISO_RANGE.fullmatch(text):
            start, end = date.fromisoformat(match[1]), date.fromisoformat(match[2])
        elif match := _GOOGLE_RANGE.fullmatch(text):
            month, day, year, last_month, last_day, last_year = map(int, match.groups())
            start, end = date(year, month, day), date(last_year, last_month, last_day)
        else:
            return None
    except ValueError:  # 2026-02-30
        return None
    return (start, end) if start <= end else None


def _for_duckduckgo(filters: SearchFilters, plan: EngineFilters) -> None:
    country = (filters.country or "").strip().lower()
    language = re.split(r"[-_]", (filters.language or "").strip().lower())[0]
    regions = _DDG_REGIONS.get("gb" if country == "uk" else country)
    if regions:
        plan.params["kl"] = regions.get(language) or next(iter(regions.values()))
        plan.applied.append("country")
        if language in regions:
            plan.applied.append("language")
        else:
            plan.ignore(
                "language",
                filters.language,
                f"duckduckgo offers this country only in: {', '.join(regions)}",
            )
    else:
        plan.ignore("country", filters.country, "duckduckgo has no such region. Use a two-letter country code")
        plan.ignore("language", filters.language, "duckduckgo takes a language only together with a country it knows")
    if filters.time_range:
        wanted = _time_range(filters.time_range)
        if isinstance(wanted, str):
            plan.params["df"] = wanted[0]
        elif wanted:
            plan.params["df"] = f"{wanted[0]}..{wanted[1]}"
        _note_time_range(filters.time_range, "df" in plan.params, "not a time range Huginn knows", plan)


def _for_bing(filters: SearchFilters, plan: EngineFilters) -> None:
    for name, value in (("country", filters.country), ("language", filters.language)):
        plan.ignore(name, value, f"bing has no address option for {name} that works")
    if not filters.time_range:
        return
    wanted = _time_range(filters.time_range)
    code = None
    reason = "not a time range Huginn knows"
    if wanted == "year":
        today = int(time.time()) // _SECONDS_PER_DAY
        code = f"ez5_{today - 365}_{today}"
    elif isinstance(wanted, str):
        code = _BING_PERIODS[wanted]
    elif wanted:
        reason = "bing lets pages from outside a fixed range of dates through"
    if code:
        plan.params.update(filters=f'ex1:"{code}"', FORM="000017")
    _note_time_range(filters.time_range, code is not None, reason, plan)


def _note_time_range(value: str, applied: bool, reason: str, plan: EngineFilters) -> None:
    if applied:
        plan.applied.append("time_range")
    else:
        plan.ignore("time_range", value, reason)


def _for_brave(filters: SearchFilters, plan: EngineFilters) -> None:
    for name in ("country", "language", "time_range"):
        plan.ignore(name, getattr(filters, name), "Huginn cannot check that brave keeps to it")


_ENGINES = {"duckduckgo": _for_duckduckgo, "bing": _for_bing, "brave": _for_brave}


def filters_for(engine: str, filters: SearchFilters) -> EngineFilters:
    """What *engine* can do with *filters*."""
    plan = EngineFilters()
    _ENGINES[engine](filters, plan)
    return plan
