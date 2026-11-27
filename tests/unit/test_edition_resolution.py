"""English work -> Polish edition evidence, and the assessment that consumes it."""

from datetime import UTC, datetime

import pytest

from app.adapters.abs_editions import AbsEdition
from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.direct import DirectFile, DirectRelease
from app.adapters.direct import release_from_result as _direct_release_from_result
from app.adapters.source_releases import RELEASE_TYPES, SOURCE_NAMES, release_value
from app.domain.edition_resolution import (
    MAX_QUERIES,
    EditionMatch,
    edition_details,
    match_editions,
    plan,
)
from app.domain.release_profiles import ReleasePreferences, assess_release

WORK = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}


def release_from_result(result, *, resolutions=None, observed_at):
    return _direct_release_from_result(
        result,
        provider="generic",
        resolutions=resolutions,
        observed_at=observed_at,
    )


def edition(**overrides) -> AbsEdition:
    base = {
        "title": "Bratobójca",
        "authors": ["Jay Kristoff"],
        "series": "Wojna Lotosowa",
        "series_index": "2",
        "language_code": "pl",
        "medium": "ebook",
    }
    base.update(overrides)
    return AbsEdition(**base)


def test_an_english_title_alone_never_matches_a_translated_edition() -> None:
    assert match_editions(WORK, [edition(original_title=None, isbn=None)]) == []


def test_the_original_title_is_the_general_link() -> None:
    matches = match_editions(WORK, [edition(original_title="Kinslayer")])
    assert [match.matched_by for match in matches] == ["original-title"]
    assert matches[0].confident is True


def test_author_overlap_is_required_even_with_the_original_title() -> None:
    assert (
        match_editions(WORK, [edition(original_title="Kinslayer", authors=["Someone Else"])]) == []
    )
    # A cast credit listed as an author is not an identity author.
    assert match_editions(WORK, [edition(original_title="Kinslayer", authors=["Full Cast"])]) == []


def test_isbn_and_untranslated_titles_also_corroborate() -> None:
    work = {
        "title": "Kinslayer",
        "authors": ["Jay Kristoff"],
        "identifiers": ["978-83-8318-539-2"],
    }
    assert [m.matched_by for m in match_editions(work, [edition(isbn="9788383185392")])] == ["isbn"]

    shared = {"title": "Red Rising", "authors": ["Pierce Brown"]}
    same_title = edition(
        title="Red Rising", authors=["Pierce Brown"], series=None, series_index=None
    )
    assert [m.matched_by for m in match_editions(shared, [same_title])] == ["title"]


def test_shared_series_and_volume_is_only_a_possible_match() -> None:
    work = {
        "title": "Kinslayer",
        "authors": ["Jay Kristoff"],
        "series": [{"name": "Wojna Lotosowa", "position": "2"}],
    }
    matches = match_editions(work, [edition()])
    assert [m.matched_by for m in matches] == ["series-volume"]
    assert matches[0].confident is False


class FakeCatalog:
    """Minimal AbsEditionClient stand-in: records queries, returns payloads."""

    def __init__(self, editions=None, fail=None):
        self.calls: list[tuple[str, str]] = []
        self.mediums: list[str | None] = []
        self.editions = editions or []
        self.fail = fail

    async def search(self, *, title, author="", medium=None):
        self.calls.append((title, author))
        self.mediums.append(medium)
        if self.fail:
            raise AdapterError(FailureKind.UNAVAILABLE, self.fail)
        return (
            self.editions
            if medium is None
            else [item for item in self.editions if item.medium == medium]
        )


async def test_plan_returns_polish_queries_and_resolution_evidence() -> None:
    catalog = FakeCatalog([edition(original_title="Kinslayer")])
    result = await plan(catalog, WORK)

    assert [match["matched_by"] for match in result["matches"]] == ["original-title"]
    assert result["matches"][0]["confidence"] == "corroborated"
    assert result["queries"][0] == {
        "key": "edition:title:0",
        "kind": "edition",
        "query": "Bratobójca",
        "evidence": [
            {
                "provider": "custom",
                "kind": "title",
                "external_id": None,
                "matched_by": "original-title",
            }
        ],
        "language": "pl",
    }
    assert [query["query"] for query in result["queries"]] == ["Bratobójca", "Wojna Lotosowa"]
    assert catalog.calls == [("Kinslayer", "Jay Kristoff")]


