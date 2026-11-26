"""A chomikuj direct release must survive selection and dispatch re-verification."""

# ruff: noqa: F811
import hashlib
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.adapters.chomikuj import release_from_result
from app.db.models import AcquisitionSelection, Integration, SourceConnection
from app.domain import chomikuj_connection, download_attempts
from app.security import encrypt_secrets
from tests.integration.test_acquisition import catalog  # noqa: F401
from tests.integration.test_acquisition_selections import (  # noqa: F401
    prepare,
    selection_route,
)

pytestmark = pytest.mark.integration

MANIFEST = {
    "exact": True,
    "name": "Dinniman Matt - Dungeon Crawler Carl -1-",
    "files": [
        {"file_id": "10715353793", "name": "01 - DCC.mp3", "size_bytes": 4096},
        {"file_id": "10715353794", "name": "02 - DCC.mp3", "size_bytes": 8192},
    ],
}

RELEASE = release_from_result(
    {
        "source_id": "folder:18068925:905",
        "title": "Dinniman Matt - Dungeon Crawler Carl -1-",
        "folder_name": "Dinniman Matt - Dungeon Crawler Carl -1-",
        "account_id": "18068925",
        "account_name": "subiskill",
        "file_type": "mp3",
        "files": [
            {"file_id": "10715353793", "name": "01 - DCC.mp3", "size_bytes": 4096},
            {"file_id": "10715353794", "name": "02 - DCC.mp3", "size_bytes": 8192},
        ],
    },
    observed_at=datetime(2026, 11, 26, tzinfo=UTC),
)


class FakeChomikujClient:
    def __init__(self, endpoint, token=""):
        self.endpoint = endpoint

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def manifest(self, *, source_id=None, files=None):
        return dict(MANIFEST)


async def test_direct_manifest_artifact_passes_selection_and_authority(
    client, admin, database, selection_route, monkeypatch
):
    monkeypatch.setattr(
        chomikuj_connection, "ChomikujClient", lambda endpoint, token: FakeChomikujClient(endpoint)
    )
    async with database() as db, db.begin():
        db.add(
            SourceConnection(
                key="chomikuj",
                base_url="http://chomikujd.test",
                encrypted_secrets=encrypt_secrets({"token": ""}),
            )
        )
        downloader = await db.get(Integration, UUID(selection_route["downloader_id"]))
        downloader.kind = "chomikuj"

    artifact_id, release = await chomikuj_connection.persist_manifest(UUID(admin["id"]), RELEASE, 1)
    route = {**selection_route, "artifact_id": str(artifact_id)}

    response = await prepare(client, route, "chomikuj-direct-selection")
    assert response.status_code == 201, response.text

    # Dispatch re-reads the frozen artifact through artifact_bytes(); a direct
    # release stores its manifest under "manifest", not "torrent"/"nzb".
    async with database() as db:
        selection = await db.get(AcquisitionSelection, UUID(response.json()["id"]))
        downloader, content = await download_attempts.selection_authority(
            db, selection, wanted=False
        )
        assert downloader.kind == "chomikuj"
        assert hashlib.sha256(content).hexdigest() == selection.frozen["artifact_sha256"]
        assert selection.frozen["descriptor"]["parser"] == "chomikuj-file-list"

    assert release.source_id == "folder:18068925:905"
    assert release.size_exact is True
