"""Release-level evidence that a listing names a resolved edition.

The catalog identifies a book by its title and author. A translated edition is
a different title, so a Polish (or other-language) release cannot be accepted
by fuzzy title similarity. ``edition_resolution`` resolves editions; this
module decides whether one *specific release* names one of them.

Evidence is deliberately explicit and ordered:

* an ISBN or ASIN in the release text,
* the edition title (including the translated title),
* the shared series name plus volume,
* the edition title is only accepted when it is long enough to be meaningful.

Nothing here guesses. A miss returns ``None`` and the release stays
"possible" or "unmatched" in assessment.
"""

from __future__ import annotations

from typing import Any

from app.domain.catalog_titles import parse_title_labels
from app.domain.edition_resolution import title_key
from app.domain.series_identity import position_key

# Resolution confidences that link different-language titles. ``series-volume``
# locates an edition for review but does not prove the file is that edition.
CORROBORATING = frozenset({"isbn", "asin", "original-title", "title"})


def release_names(release: Any) -> list[str]:
    """Names a source wrote for a release, strongest evidence first."""

    names = [
        getattr(release, "title", ""),
        getattr(release, "raw_title", ""),
        getattr(release, "folder_name", ""),
    ]
    names.extend(getattr(item, "name", "") for item in getattr(release, "files", []) or [])
    try:
        names.extend(str(value) for value in (release.details or {}).get("names") or [])
    except AttributeError:
        pass
    return [" ".join(str(value or "").split()) for value in names if str(value or "").strip()]


def match_release(
    names: list[str], resolutions: list[dict[str, Any]] | None
) -> dict[str, Any] | None:
    """Return the resolution this release names, with its match basis.

    A release may spell out a volume ("..., Book 3"). When it does, that volume
    must be the resolved edition's volume: "Dungeon Crawler Carl" is both a
    series and its first book, so a bare title match must not attach book 1's
    Polish edition to a folder holding book 3.
    """

    if not resolutions:
        return None
    haystack = " ".join(title_key(value) for value in names)
    if not haystack.strip():
        return None
    tokens = haystack.split()
    explicit_positions = {
        position_key(labels.sequence)
        for value in names
        if (labels := parse_title_labels(str(value or ""))).sequence
    } - {None}

    def volume_token(value: str, index: str) -> bool:
        cleaned = value.strip(".-_()[]")
        return bool(cleaned) and cleaned.lstrip("0") == index

    for resolution in resolutions:
        if not isinstance(resolution, dict):
            continue
        value_index = position_key(str(resolution.get("series_index") or "").strip())
        if value_index is not None and explicit_positions - {value_index}:
            continue
        isbn = str(resolution.get("isbn") or "").strip()
        if isbn and isbn in haystack:
            return {**resolution, "release_match": "isbn"}
        asin = str(resolution.get("asin") or "").strip()
        if asin and asin.casefold() in haystack:
            return {**resolution, "release_match": "asin"}
        title = title_key(resolution.get("title"))
        if title and len(title) >= 4 and title in haystack:
            return {**resolution, "release_match": "title"}
        series = title_key(resolution.get("series"))
        index = str(resolution.get("series_index") or "").strip()
        if (
            series
            and index
            and series in haystack
            and any(volume_token(token, index) for token in tokens)
        ):
            return {**resolution, "release_match": "series-volume"}
    return None


def resolution_language(resolution: dict[str, Any]) -> str | None:
    """Language is evidence only when the release itself matched the edition."""

    if resolution.get("confidence") != "corroborated":
        return None
    if resolution.get("release_match") not in {"title", "isbn", "asin"}:
        return None
    return str(resolution.get("language") or "").strip() or None


def attach(release: Any, resolutions: list[dict[str, Any]] | None) -> Any:
    """Return a copy carrying edition evidence; never rename the release."""

    resolution = match_release(release_names(release), resolutions)
    if resolution is None:
        return release
    details = {**(getattr(release, "details", None) or {}), "edition_resolution": resolution}
    language = getattr(release, "language", None)
    if not language:
        language = resolution_language(resolution)
        if language:
            details["language_basis"] = "edition_resolution"
    return release.model_copy(update={"details": details, "language": language})