async def test_queries_are_bounded_and_deduped() -> None:
    editions = [
        edition(title=f"Tom {index}", original_title="Kinslayer", series="Wojna Lotosowa")
        for index in range(1, 6)
    ]
    catalog = FakeCatalog(editions)
    result = await plan(catalog, WORK)

    queries = [query["query"] for query in result["queries"]]
    assert len(queries) == MAX_QUERIES
    assert queries == ["Tom 1", "Tom 2", "Wojna Lotosowa"]
    assert len(set(queries)) == len(queries)


async def test_plan_fails_open_with_an_author_query_and_a_warning() -> None:
    catalog = FakeCatalog(fail="provider is down")
    result = await plan(catalog, WORK)

    assert result["matches"] == []
    assert result["warnings"] and "provider is down" in result["warnings"][0]
    # The author name survives translation, so the source still gets a query.
    assert [query["query"] for query in result["queries"]] == ["Jay Kristoff"]


async def test_plan_warns_when_nothing_can_be_corroborated() -> None:
    result = await plan(FakeCatalog([edition(original_title=None, isbn=None)]), WORK)
    assert result["matches"] == []
    assert "No alternate-language edition could be corroborated" in result["warnings"][0]


def sidecar_release(resolution: dict | None = None) -> DirectRelease:
    details = {
        "source_id": "folder:12196866:1783",
        "folder_id": "1783",
        "folder_name": "Wojna Lotosowa",
        "account_id": "12196866",
        "files": [
            {
                "file_id": "1",
                "name": "Wojna Lotosowa-02.Bratobójca - Jay Kristoff.epub",
                "size_bytes": 10,
            }
        ],
    }
    if resolution:
        details["edition_resolution"] = resolution
        details["language_basis"] = "edition_resolution"
    return DirectRelease(
        provider="generic",
        source_id="folder:12196866:1783",
        raw_title="Wojna Lotosowa",
        title="Wojna Lotosowa",
        observed_at=datetime.now(UTC),
        folder_id="1783",
        folder_name="Wojna Lotosowa",
        account_id="12196866",
        medium="ebook",
        formats=["epub"],
        language="pl" if resolution else None,
        files=[DirectFile(file_id="1", name="02.epub", size_bytes=10)],
        details=details,
    )


def resolution(**overrides) -> dict:
    base = {
        "provider": "custom:regional",
        "title": "Bratobójca",
        "original_title": "Kinslayer",
        "authors": ["Jay Kristoff"],
        "series": "Wojna Lotosowa",
        "series_index": "2",
        "language": "pl",
        "matched_by": "original-title",
        "confidence": "corroborated",
        "release_match": "title",
    }
    base.update(overrides)
    return base


def test_a_polish_title_without_resolution_is_unmatched() -> None:
    assessment = assess_release(sidecar_release(), WORK, ReleasePreferences())
    assert assessment.identity == "unmatched"
    assert any("does not corroborate" in line for line in assessment.explanation)


def test_a_corroborated_edition_is_accepted_and_explained() -> None:
    assessment = assess_release(sidecar_release(resolution()), WORK, ReleasePreferences())
    assert assessment.identity == "corroborated"
    assert not assessment.blocked
    assert any("Resolved to the edition" in line for line in assessment.explanation)
    assert any("Confirm the source folder" in line for line in assessment.review)
    assert "Language taken from the resolved edition (PL)" in assessment.explanation


def test_a_shared_series_only_reaches_possible() -> None:
    assessment = assess_release(
        sidecar_release(resolution(matched_by="series-volume", confidence="possible")),
        WORK,
        ReleasePreferences(),
    )
    assert assessment.identity == "possible"


def test_a_resolution_for_another_author_does_not_corroborate() -> None:
    assessment = assess_release(
        sidecar_release(resolution(authors=["Someone Else"])), WORK, ReleasePreferences()
    )
    assert assessment.identity == "unmatched"


