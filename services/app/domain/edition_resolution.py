"""Link an English catalog work to Polish editions — as evidence, never a rename.

Dewarr identifies a book by normalized title and author (``identity.work_key``)
and ``release_profiles.assess_release`` refuses to treat a translated title as
the same title. That is deliberate: silently swapping "The Lotus War" for
"Wojna Lotosowa" would make every later step unauditable.

So this module resolves Polish editions and returns two things:

* **extra search queries** (Polish volume title, Polish series name) that the
  source layer can run in addition to the English query, and
* **resolution evidence** that a source release carries when it *is* one of
  those editions (``details["edition_resolution"]``), so assessment can accept
  it on explicit grounds instead of fuzzy title similarity.

Corroboration is conservative and fails closed. A match needs author overlap
plus one of: ISBN/ASIN shared with the work, the LC original title equal to the
work title, an identical (untranslated) title, or — weakest — the same series
name and volume. The original title is the only general link between an English
work and a Polish edition; the Lubimy Czytać provider must expose it (it is
``originalTitle`` in the provider's match payload).
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from app.adapters.contracts import AdapterError
from app.adapters.lubimyczytac import LubimyCzytacClient, LubimyCzytacEdition
from app.domain.catalog_titles import credit_key, identity_authors
from app.domain.release_profiles import identifier_values
from app.domain.title_matching import words

MAX_QUERIES = 3
# The provider scrapes Lubimy Czytać, so a resolved work is reused instead of
# re-scraped on every source search (a search can be repeated within minutes).
CACHE_TTL_SECONDS = 12 * 3600
CACHE_MAX_ENTRIES = 256
_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
# A work resolves to volumes of one series, so two volume titles plus the
# series name are enough; more titles would only crowd out the series query.
MAX_TITLE_QUERIES = 2
PROVIDER = "lubimyczytac"

MatchedBy = Literal["isbn", "asin", "original-title", "title", "series-volume"]
# isbn/asin/original-title/title are cross-language evidence; series-volume is
# only trustworthy when the series name happens to be shared.
CORROBORATING = frozenset({"isbn", "asin", "original-title", "title"})


@dataclass(frozen=True)
class EditionMatch:
    edition: LubimyCzytacEdition
    matched_by: MatchedBy

    @property
    def confident(self) -> bool:
        return self.matched_by in CORROBORATING


def title_key(value: Any) -> str:
    return " ".join(words(str(value or "")))


def _author_keys(values: list[str]) -> set[str]:
    kept, _credits = identity_authors([str(value) for value in values if value])
    return {credit_key(value) for value in kept} - {""}


def _work_identifiers(work: dict[str, Any]) -> set[str]:
    values = work.get("identifiers") or []
    if isinstance(values, (str, int)):
        values = [values]
    found: set[str] = set()
    for value in values:
        found |= identifier_values(str(value))
    for key in ("isbn", "asin"):
        if work.get(key):
            found |= identifier_values(str(work[key]))
    return found


def _work_series(work: dict[str, Any]) -> list[tuple[str, str]]:
    """Series name + volume pairs the caller assembled from the catalog."""

    raw = work.get("series") or []
    if isinstance(raw, dict):
        raw = [raw]
    pairs: list[tuple[str, str]] = []
    for entry in raw:
        if isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("series") or "").strip()
            position = entry.get("position") or entry.get("sequence") or entry.get("index")
            volume = str(position).strip() if position not in (None, "") else ""
        else:
            name, volume = str(entry).strip(), ""
        if name:
            pairs.append((title_key(name), volume))
    return pairs


def _volume(value: Any) -> str:
    text = str(value or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    stripped = text.lstrip("0")
    return stripped or ("0" if text else "")


def match_editions(work: dict[str, Any], editions: list[LubimyCzytacEdition]) -> list[EditionMatch]:
    work_authors = _author_keys(list(work.get("authors") or []))
    if not work_authors:
        return []  # A title alone cannot identify a book.
    identifiers = _work_identifiers(work)
    work_title = title_key(work.get("title"))
    series = _work_series(work)

    matches: list[EditionMatch] = []
    for edition in editions:
        if not (_author_keys(edition.authors) & work_authors):
            continue
        matched_by: MatchedBy | None = None
        isbn = edition.isbn or ""
        asin = edition.asin or ""
        if isbn and identifier_values(isbn) & identifiers:
            matched_by = "isbn"
        elif asin and identifier_values(asin) & identifiers:
            matched_by = "asin"
        elif edition.original_title and title_key(edition.original_title) == work_title:
            matched_by = "original-title"
        elif title_key(edition.title) == work_title:
            matched_by = "title"
        elif edition.series and edition.series_index:
            name = title_key(edition.series)
            volume = _volume(edition.series_index)
            if any(
                name == known and volume and volume == _volume(position)
                for known, position in series
            ):
                matched_by = "series-volume"
        if matched_by:
            matches.append(EditionMatch(edition=edition, matched_by=matched_by))
    return matches


def edition_details(match: EditionMatch, work: dict[str, Any]) -> dict[str, Any]:
    """The evidence a source release carries into assessment and the UI."""

    edition = match.edition
    return {
        "provider": PROVIDER,
        "external_id": edition.external_id,
        "title": edition.title,
        "original_title": edition.original_title,
        "authors": edition.authors,
        "series": edition.series,
        "series_index": edition.series_index,
        "isbn": edition.isbn,
        "asin": edition.asin,
        "language": edition.language_code or "pl",
        "description": edition.description,
        "matched_by": match.matched_by,
        "confidence": "corroborated" if match.confident else "possible",
        "work_title": str(work.get("title") or ""),
    }


def edition_queries(
    work: dict[str, Any],
    matches: list[EditionMatch],
    *,
    primary_author: str = "",
) -> list[dict[str, Any]]:
    """Extra source queries to run next to the English one, bounded and deduped."""

    queries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(kind: str, value: str, evidence: dict[str, Any]) -> None:
        text = " ".join(str(value or "").split())
        key = text.casefold()
        if not text or key in seen or len(queries) >= MAX_QUERIES:
            return
        seen.add(key)
        queries.append(
            {
                "key": f"edition:{kind}:{len(queries)}",
                "kind": "edition",
                "query": text,
                "evidence": [{"provider": PROVIDER, "kind": kind, **evidence}],
            }
        )

    for match in matches[:MAX_TITLE_QUERIES]:
        add(
            "title",
            match.edition.title,
            {"external_id": match.edition.external_id, "matched_by": match.matched_by},
        )
    for match in matches:
        if match.edition.series:
            add(
                "series",
                match.edition.series,
                {"external_id": match.edition.external_id, "matched_by": match.matched_by},
            )
    if not matches and primary_author:
        # Fail-open: the author name survives translation, so it still finds
        # something to inspect in a Polish source.
        add("author", primary_author, {"reason": "no corroborated edition"})
    return queries


async def plan(
    client: LubimyCzytacClient,
    work: dict[str, Any],
    *,
    medium: str | None = None,
) -> dict[str, Any]:
    """Resolve a work to Polish editions, fail-open, without raising.

    ``work`` needs ``title``, ``authors`` and optionally ``identifiers`` and
    ``series`` (``[{"name": ..., "position": ...}]`` from the catalog).
    """

    title = str(work.get("title") or "").strip()
    authors = [str(value).strip() for value in work.get("authors") or [] if str(value).strip()]
    kept, _credits = identity_authors(authors)
    primary = kept[0] if kept else ""

    warnings: list[str] = []
    editions: list[LubimyCzytacEdition] = []
    seen: set[tuple[str, str, str]] = set()
    failed = False

    attempts: list[tuple[str, str]] = []
    if title:
        attempts.append((title, primary))
    if primary:
        attempts.append((primary, primary))

    for query, author in attempts:
        try:
            # Identity, not format. A Polish translation of the work exists even
            # when the Lubimy Czytać edition is print or ebook, and filtering by
            # the release medium hid every Polish title for audiobook searches.
            found = await client.search(title=query, author=author, medium=None)
        except AdapterError as error:
            failed = True
            warnings.append(f'Lubimy Czytać lookup for "{query}" failed: {error}')
            break
        for edition in found:
            key = (title_key(edition.title), edition.series_index or "", edition.isbn or "")
            if key in seen:
                continue
            seen.add(key)
            editions.append(edition)
        if match_editions(work, editions):
            break

    matches = match_editions(work, editions)
    if not matches:
        warnings.append(
            "No Polish edition could be corroborated; an ISBN/ASIN or the original "
            "title of a Lubimy Czytać edition is required."
        )
    return {
        "work_title": title,
        "failed": failed,
        "matches": [edition_details(match, work) for match in matches],
        "queries": edition_queries(work, matches, primary_author=primary),
        "warnings": warnings,
    }


def cache_key(work: dict[str, Any], medium: str | None) -> tuple[str, str]:
    return (
        "|".join(
            [
                title_key(work.get("title")),
                ",".join(sorted(credit_key(str(author)) for author in work.get("authors") or [])),
                ",".join(sorted(str(value) for value in work.get("identifiers") or [])),
                ",".join(
                    f"{title_key(item.get('name'))}:{item.get('position')}"
                    for item in work.get("series") or []
                    if isinstance(item, dict)
                ),
            ]
        ),
        str(medium or ""),
    )


def clear_cache() -> None:
    _CACHE.clear()


async def cached_plan(
    work: dict[str, Any],
    medium: str | None,
    load: Callable[[], Awaitable[dict[str, Any]]],
    *,
    ttl: float = CACHE_TTL_SECONDS,
    now: Callable[[], float] = time.monotonic,
    cacheable: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Reuse a resolved work for ``ttl`` seconds; never cache a failed load."""

    key = cache_key(work, medium)
    current = now()
    entry = _CACHE.get(key)
    if entry is not None and current - entry[0] < ttl:
        return entry[1]
    result = await load()
    if cacheable is not None and not cacheable(result):
        # A provider outage must not pin "no Polish edition" for half a day.
        return result
    if len(_CACHE) >= CACHE_MAX_ENTRIES:
        for stale in [item for item, (stamp, _) in _CACHE.items() if current - stamp >= ttl]:
            _CACHE.pop(stale, None)
        while len(_CACHE) >= CACHE_MAX_ENTRIES:
            _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = (current, result)
    return result
