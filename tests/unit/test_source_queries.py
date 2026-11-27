from types import SimpleNamespace

from app.domain.source_queries import default_query


def test_default_query_discovers_by_short_title_without_author_or_recording_labels():
    def work(title, authors):
        return SimpleNamespace(title=title, authors=authors)

    assert default_query(work("Dark Age (1 of 3) [Dramatized Adaptation]", ["Pierce Brown"])) == (
        "Dark Age"
    )
    assert default_query(work("Storm Front", ["Full Cast", "Jim Butcher"])) == "Storm Front"
    assert default_query(work("Harry Potter", ["J.K. Rowling"])) == "Harry Potter"
    assert default_query(work("Brown Girl Dreaming", ["Jacqueline Woodson"])) == (
        "Brown Girl Dreaming"
    )
    assert default_query(work("The Tolkien Reader", ["J.R.R. Tolkien"])) == "The Tolkien Reader"
    assert default_query(work("Anonymous Tales", [])) == "Anonymous Tales"
    assert default_query(work("Atmosphere: A Love Story", ["Taylor Jenkins Reid"])) == "Atmosphere"
    assert (
        default_query(
            work(
                "Enshittification: Why Everything Suddenly Got Worse and What to Do About It",
                ["Cory Doctorow"],
            )
        )
        == "Enshittification"
    )
    assert default_query(work("Harbor: Volume Two", ["Writer"])) == "Harbor: Volume Two"


def test_legacy_search_checkpoints_relax_but_new_defaults_and_custom_terms_stay_unchanged():
    from app.domain.source_queries import book_queries

    work = {"title": "Atmosphere: A Love Story", "authors": ["Taylor Jenkins Reid"]}
    assert book_queries(work, "Atmosphere") == ["Atmosphere"]
    assert book_queries(work, "Atmosphere: A Love Story Reid") == [
        "Atmosphere: A Love Story Reid",
        "Atmosphere Reid",
        "Atmosphere",
    ]
    assert book_queries(work, "atmosphere m4b") == ["atmosphere m4b"]
    assert book_queries({"title": "Harbor", "authors": ["Writer"]}, "Harbor Writer") == [
        "Harbor Writer",
        "Harbor",
    ]
    assert book_queries({"title": "Harbor", "authors": []}, "Harbor") == ["Harbor"]
    assert book_queries(
        {"title": "Harbor: Volume Two", "authors": ["Writer"]}, "Harbor: Volume Two Writer"
    ) == ["Harbor: Volume Two Writer", "Harbor: Volume Two"]


async def test_alternate_language_terms_precede_series_and_keep_their_language(monkeypatch):
    from uuid import uuid4

    from app.domain import edition_queries, source_queries

    class Empty:
        def all(self):
            return []

    class FakeDb:
        async def scalars(self, statement):
            return []

        async def execute(self, statement):
            return Empty()

    async def fake_plan(work, medium):
        return {
            "failed": False,
            "matches": [],
            "providers": ["custom:lc"],
            "languages": ["pl"],
            "queries": [
                {
                    "key": "edition:title:0",
                    "kind": "edition",
                    "query": "Bratobójca",
                    "language": "pl",
                    "evidence": [{"provider": "custom:lc"}],
                }
            ],
            "warnings": [],
        }

    monkeypatch.setattr(edition_queries, "plan", fake_plan)
    plan = await source_queries.plan(
        FakeDb(),
        SimpleNamespace(id=uuid4(), role="member"),
        SimpleNamespace(id=uuid4(), title="Kinslayer", authors=["Jay Kristoff"]),
        "Kinslayer",
        True,
        medium="audio",
    )

    assert [term["query"] for term in plan["queries"]] == ["Kinslayer", "Bratobójca"]
    assert plan["queries"][1]["language"] == "pl"
    assert plan["edition_languages"] == ["pl"]
    assert plan["edition_providers"] == ["custom:lc"]


def test_scope_ignores_provider_derived_edition_terms():
    from app.domain.source_queries import same_scope

    book = {"key": "book", "kind": "book", "query": "Kinslayer", "evidence": []}
    edition = {
        "key": "edition:title:0",
        "kind": "edition",
        "query": "Bratobójca",
        "language": "pl",
        "evidence": [{"provider": "custom:lc"}],
    }
    series = {"key": "series:0", "kind": "series", "query": "Wojna Lotosowa", "evidence": []}

    # A provider outage drops edition terms; the work itself did not change.
    assert same_scope({"queries": [book, edition, series]}, {"queries": [book, series]})
    # A changed catalog-derived series term still invalidates the search.
    assert not same_scope(
        {"queries": [book, series]},
        {"queries": [book, {**series, "query": "Another series"}]},
    )


async def test_scope_plan_never_calls_the_edition_provider(monkeypatch):
    from uuid import uuid4

    from app.domain import edition_queries, source_queries

    class Empty:
        def all(self):
            return []

    class FakeDb:
        async def scalars(self, statement):
            return []

        async def execute(self, statement):
            return Empty()

    async def fail(*args, **kwargs):
        raise AssertionError("the edition provider must not be queried for a scope check")

    monkeypatch.setattr(edition_queries, "plan", fail)
    plan = await source_queries.plan(
        FakeDb(),
        SimpleNamespace(id=uuid4(), role="member"),
        SimpleNamespace(id=uuid4(), title="Kinslayer", authors=["Jay Kristoff"]),
        "Kinslayer",
        True,
        editions=False,
    )

    assert [term["query"] for term in plan["queries"]] == ["Kinslayer"]
    assert plan["edition_providers"] == []
    assert plan["edition_languages"] == []


def test_provider_edition_evidence_is_valid_in_the_book_search_view():
    from app.api.book_sources import SearchQueryPlan

    plan = SearchQueryPlan.model_validate(
        {
            "queries": [
                {
                    "key": "edition:title:0",
                    "kind": "edition",
                    "query": "Bratobójca",
                    "language": "pl",
                    "evidence": [
                        {
                            "provider": "custom:lc",
                            "kind": "title",
                            "external_id": None,
                            "matched_by": "original-title",
                        }
                    ],
                },
                {
                    "key": "series:0",
                    "kind": "series",
                    "query": "Wojna Lotosowa",
                    "evidence": [
                        {
                            "provider": "hardcover",
                            "kind": "series",
                            "external_id": "42",
                            "record_id": "00000000-0000-0000-0000-000000000001",
                            "observed_at": "2026-11-27T20:00:00Z",
                        }
                    ],
                },
            ],
            "warnings": [],
        }
    )
    assert plan.queries[0].evidence[0].external_id is None
    assert plan.queries[1].evidence[0].external_id == "42"