def test_direct_releases_are_not_blocked_for_lacking_a_torrent() -> None:
    assessment = assess_release(sidecar_release(resolution()), WORK, ReleasePreferences())
    assert "No supported torrent or NZB file is available" not in assessment.blocked


def test_a_direct_release_without_a_file_list_is_blocked() -> None:
    release = sidecar_release(resolution()).model_copy(update={"files": []})
    assessment = assess_release(release, WORK, ReleasePreferences())
    assert "The direct source did not return a downloadable file list" in assessment.blocked


def test_search_results_become_releases_with_the_resolution_attached() -> None:
    result = {
        "source_id": "folder:12196866:1783",
        "title": "Wojna Lotosowa",
        "folder_id": "1783",
        "folder_name": "Wojna Lotosowa",
        "account_id": "12196866",
        "file_type": "epub",
        "size_bytes": 4340 * 1024,
        "size_exact": False,
        "files": [
            {
                "file_id": "9969811816",
                "name": "Wojna Lotosowa-02.Bratobójca - Jay Kristoff",
                "size_bytes": 4340 * 1024,
                "size_exact": False,
            }
        ],
    }
    release = release_from_result(result, resolutions=[resolution()], observed_at=datetime.now(UTC))
    assert release.title == "Wojna Lotosowa"
    assert release.protocol == "direct"
    assert release.medium == "ebook"
    assert release.formats == ["epub"]
    assert release.details["edition_resolution"]["title"] == "Bratobójca"
    assert release.details["language_basis"] == "edition_resolution"
    assert release.size_exact is False
    assert "estimates" in (release.limitation or "")

    unmatched = release_from_result(result, observed_at=datetime.now(UTC))
    assert "edition_resolution" not in unmatched.details


def test_a_series_and_zero_padded_volume_attach_the_resolution() -> None:
    result = {
        "source_id": "folder:12196866:1783",
        "title": "Wojna Lotosowa",
        "folder_id": "1783",
        "account_id": "12196866",
        "files": [
            {
                "file_id": "1",
                "name": "Wojna Lotosowa-02.Bratobójca - Jay Kristoff",
                "size_bytes": 10,
            }
        ],
    }
    series_only = release_from_result(
        result,
        resolutions=[
            resolution(title="Nieistotny tytuł", matched_by="series-volume", confidence="possible")
        ],
        observed_at=datetime.now(UTC),
    )
    assert series_only.details["edition_resolution"]["matched_by"] == "series-volume"

    wrong_volume = release_from_result(
        result,
        resolutions=[resolution(title="Nieistotny tytuł", series_index="3")],
        observed_at=datetime.now(UTC),
    )
    assert "edition_resolution" not in wrong_volume.details


def test_an_explicit_other_volume_blocks_a_same_title_edition() -> None:
    # "Dungeon Crawler Carl" names both the series and its first book, so a bare
    # title match attached book 1's Polish edition to a folder holding book 3.
    result = {
        "source_id": "folder:1513311:963",
        "title": "Dungeon Crawler Carl",
        "folder_name": "Dungeon Crawler Carl",
        "files": [
            {
                "file_id": "1",
                "name": "The Dungeon Anarchist's Cookbook Dungeon Crawler Carl, Book 3",
                "size_bytes": 10,
            }
        ],
    }
    release = release_from_result(
        result,
        resolutions=[
            resolution(
                title="Dungeon Crawler Carl",
                series="Dungeon Crawler Carl",
                series_index="1",
            )
        ],
        observed_at=datetime.now(UTC),
    )

    assert "edition_resolution" not in release.details


def test_the_direct_release_type_is_registered() -> None:
    from app.adapters.direct import DirectRelease

    assert RELEASE_TYPES["direct"] is DirectRelease
    assert SOURCE_NAMES["direct"] == "Direct sidecar"
    snapshot = sidecar_release(resolution()).model_dump(mode="json")
    assert release_value("direct", snapshot).title == "Wojna Lotosowa"
    # A configured source key still normalizes the stored sidecar protocol.
    parsed = release_value("direct:example", {**snapshot, "provider": "example"})
    assert parsed.source == "direct"
    assert parsed.provider == "example"


