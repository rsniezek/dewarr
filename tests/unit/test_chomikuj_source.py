"""chomikuj search source: query variants, evidence attachment and fail-open."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.adapters.contracts import AdapterError, FailureKind
from app.domain import chomikuj_connection, edition_resolution
from app.domain.edition_resolution import cached_plan

RESOLUTION = {
    "provider": "lubimyczytac",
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
        "file_type": "epub",
        "size_bytes": 1024,
        "size_exact": False,
        "files": [{"file_id": "1", "name": name, "size_bytes": 1024, "size_exact": False}],
    }


class FakeChomikuj:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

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
    monkeypatch.setattr(chomikuj_connection, "ChomikujClient", lambda endpoint, token: fake)
    return fake


async def test_collect_runs_the_english_query_and_every_edition_variant(monkeypatch):
    fake = install(
        monkeypatch,
        FakeChomikuj(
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
            {"key": "edition:title:0", "query": "Bratobójca"},
            {"key": "edition:series:1", "query": "Wojna Lotosowa"},
        ],
    }

    releases = await chomikuj_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )

    assert [call[0] for call in fake.calls] == ["Kinslayer", "Bratobójca", "Wojna Lotosowa"]
    # No author filter: "Kristoff Jay" must not be dropped by a substring match.
    assert {call[1] for call in fake.calls} == {""}
    assert {call[2] for call in fake.calls} == {"ebook"}
    assert [release.source_id for release in releases] == [
        "folder:12196866:1783",
        "folder:379426:101",
    ]
    assert releases[0].protocol == "direct"
    assert releases[0].details["edition_resolution"]["title"] == "Bratobójca"
    assert releases[0].details["query_keys"] == ["book", "edition:title:0"]
    assert releases[1].details["query_keys"] == ["edition:series:1"]
    assert releases[0].language == "pl"
    assert releases[0].size_exact is False


async def test_collect_dedupes_queries_and_caps_the_variants(monkeypatch):
    fake = install(monkeypatch, FakeChomikuj({}))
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
    await chomikuj_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )
    assert [call[0] for call in fake.calls] == ["Kinslayer", "Bratobójca", "Tom 3", "Tom 4"]
    assert len(fake.calls) == chomikuj_connection.MAX_QUERY_VARIANTS


async def test_a_failed_variant_keeps_results_from_the_others(monkeypatch):
    install(
        monkeypatch,
        FakeChomikuj(
            {
                "Kinslayer": [search_result()],
                "Bratobójca": AdapterError(FailureKind.UNAVAILABLE, "boom"),
            }
        ),
    )
    plan = {"matches": [], "queries": [{"query": "Bratobójca"}]}
    releases = await chomikuj_connection.collect(
        endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
    )
    assert len(releases) == 1


async def test_when_every_variant_fails_the_source_fails(monkeypatch):
    install(
        monkeypatch,
        FakeChomikuj(
            {
                "Kinslayer": AdapterError(FailureKind.AUTHENTICATION, "denied"),
                "Bratobójca": AdapterError(FailureKind.UNAVAILABLE, "boom"),
            }
        ),
    )
    plan = {"matches": [], "queries": [{"query": "Bratobójca"}]}
    with pytest.raises(AdapterError) as error:
        await chomikuj_connection.collect(
            endpoint="http://127.0.0.1:8210", token="", argument=ARGUMENT, plan=plan
        )
    assert error.value.kind == FailureKind.AUTHENTICATION


async def test_the_edition_lookup_is_skipped_without_a_provider(monkeypatch):
    monkeypatch.setattr(
        chomikuj_connection,
        "get_settings",
        lambda: SimpleNamespace(lubimyczytac_url="", lubimyczytac_token=SecretStr("")),
    )
    plan = await chomikuj_connection._edition_plan(
        {"title": "Kinslayer", "authors": ["Jay Kristoff"]}, "ebook"
    )
    assert plan["matches"] == []
    assert plan["queries"] == []
    # Silent degradation was the problem: say that no Polish lookup ran.
    assert plan["warnings"] and "not configured" in plan["warnings"][0]


async def test_the_edition_lookup_fails_open_when_the_provider_errors(monkeypatch):
    class BrokenCatalog:
        instances = 0

        def __init__(self, *args, **kwargs):
            BrokenCatalog.instances += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def search(self, **kwargs):
            raise AdapterError(FailureKind.UNAVAILABLE, "provider is down")

    monkeypatch.setattr(
        chomikuj_connection,
        "get_settings",
        lambda: SimpleNamespace(
            lubimyczytac_url="http://127.0.0.1:3011", lubimyczytac_token=SecretStr("t")
        ),
    )
    monkeypatch.setattr(chomikuj_connection, "LubimyCzytacClient", BrokenCatalog)

    work = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}
    plan = await chomikuj_connection._edition_plan(work, "ebook")

    assert plan["matches"] == []
    assert plan["failed"] is True
    assert plan["warnings"] and "provider is down" in plan["warnings"][0]
    # A provider outage is not cached: the next search retries.
    await chomikuj_connection._edition_plan(work, "ebook")
    assert BrokenCatalog.instances == 2


async def test_a_completed_lookup_is_cached_even_without_a_match(monkeypatch):
    class EmptyCatalog:
        instances = 0

        def __init__(self, *args, **kwargs):
            EmptyCatalog.instances += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def search(self, **kwargs):
            return []

    monkeypatch.setattr(
        chomikuj_connection,
        "get_settings",
        lambda: SimpleNamespace(
            lubimyczytac_url="http://127.0.0.1:3011", lubimyczytac_token=SecretStr("t")
        ),
    )
    monkeypatch.setattr(chomikuj_connection, "LubimyCzytacClient", EmptyCatalog)

    work = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}
    await chomikuj_connection._edition_plan(work, "ebook")
    await chomikuj_connection._edition_plan(work, "ebook")
    assert EmptyCatalog.instances == 1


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

        async def get(self, model, key):
            return self.rows.get(key)

        def add(self, row):
            self.added.append(row)
            self.rows[row.key] = row

    downloader = SimpleNamespace(
        kind="chomikuj",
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
        first = await chomikuj_connection.sync_source(db, downloader)
        assert first.generation == 4
        assert first.base_url == "http://127.0.0.1:8210"
        assert first.enabled is True
        assert len(db.added) == 1

        downloader.enabled = False
        downloader.credential_generation = 5
        second = await chomikuj_connection.sync_source(db, downloader)
        assert second is first
        assert second.enabled is False
        assert second.generation == 5
        assert len(db.added) == 1

        not_chomikuj = SimpleNamespace(kind="qbittorrent")
        assert await chomikuj_connection.sync_source(db, not_chomikuj) is None

    import asyncio

    asyncio.run(scenario())


def test_single_file_scope_keeps_its_folder_link():
    from app.adapters.chomikuj import release_from_result

    result = search_result(source_id="file:1")
    result.update(
        folder_id="1783",
        folder_source_id="folder:12196866:1783",
        single_file=True,
        bulk_folder=True,
    )
    release = release_from_result(result, observed_at=datetime(2026, 11, 27, tzinfo=UTC))
    assert release.source_id == "file:1"
    assert release.details["folder_source_id"] == "folder:12196866:1783"
    assert release.details["single_file"] is True
    assert release.details["bulk_folder"] is True
