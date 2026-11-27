"""Named ABS-compatible providers and generic edition evidence."""

import json
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from app.adapters.catalog_types import BookData
from app.adapters.custom_metadata import CustomMetadata, book_cache_key
from app.adapters.prowlarr import ProwlarrRelease
from app.config import get_settings
from app.domain import edition_evidence, metadata_providers
from app.domain.catalog_network import catalog_endpoint


@pytest.fixture
def providers(monkeypatch):
    monkeypatch.setenv(
        "BOOK_CUSTOM_METADATA_PROVIDERS",
        json.dumps(
            [
                {
                    "id": "lc",
                    "name": "Regional catalog",
                    "url": "http://127.0.0.1:3011",
                    "token": "secret",
                    "role": "supplemental",
                    "languages": ["pl"],
                },
                {
                    "id": "mirror",
                    "name": "Library mirror",
                    "url": "http://127.0.0.1:3012",
                    "role": "supplemental",
                    "languages": ["de", "en"],
                },
            ]
        ),
    )
    monkeypatch.setenv("BOOK_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("BOOK_CUSTOM_METADATA_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_named_providers_resolve_endpoints_and_tokens(providers):
    assert metadata_providers.provider_ids() == ["custom:lc", "custom:mirror"]
    assert metadata_providers.endpoint("custom:lc") == "http://127.0.0.1:3011"
    assert metadata_providers.token("custom:lc") == "secret"
    assert metadata_providers.by_id("custom:mirror").languages == ["de", "en"]
    assert catalog_endpoint("custom:lc") == "http://127.0.0.1:3011"
    assert [item.provider for item in metadata_providers.edition_providers()] == [
        "custom:lc",
        "custom:mirror",
    ]


def test_the_legacy_single_provider_still_works(monkeypatch):
    monkeypatch.setenv("BOOK_CUSTOM_METADATA_URL", "http://127.0.0.1:3010")
    monkeypatch.delenv("BOOK_CUSTOM_METADATA_PROVIDERS", raising=False)
    get_settings.cache_clear()
    try:
        assert metadata_providers.provider_ids() == ["custom"]
        assert metadata_providers.endpoint("custom") == "http://127.0.0.1:3010"
        assert metadata_providers.edition_providers() == []
    finally:
        get_settings.cache_clear()


async def test_the_abs_adapter_keeps_a_provider_namespace(providers):
    async def request(method, path, params=None):
        assert method == "GET"
        assert path == "search"
        assert params == {"query": "Kinslayer"}
        return {
            "matches": [
                {
                    "title": "Bratobójca",
                    "author": "Jay Kristoff",
                    "language": "pl",
                    "originalTitle": "Kinslayer",
                }
            ]
        }

    page = await CustomMetadata(request, "custom:lc").search("Kinslayer")
    assert page.provider == "custom:lc"
    assert isinstance(page.items[0], BookData)
    assert page.items[0].provider == "custom:lc"
    assert page.items[0].editions[0].language == "pl"
    assert book_cache_key("1", "custom:lc") != book_cache_key("1", "custom:mirror")


def test_release_evidence_attaches_to_any_source_release(providers):
    release = ProwlarrRelease(
        source_id="7:abc",
        indexer_id="7",
        indexer_name="Example",
        title="Bratobójca [audiobook PL]",
        raw_title="Bratobójca [audiobook PL]",
        categories=[3000],
        observed_at=datetime(2026, 11, 27, tzinfo=UTC),
        acquisition_supported=True,
        medium="audio",
    )
    attached = edition_evidence.attach(
        release,
        [
            {
                "provider": "custom:lc",
                "title": "Bratobójca",
                "original_title": "Kinslayer",
                "language": "pl",
                "matched_by": "original-title",
                "confidence": "corroborated",
            }
        ],
    )
    assert attached.details["edition_resolution"]["release_match"] == "title"
    assert attached.details["language_basis"] == "edition_resolution"
    assert attached.language == "pl"