@pytest.mark.parametrize("confidence", ["corroborated", "possible"])
def test_resolution_confidence_controls_identity(confidence) -> None:
    assessment = assess_release(
        sidecar_release(resolution(confidence=confidence)), WORK, ReleasePreferences()
    )
    assert assessment.identity == ("corroborated" if confidence == "corroborated" else "possible")


async def test_an_audiobook_search_still_resolves_the_print_translation() -> None:
    # The Polish edition of an English audiobook is usually a print/ebook
    # translation; filtering the catalog by the release medium found nothing.
    catalog = FakeCatalog([edition(original_title="Kinslayer", medium="ebook")])

    result = await plan(catalog, WORK, medium="audio")

    assert [match["matched_by"] for match in result["matches"]] == ["original-title"]
    assert set(catalog.mediums) == {None}


def test_an_inferred_medium_is_explained_as_release_name_evidence() -> None:
    release = release_from_result(
        {
            "source_id": "folder:2558815:10",
            "title": "Cesarstwo świtu - audiobook",
            "folder_name": "Cesarstwo świtu - audiobook",
            "file_type": "7z",
            "files": [{"file_id": "1", "name": "Czytaja Albert Osik 67 kbps", "size_bytes": 10}],
        },
        observed_at=datetime.now(UTC),
    )
    assessment = assess_release(release, WORK, ReleasePreferences())
    assert any("Medium reported in the release name" in line for line in assessment.explanation)


def test_a_possible_resolution_locating_the_edition_is_not_language_evidence() -> None:
    result = {
        "source_id": "folder:17746061:20853",
        "title": "2021-n036",
        "folder_id": "20853",
        "folder_name": "2021-n036",
        "account_id": "17746061",
        "folder_source_id": "folder:17746061:20853",
        "single_file": True,
        "files": [
            {
                "file_id": "7909890724",
                "name": (
                    "Matt Dinniman - [Dungeon Crawler Carl 02] - "
                    "Carl's Doomsday Scenario (retail) (epub)"
                ),
                "size_bytes": 467968,
            }
        ],
    }
    release = release_from_result(
        result,
        resolutions=[
            resolution(
                title="Sądny dzień Carla",
                original_title="Carl's Doomsday Scenario",
                series="Dungeon Crawler Carl",
                series_index="2",
                confidence="possible",
                matched_by="series-volume",
            )
        ],
        observed_at=datetime.now(UTC),
    )
    assert release.details["edition_resolution"]["confidence"] == "possible"
    assert release.language is None
    assert "language_basis" not in release.details


def test_edition_details_carry_the_polish_description():
    match = EditionMatch(
        edition=edition(description="Polski opis książki.", original_title="Kinslayer"),
        matched_by="original-title",
    )
    details = edition_details(match, WORK)
    assert details["description"] == "Polski opis książki."
    assert details["language"] == "pl"


def test_a_corroborated_edition_linked_only_by_series_volume_keeps_the_file_language_open():
    result = {
        "source_id": "folder:17746061:20853",
        "title": "2021-n036",
        "folder_id": "20853",
        "folder_name": "2021-n036",
        "account_id": "17746061",
        "files": [
            {
                "file_id": "7909890724",
                "name": (
                    "Matt Dinniman - [Dungeon Crawler Carl 02] - "
                    "Carl's Doomsday Scenario (retail) (epub)"
                ),
                "size_bytes": 467968,
            }
        ],
    }
    release = release_from_result(
        result,
        resolutions=[
            resolution(
                title="Sądny dzień Carla",
                original_title="Carl's Doomsday Scenario",
                series="Dungeon Crawler Carl",
                series_index="2",
            )
        ],
        observed_at=datetime.now(UTC),
    )
    assert release.details["edition_resolution"]["release_match"] == "series-volume"
    assert release.language is None
    assert "language_basis" not in release.details
    assessment = assess_release(release, WORK, ReleasePreferences())
    assert assessment.identity != "corroborated"
