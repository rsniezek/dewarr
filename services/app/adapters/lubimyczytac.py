"""Polish editions from Lubimy Czytać, read through its ABS metadata provider.

Dewarr's catalog knows English works; chomikuj is a Polish source. This client
only *observes* Polish editions — it never renames or rewrites a work. The
resolver in ``domain.edition_resolution`` decides what a match means, and the
assessment layer decides whether a source release is that book.

The provider (lakafior/lubimyczytac-abs) searches ``/search?query=&author=`` and
answers ABS-shaped matches. Two properties matter here:

* series and volume come back (``series: [{series, sequence}]``) and are how
  chomikuj names its folders;
* the translated title is a *different* title. The original title is the only
  field that links an English work to a Polish edition, so it is read when the
  provider exposes it (``originalTitle``) and stays visible on the edition
  instead of being folded into the title.

The provider scrapes one page per match (up to 20) and caches for ten minutes,
so callers must cache per work and stay fail-open.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.http import JsonEndpoint

MAX_EDITIONS = 20
SEARCH_TIMEOUT = 90

# The provider reports LC's language names/codes; dewarr uses ISO 639-1.
LANGUAGE_CODES = {
    "pol": "pl",
    "polish": "pl",
    "polski": "pl",
    "eng": "en",
    "english": "en",
    "angielski": "en",
    "ger": "de",
    "deu": "de",
    "german": "de",
    "niemiecki": "de",
}


class LubimyCzytacEdition(BaseModel):
    source: Literal["lubimyczytac"] = "lubimyczytac"
    external_id: str | None = None
    title: str = Field(min_length=1)
    subtitle: str | None = None
    # Set when LC lists "Tytuł oryginału"; the only cross-language title link.
    original_title: str | None = None
    authors: list[str] = Field(default_factory=list)
    series: str | None = None
    series_index: str | None = None
    isbn: str | None = None
    asin: str | None = None
    language: str | None = None
    language_code: str | None = None
    # Polish blurb from the provider; used for a Polish library import instead
    # of the English catalog description.
    description: str | None = Field(default=None, max_length=60000)
    medium: Literal["audio", "ebook"] | None = None
    similarity: float | None = None


def language_code(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in LANGUAGE_CODES:
        return LANGUAGE_CODES[text]
    return text[:2] if len(text) == 2 else None


def _authors(value: Any) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return []
    return [part.strip() for part in re.split(r",|;|\s&\s|\band\b", text) if part.strip()]


def _isbn(value: Any) -> str | None:
    text = re.sub(r"[^0-9Xx]", "", str(value or "")).upper()
    # The provider uses "0" to mean "high similarity but no ISBN".
    return text if len(text) in {10, 13} else None


def _series(value: Any) -> tuple[str | None, str | None]:
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and str(item.get("series") or "").strip():
                return str(item["series"]).strip(), (
                    str(item["sequence"]).strip() if item.get("sequence") else None
                )
    if isinstance(value, dict):
        name = str(value.get("series") or value.get("name") or "").strip()
        if name:
            return name, (str(value.get("sequence") or value.get("position") or "").strip() or None)
    return None, None


def _medium(value: Any) -> Literal["audio", "ebook"] | None:
    text = str(value or "").strip().lower()
    if text in {"audiobook", "audio", "sluchowisko", "słuchowisko"}:
        return "audio"
    if text in {"book", "ebook", "ksiazka", "książka"}:
        return "ebook"
    return None


def editions_from_payload(
    payload: Any, *, medium: str | None = None, limit: int = MAX_EDITIONS
) -> list[LubimyCzytacEdition]:
    """Parse an ABS-provider search response. Malformed matches are skipped."""

    if not isinstance(payload, dict):
        return []
    if "error" in payload and not payload.get("matches"):
        raise AdapterError(
            FailureKind.PARSER, "Lubimy Czytać returned an error instead of matches."
        )
    editions: list[LubimyCzytacEdition] = []
    # "all" is the search's "no preference" sentinel; treating it as a medium
    # name filtered every parsed edition out and looked like "no Polish book".
    wanted = medium if medium in {"audio", "ebook"} else None
    for item in payload.get("matches") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        parsed_medium = _medium(item.get("type"))
        if wanted and parsed_medium and parsed_medium != wanted:
            continue
        series, series_index = _series(item.get("series"))
        similarity = item.get("similarity")
        editions.append(
            LubimyCzytacEdition(
                external_id=(str(item["external_id"]).strip() if item.get("external_id") else None),
                title=title,
                subtitle=str(item.get("subtitle") or "").strip() or None,
                original_title=(
                    str(
                        item.get("originalTitle")
                        or item.get("original_title")
                        or item.get("titleOriginal")
                        or ""
                    ).strip()
                    or None
                ),
                authors=_authors(item.get("author")),
                series=series,
                series_index=series_index,
                isbn=_isbn(item.get("isbn")),
                asin=str(item.get("asin") or "").strip() or None,
                language=str(item.get("language") or "").strip() or None,
                language_code=language_code(item.get("language")),
                description=str(item.get("description") or "").strip() or None,
                medium=parsed_medium,
                similarity=(
                    float(similarity)
                    if isinstance(similarity, (int, float)) and not isinstance(similarity, bool)
                    else None
                ),
            )
        )
        if len(editions) >= limit:
            break
    return editions


class LubimyCzytacClient(JsonEndpoint):
    """Search a Lubimy Czytać ABS provider. The token is presence-checked only."""

    async def search(
        self, *, title: str, author: str = "", medium: str | None = None
    ) -> list[LubimyCzytacEdition]:
        body = await self.request(
            "GET",
            "search",
            params={"query": title, "author": author or None},
            timeout_seconds=SEARCH_TIMEOUT,
            response_label="Lubimy Czytać response",
        )
        return editions_from_payload(body, medium=medium)
