"""Library metadata enrichment is not a changed recording."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.domain.identity import _same_library_identity, version_changed


def item(**overrides):
    values = {
        "language": "pol",
        "year": 2023,
        "abridged": False,
        "identifiers": {"isbn": "9788374806657"},
        "narrators": ["Wojciech Żołądkowicz"],
        "read_issues": [],
    }
    values.update(overrides)
    return SimpleNamespace(
        read_issues=values.pop("read_issues"),
        model_dump=lambda mode="json": values,
    )


def link(snapshot):
    return SimpleNamespace(version_id=uuid4(), snapshot=snapshot or {})


def changed(current, previous, medium="audio"):
    return version_changed(current, link(previous), medium)


def test_missing_metadata_becoming_populated_is_enrichment():
    current = item()
    previous = {
        "language": None,
        "year": None,
        "abridged": None,
        "identifiers": {},
        "narrators": [],
    }
    assert changed(current, previous) is False


def test_losing_metadata_is_missing_evidence_not_a_conflict():
    current = item(
        language=None,
        year=None,
        abridged=None,
        identifiers={},
        narrators=[],
    )
    assert changed(current, None) is False
    previous = {
        "language": "pol",
        "year": 2023,
        "abridged": False,
        "identifiers": {"isbn": "9788374806657"},
        "narrators": ["Wojciech Żołądkowicz"],
    }
    assert changed(current, previous) is False


@pytest.mark.parametrize(
    ("field", "before", "after"),
    [
        ("language", "pol", "pl"),
        ("year", "2023", 2023),
        ("abridged", "false", False),
        ("identifiers", {"isbn": "9788374806657"}, {"isbn": "978-83-7480-665-7"}),
        ("narrators", ["Wojciech Żołądkowicz"], ["wojciech żołądkowicz"]),
    ],
)
def test_equivalent_spellings_are_not_a_change(field, before, after):
    current = item(**{field: after})
    assert changed(current, {field: before}) is False


@pytest.mark.parametrize(
    ("field", "before", "after"),
    [
        ("language", "pol", "eng"),
        ("year", 2022, 2023),
        ("abridged", False, True),
        ("identifiers", {"isbn": "9788374806657"}, {"isbn": "9788381883405"}),
        ("narrators", ["Wojciech Żołądkowicz"], ["Jacek Rozenek"]),
    ],
)
def test_a_contradiction_still_needs_review(field, before, after):
    current = item(**{field: after})
    assert changed(current, {field: before}) is True


def test_an_added_identifier_is_not_a_contradiction():
    assert (
        changed(
            item(identifiers={"isbn": "9788374806657", "asin": "B09345T1HY"}),
            {"identifiers": {"isbn": "9788374806657"}},
        )
        is False
    )


def test_a_different_identifier_namespace_is_not_a_contradiction():
    assert (
        changed(
            item(identifiers={"isbn": "9788374806657"}),
            {"identifiers": {"asin": "B09345T1HY"}},
        )
        is False
    )
    assert (
        changed(
            item(identifiers={"asin": "B09345T1HZ"}),
            {"identifiers": {"asin": "B09345T1HY"}},
        )
        is True
    )


def test_an_added_narrator_needs_review():
    assert (
        changed(
            item(narrators=["Wojciech Żołądkowicz", "Another Reader"]),
            {"narrators": ["Wojciech Żołądkowicz"]},
        )
        is True
    )


def test_an_unread_field_is_not_compared():
    current = item(language="eng", read_issues=["language"])
    assert changed(current, {"language": "pol"}) is False


def test_no_saved_version_is_not_a_change():
    assert version_changed(item(), SimpleNamespace(version_id=None, snapshot={}), "audio") is False
    assert version_changed(item(), link({}), "audio") is False


def test_an_ebook_ignores_narrators():
    current = item(narrators=["Another Reader"])
    assert changed(current, {"narrators": ["Wojciech Żołądkowicz"]}, medium="ebook") is False


def shelf(**overrides):
    values = {"title": "Droga Królów", "authors": ["Brandon Sanderson"]}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_metadata_corrections_keep_the_linked_work():
    # Accents, volume labels and format suffixes are not a different book.
    assert _same_library_identity(
        {"title": "Droga krolow", "authors": ["Sanderson Brandon"]},
        shelf(),
    )
    assert _same_library_identity(
        {"title": "Dawca przysiegi. Tom 1", "authors": ["Brandon Sanderson"]},
        shelf(title="Dawca Przysięgi. Część 1"),
    )
    assert _same_library_identity(
        {"title": "Fundacja i Imperium Audiobook", "authors": ["Isaac Asimov"]},
        shelf(title="Fundacja i Imperium", authors=["Isaac Asimov"]),
    )
    assert _same_library_identity(
        {"title": "Ostrze", "authors": ["Joe Abercrombie - Pierwsze prawo T01"]},
        shelf(title="Ostrze", authors=["Joe Abercrombie"]),
    )
    # Polish ł does not decompose under NFKD.
    assert _same_library_identity(
        {"title": "Slowa swiatlosci", "authors": ["Brandon Sanderson"]},
        shelf(title="Słowa światłości", authors=["Brandon Sanderson"]),
    )
    # A series name and its volume precede the real title.
    assert _same_library_identity(
        {
            "title": "Joe Abercrombie - Epoka obłędu T03 Mądrość tłumu",
            "authors": ["Joe Abercrombie"],
        },
        shelf(title="Mądrość tłumu", authors=["Joe Abercrombie"]),
    )
    assert _same_library_identity(
        {
            "title": "Malaznska Ksiega Poleglych (tom 8). Myto ogarow",
            "authors": ["Steven Erikson"],
        },
        shelf(title="Myto ogarów", authors=["Steven Erikson"]),
    )


def test_a_different_title_or_author_needs_review():
    assert not _same_library_identity(
        {"title": "Red Rising", "authors": ["Pierce Brown"]},
        shelf(title="Czerwony świt", authors=["Pierce Brown"]),
    )
    assert not _same_library_identity(
        {"title": "Droga Królów", "authors": ["Brandon Sanderson"]},
        shelf(authors=["Robert Jordan"]),
    )


def test_missing_old_identity_is_not_a_conflict():
    assert _same_library_identity({}, shelf())
    assert _same_library_identity({"title": "Droga Królów"}, shelf())
