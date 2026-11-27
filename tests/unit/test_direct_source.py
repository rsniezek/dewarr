"""Direct sidecar source: query variants, evidence attachment and fail-open."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.direct import DirectRelease, release_from_result
from app.domain import direct_connection, edition_queries, edition_resolution
from app.domain.edition_queries import language_allowed
from app.domain.edition_resolution import EditionSource, cached_plan

RESOLUTION = {
    "provider": "custom:lc",
    "title": "Bratobójca",
    "original_title": "Kinslayer",
    "authors": ["Jay Kristoff"],
    "series": "Wojna Lotosowa",
    "series_index": "2",
    "language": "pl",
    "matched_by": "original-title",
    "confidence": "corroborated",
}


def search_result(
    source_id="folder:12196866:1783", title="Wojna Lotosowa", name="Wojna Lotosowa-02.Bratobójca"
):
    return {
        "source_id": source_id,
        "title": title,
        "folder_id": "1783",
        "folder_name": title,
        "account_id": "12196866",
        "formats": ["epub"],
        "size_bytes": 1024,
        "size_exact": False,
        "files": [{"file_id": "1", "name": name, "size_bytes": 1024, "size_exact": False}],
    }


class FakeDirect:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def capabilities(self):
        return SimpleNamespace(provider="example-direct", languages=["pl"])

    async def search(self, query, author="", medium=None):
        self.calls.append((query, author, medium))
        value = self.responses.get(query)
        if isinstance(value, Exception):
            raise value
        return [dict(item) for item in value or []]


ARGUMENT = {
    "q": "Kinslayer",
    "title": "Kinslayer",
    "authors": ["Jay Kristoff"],
    "series": [{"name": "Wojna Lotosowa", "position": "2"}],
    "identifiers": [],
    "medium": "ebook",
    "observed_at": datetime(2026, 11, 26, tzinfo=UTC),
}


@pytest.fixture(autouse=True)
def clean_cache():
    edition_resolution.clear_cache()
    yield
    edition_resolution.clear_cache()


def install(monkeypatch, fake):
    monkeypatch.setattr(
        direct_connection,
        "DirectClient",
        lambda endpoint, token, provider="": fake,
    )
    return fake


async def test_collect_runs_the_catalog_query_and_every_edition_variant(monkeypatch):
    fake = install(
        monkeypatch,
        FakeDirect(
            {
                "Kinslayer": [search_result()],
                "Bratobójca": [search_result()],  # same folder, must dedupe
                "Wojna Lotosowa": [
                    search_result(
                        source_id="folder:379426:101", title="Wojna Lotosowa", name="Tom 2"
                    )
                ],
            }
        ),
    )
    plan = {
        "matches": [RESOLUTION],
        "queries": [
            {"key": "edition:title:0", "query": "Bratobójca", "language": "pl"},
            {"key": "edition:series:1", "query": "Wojna Lotosowa", "language": "pl"},
        ],
    }

    releases = await direct_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )

    assert [call[0] for call in fake.calls] == ["Kinslayer", "Bratobójca", "Wojna Lotosowa"]
    # No author filter: many sidecars match it as a substring.
    assert {call[1] for call in fake.calls} == {""}
    assert {call[2] for call in fake.calls} == {"ebook"}
    assert [release.source_id for release in releases] == [
        "folder:12196866:1783",
        "folder:379426:101",
    ]
    assert releases[0].source == "direct"
    assert releases[0].provider == "example-direct"
    assert releases[0].protocol == "direct"
    assert releases[0].details["edition_resolution"]["title"] == "Bratobójca"
    assert releases[0].details["query_keys"] == ["book", "edition:title:0"]
    assert releases[1].details["query_keys"] == ["edition:series:1"]
    assert releases[0].language == "pl"
    assert releases[0].size_exact is False


async def test_collect_skips_terms_the_sidecar_cannot_answer(monkeypatch):
    fake = install(monkeypatch, FakeDirect({"Kinslayer": [search_result()]}))
    plan = {
        "matches": [],
        "queries": [
            {"key": "edition:title:0", "query": "Der Fremde", "language": "de"},
            {"key": "edition:title:1", "query": "Bratobójca", "language": "pl"},
        ],
    }

    await direct_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )

    assert [call[0] for call in fake.calls] == ["Kinslayer", "Bratobójca"]
    assert language_allowed("de", ["pl"]) is False
    assert language_allowed(None, ["pl"]) is True
    assert language_allowed("pl", []) is True


async def test_collect_dedupes_queries_and_caps_the_variants(monkeypatch):
    fake = install(monkeypatch, FakeDirect({}))
    plan = {
        "matches": [],
        "queries": [
            {"query": "kinslayer"},
            {"query": "Bratobójca"},
            {"query": "Bratobójca "},
            {"query": "Tom 3"},
            {"query": "Tom 4"},
        ],
    }
    await direct_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )
    assert [call[0] for call in fake.calls] == ["Kinslayer", "Bratobójca", "Tom 3", "Tom 4"]
    assert len(fake.calls) == direct_connection.MAX_QUERY_VARIANTS


async def test_a_failed_variant_keeps_results_from_the_others(monkeypatch):
    install(
        monkeypatch,
        FakeDirect(
            {
                "Kinslayer": [search_result()],
                "Bratobójca": AdapterError(FailureKind.UNAVAILABLE, "boom"),
            }
        ),
    )
    plan = {"matches": [], "queries": [{"query": "Bratobójca"}]}
    releases = await direct_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )
    assert len(releases) == 1


async def test_when_every_variant_fails_the_source_fails(monkeypatch):
    install(
        monkeypatch,
        FakeDirect(
            {
                "Kinslayer": AdapterError(FailureKind.AUTHENTICATION, "denied"),
                "Bratobójca": AdapterError(FailureKind.UNAVAILABLE, "boom"),
            }
        ),
    )
    plan = {"matches": [], "queries": [{"query": "Bratobójca"}]}
    with pytest.raises(AdapterError) as error:
        await direct_connection.collect(
            endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
        )
    assert error.value.kind == FailureKind.AUTHENTICATION


async def test_the_edition_lookup_is_skipped_without_a_provider(monkeypatch):
    monkeypatch.setattr(edition_queries, "edition_providers", lambda: [])
    plan = await edition_queries.plan({"title": "Kinslayer", "authors": ["Jay Kristoff"]}, "ebook")
    assert plan["matches"] == []
    assert plan["queries"] == []
    # Silent degradation was the problem: say that no edition lookup ran.
    assert plan["warnings"] and "No alternate-language metadata provider" in plan["warnings"][0]


class FakeCatalog:
    instances = 0

    def __init__(self, editions=None, fail=None):
        FakeCatalog.instances += 1
        self.editions = editions or []
        self.fail = fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def search(self, **kwargs):
        if self.fail:
            raise AdapterError(FailureKind.UNAVAILABLE, self.fail)
        return self.editions


async def test_the_edition_lookup_fails_open_when_the_provider_errors(monkeypatch):
    monkeypatch.setattr(
        edition_queries,
        "edition_providers",
        lambda: [
            SimpleNamespace(provider="custom:fake", url="http://x", token=None, languages=["pl"])
        ],
    )
    monkeypatch.setattr(
        edition_queries,
        "sources",
        lambda providers=None: [
            EditionSource(
                provider="custom:fake",
                client=FakeCatalog(fail="provider is down"),
                languages=frozenset({"pl"}),
            )
        ],
    )

    work = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}
    plan = await edition_queries.plan(work, "ebook")

    assert plan["matches"] == []
    assert plan["failed"] is True
    assert plan["warnings"] and "provider is down" in plan["warnings"][0]
    # A provider outage is not cached: the next search retries.
    await edition_queries.plan(work, "ebook")
    assert FakeCatalog.instances == 2


async def test_a_completed_lookup_is_cached_even_without_a_match(monkeypatch):
    monkeypatch.setattr(
        edition_queries,
        "edition_providers",
        lambda: [
            SimpleNamespace(provider="custom:fake", url="http://x", token=None, languages=["pl"])
        ],
    )
    monkeypatch.setattr(
        edition_queries,
        "sources",
        lambda providers=None: [
            EditionSource(
                provider="custom:fake",
                client=FakeCatalog([]),
                languages=frozenset({"pl"}),
            )
        ],
    )

    work = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}
    FakeCatalog.instances = 0
    await edition_queries.plan(work, "ebook")
    await edition_queries.plan(work, "ebook")
    assert FakeCatalog.instances == 1


async def test_a_resolved_work_is_cached_and_expires():
    calls = []
    clock = [0.0]

    async def load():
        calls.append(1)
        return {"matches": [], "queries": [], "warnings": []}

    work = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}
    await cached_plan(work, "ebook", load, ttl=60, now=lambda: clock[0])
    await cached_plan(work, "ebook", load, ttl=60, now=lambda: clock[0] + 59)
    assert len(calls) == 1
    await cached_plan(work, "ebook", load, ttl=60, now=lambda: clock[0] + 61)
    assert len(calls) == 2


async def test_a_failed_work_is_not_cached():
    async def load():
        raise AdapterError(FailureKind.TIMEOUT, "slow")

    work = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}
    for _ in range(2):
        with pytest.raises(AdapterError):
            await cached_plan(work, "ebook", load)


def test_sync_source_mirrors_the_downloader_row():
    class FakeDb:
        def __init__(self):
            self.rows = {}
            self.added = []
            self.existing = None

        async def scalar(self, statement):
            return self.existing

        async def get(self, model, key):
            return self.rows.get(key)

        def add(self, row):
            self.added.append(row)
            self.rows[row.key] = row
            self.existing = row

    downloader = SimpleNamespace(
        id=uuid4(),
        kind="direct",
        name="Example direct",
        base_url="http://127.0.0.1:8210",
        enabled=True,
        encrypted_secrets="encrypted",
        credential_generation=4,
        status="connected",
        last_error=None,
        last_success_at=None,
        last_checked_at=None,
    )
    db = FakeDb()

    async def scenario():
        first = await direct_connection.sync_source(db, downloader)
        assert first.key.startswith("direct:")
        assert first.name == "Example direct"
        assert first.source_type == "direct"
        assert first.integration_id == downloader.id
        assert first.generation == 4
        assert first.base_url == "http://127.0.0.1:8210"
        assert first.enabled is True
        assert len(db.added) == 1

        downloader.enabled = False
        downloader.credential_generation = 5
        second = await direct_connection.sync_source(db, downloader)
        assert second is first
        assert second.enabled is False
        assert second.generation == 5
        assert len(db.added) == 1

        not_direct = SimpleNamespace(kind="qbittorrent")
        assert await direct_connection.sync_source(db, not_direct) is None

    asyncio.run(scenario())


def test_single_file_scope_keeps_its_folder_link():
    result = search_result(source_id="file:1")
    result.update(
        folder_id="1783",
        folder_source_id="folder:12196866:1783",
        single_file=True,
        bulk_folder=True,
    )
    release = release_from_result(
        result, provider="example-direct", observed_at=datetime(2026, 11, 27, tzinfo=UTC)
    )
    assert release.source_id == "file:1"
    assert release.details["folder_source_id"] == "folder:12196866:1783"
    assert release.details["single_file"] is True
    assert release.details["bulk_folder"] is True
    assert isinstance(release, DirectRelease)
