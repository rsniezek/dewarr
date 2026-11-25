"""Direct (self-downloading) sources: identity, file pairing and completion."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.adapters.chomikuj import ChomikujClient, ChomikujState
from app.adapters.contracts import AdapterError, DownloadFile, FailureKind
from app.domain.automatic_selection import wanted_protocol
from app.domain.download_attempts import direct_files, direct_release, identities, transfer_stage

SHA = "ab" * 32


def descriptor(**overrides):
    base = {
        "name": "Wojna Lotosowa 01",
        "artifact_sha256": SHA,
        "torrent_bytes": 30,
        "parser": "chomikuj-file-list",
        "files": [
            {"path": "Wojna Lotosowa 01/01.mp3", "size_bytes": 10},
            {"path": "Wojna Lotosowa 01/02.mp3", "size_bytes": 20},
        ],
    }
    base.update(overrides)
    return base


def selection(frozen=None):
    frozen = frozen or {
        "descriptor": descriptor(),
        "release": {
            "source_id": "123",
            "details": {
                "files": [
                    {"file_id": "9001", "name": "01.mp3", "size_bytes": 10},
                    {"file_id": "9002", "name": "02.mp3", "size_bytes": 20},
                ]
            },
        },
        "downloader": {"save_path": "/downloads"},
        "mapping": {"relative_path": ""},
    }
    return SimpleNamespace(id=uuid4(), frozen=frozen)


def state(**overrides):
    base = dict(
        external_id="attempt",
        state="transferring",
        completed=False,
        reported_complete=False,
        save_path="/downloads",
        files=[
            DownloadFile(
                index=0, relative_path="Wojna Lotosowa 01/01.mp3", size_bytes=10, complete=False
            ),
            DownloadFile(
                index=1, relative_path="Wojna Lotosowa 01/02.mp3", size_bytes=20, complete=False
            ),
        ],
        association_verified=True,
        total_bytes=30,
    )
    base.update(overrides)
    return ChomikujState(**base)


def test_direct_release_and_identity_use_the_file_list_digest():
    current = selection()
    assert direct_release(current) is True
    assert identities(current) == {SHA}


def test_torrent_descriptor_still_uses_infohashes():
    torrent = {
        "name": "x",
        "artifact_sha256": SHA,
        "infohash_v1": "cd" * 20,
        "infohash_v2": None,
        "private": False,
        "content_bytes": 10,
        "torrent_bytes": 10,
        "padding_bytes": 0,
        "files": [{"index": 0, "path": "x/01.mp3", "size_bytes": 10}],
        "parser": "torrent",
    }
    current = selection({"descriptor": torrent})
    assert direct_release(current) is False
    assert identities(current) == {"cd" * 20}


def test_direct_files_pair_paths_with_release_file_ids():
    files = direct_files(selection().frozen)
    assert [(item.file_id, item.name, item.size_bytes) for item in files] == [
        ("9001", "01.mp3", 10),
        ("9002", "02.mp3", 20),
    ]


def test_missing_file_id_is_a_parser_error():
    current = selection(
        {
            "descriptor": descriptor(),
            "release": {"source_id": "1", "details": {"files": [{"name": "01.mp3"}]}},
            "downloader": {"save_path": "/downloads"},
        }
    )
    with pytest.raises(AdapterError) as error:
        direct_files(current.frozen)
    assert error.value.kind == FailureKind.PARSER


def test_transfer_stage_reports_progress_then_completion():
    current = selection()
    assert transfer_stage(current, state()) == (
        "downloading",
        "Transferring from the direct source",
    )
    done = state(
        state="complete",
        completed=True,
        reported_complete=True,
        files=[
            DownloadFile(
                index=0, relative_path="Wojna Lotosowa 01/01.mp3", size_bytes=10, complete=True
            ),
            DownloadFile(
                index=1, relative_path="Wojna Lotosowa 01/02.mp3", size_bytes=20, complete=True
            ),
        ],
    )
    assert transfer_stage(current, done)[0] == "complete"


def test_transfer_stage_holds_on_a_manifest_mismatch_or_failure():
    current = selection()
    wrong = state(
        state="complete",
        completed=True,
        reported_complete=True,
        total_bytes=31,
        files=[
            DownloadFile(
                index=0, relative_path="Wojna Lotosowa 01/01.mp3", size_bytes=10, complete=True
            )
        ],
    )
    assert transfer_stage(current, wrong)[0] == "held"
    failed = state(state="failed", completed=False, failed=True)
    assert transfer_stage(current, failed) == (
        "held",
        "The direct transfer failed; review it in the source",
    )


def test_direct_protocol_routing():
    assert wanted_protocol("direct") == "direct"


def test_client_state_parses_sidecar_payload():
    client = ChomikujClient("http://127.0.0.1:8210")
    parsed = client._state(
        {
            "transfer_id": "attempt-1",
            "state": "complete",
            "completed": True,
            "save_path": "/downloads/Wojna Lotosowa 01",
            "total_bytes": 30,
            "bytes_downloaded": 30,
            "speed_bytes_per_sec": 0,
            "eta_seconds": None,
            "files": [
                {"relative_path": "Wojna Lotosowa 01/01.mp3", "size_bytes": 10, "complete": True},
            ],
        }
    )
    assert parsed.external_id == "attempt-1"
    assert parsed.completed is True
    assert parsed.reported_complete is True
    assert parsed.files[0].complete is True
    assert parsed.state == "complete"


async def test_manifest_returns_byte_exact_files():
    async with ChomikujClient("http://127.0.0.1:8210") as client:

        async def fake_request(method, path, *, json=None, params=None, operation=None):
            assert (method, path, operation) == ("POST", "/manifest", "manifest")
            assert json == {"source_id": "folder:12196866:1783"}
            return {
                "exact": True,
                "total_bytes": 30,
                "files": [
                    {"file_id": "9001", "name": "01.mp3", "size_bytes": 10, "size_exact": True},
                    {"file_id": "9002", "name": "02.mp3", "size_bytes": 20, "size_exact": True},
                ],
            }

        client.request = fake_request
        body = await client.manifest(source_id="folder:12196866:1783")

    assert body["exact"] is True
    assert {item["size_bytes"] for item in body["files"]} == {10, 20}


async def test_manifest_refuses_a_kb_rounded_or_unresolved_list():
    async with ChomikujClient("http://127.0.0.1:8210") as client:

        async def fake_request(method, path, *, json=None, params=None, operation=None):
            # A KB-rounded size would never match the file on disk.
            return {
                "exact": False,
                "files": [
                    {"file_id": "9001", "name": "01.mp3", "size_bytes": 10, "size_exact": True},
                    {
                        "file_id": "9002",
                        "name": "02.mp3",
                        "size_bytes": 2048,
                        "size_exact": False,
                        "error": "size unavailable",
                    },
                ],
            }

        client.request = fake_request
        with pytest.raises(AdapterError) as error:
            await client.manifest(source_id="folder:9:55")

    assert error.value.kind == FailureKind.PARSER
    assert "exact file sizes" in str(error.value)
    assert "1 file(s)" in str(error.value)
