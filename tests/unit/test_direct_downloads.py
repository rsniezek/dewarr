"""Direct (self-downloading) sources: identity, file pairing and completion."""

import base64
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.adapters.contracts import AdapterError, DownloadFile, FailureKind
from app.adapters.direct import (
    DirectClient,
    DirectExtraction,
    DirectState,
    manifest_descriptor,
)
from app.adapters.direct import release_from_result as _direct_release_from_result
from app.domain.automatic_selection import wanted_protocol
from app.domain.download_attempts import direct_files, direct_release, identities, transfer_stage
from app.domain.release_profiles import (
    ReleasePreferences,
    assess_release,
    display_release,
    upload_title_authors,
)
from app.domain.source_artifacts import artifact_bytes
from app.security import encrypt_secrets

SHA = "ab" * 32


def release_from_result(result, *, resolutions=None, observed_at):
    return _direct_release_from_result(
        result,
        provider="generic",
        resolutions=resolutions,
        observed_at=observed_at,
    )


def descriptor(**overrides):
    base = {
        "name": "Wojna Lotosowa 01",
        "artifact_sha256": SHA,
        "torrent_bytes": 30,
        "parser": "direct-file-list",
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
    return DirectState(**base)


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
    client = DirectClient("http://127.0.0.1:8210")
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
    async with DirectClient("http://127.0.0.1:8210") as client:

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
    async with DirectClient("http://127.0.0.1:8210") as client:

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


def sidecar_release():
    return release_from_result(
        {
            "source_id": "folder:12196866:1783",
            "title": "Wojna Lotosowa-02.Bratobójca",
            "folder_name": "Wojna Lotosowa-02.Bratobójca",
            "account_id": "12196866",
            "folder_id": "1783",
            "size_exact": False,
            "files": [
                {"file_id": "9001", "name": "01.mp3", "size_bytes": 1},
                {"file_id": "9002", "name": "02.mp3", "size_bytes": 1},
            ],
        },
        observed_at="2026-11-26T00:00:00Z",
    )


def test_manifest_descriptor_freezes_the_exact_sidecar_list():
    release = sidecar_release()
    manifest = {
        "exact": True,
        "name": "Wojna Lotosowa-02.Bratobójca",
        "files": [
            {"file_id": "9001", "name": "01.mp3", "size_bytes": 1048577, "size_exact": True},
            {"file_id": "9002", "name": "02.mp3", "size_bytes": 2048, "size_exact": True},
        ],
    }

    descriptor, content, files = manifest_descriptor(release, manifest)

    assert descriptor.parser == "direct-file-list"
    assert descriptor.name == "Wojna Lotosowa-02.Bratobójca"
    assert [(item.path, item.size_bytes) for item in descriptor.files] == [
        ("Wojna Lotosowa-02.Bratobójca/01.mp3", 1048577),
        ("Wojna Lotosowa-02.Bratobójca/02.mp3", 2048),
    ]
    assert descriptor.torrent_bytes == 1050625
    assert descriptor.artifact_sha256 == hashlib.sha256(content).hexdigest()
    # The frozen release will carry exactly these names and byte-exact sizes.
    assert files == [
        {"file_id": "9001", "name": "01.mp3", "size_bytes": 1048577, "size_exact": True},
        {"file_id": "9002", "name": "02.mp3", "size_bytes": 2048, "size_exact": True},
    ]


def test_manifest_descriptor_mirrors_the_sidecar_sanitization():
    release = sidecar_release()
    manifest = {
        "exact": True,
        "name": "Wojna Lotosowa/02.Bratobójca",
        "files": [
            {"file_id": "9001", "name": "bad/name.mp3", "size_bytes": 10, "size_exact": True}
        ],
    }

    descriptor, _content, _files = manifest_descriptor(release, manifest)

    # the sidecar strips control characters, replaces separators in a component
    # and keeps only the basename of a file; the frozen paths must be the ones
    # it will actually write.
    assert descriptor.name == "Wojna Lotosowa/02.Bratobójca"
    assert descriptor.files[0].path == "Wojna Lotosowa/02.Bratobójca/name.mp3"


def test_manifest_descriptor_refuses_an_incomplete_list():
    release = sidecar_release()
    with pytest.raises(AdapterError) as error:
        manifest_descriptor(
            release,
            {"exact": True, "name": "x", "files": [{"name": "01.mp3", "size_bytes": 1}]},
        )
    assert error.value.kind == FailureKind.PARSER
    with pytest.raises(AdapterError):
        manifest_descriptor(release, {"exact": True, "name": "x", "files": []})


def test_manifest_artifact_bytes_verify_the_frozen_file_list():
    content = b'{"files": [{"path": "Book/01.mp3", "size_bytes": 10}]}'
    row = SimpleNamespace(
        encrypted_content=encrypt_secrets({"manifest": base64.b64encode(content).decode()}),
        sha256=hashlib.sha256(content).hexdigest(),
    )

    assert artifact_bytes(row) == content


def test_manifest_artifact_bytes_reject_a_changed_digest():
    content = b'{"files": []}'
    row = SimpleNamespace(
        encrypted_content=encrypt_secrets({"manifest": base64.b64encode(content).decode()}),
        sha256="0" * 64,
    )

    with pytest.raises(AdapterError, match="Stored release integrity"):
        artifact_bytes(row)


async def test_submit_asks_for_extraction():
    async with DirectClient("http://127.0.0.1:8210") as client:
        sent = {}

        async def fake_request(method, path, *, json=None, params=None, operation=None):
            sent.update({"method": method, "path": path, "json": json})
            return {}

        client.request = fake_request
        await client.submit(
            transfer_id="attempt-1",
            source_id="folder:1:2",
            files=[],
            destination="/downloads",
            folder_name="Book",
            extract=True,
        )

    assert sent["path"] == "/transfers"
    assert sent["json"]["extract"] is True


def test_client_state_reports_extracted_members():
    client = DirectClient("http://127.0.0.1:8210")
    parsed = client._state(
        {
            "transfer_id": "attempt-1",
            "state": "complete",
            "completed": True,
            "save_path": "/downloads/Book",
            "total_bytes": 30,
            "bytes_downloaded": 30,
            "files": [
                {"relative_path": "Book/Book.zip", "size_bytes": 30, "complete": True},
            ],
            "extraction": {
                "state": "ok",
                "archive": "Book/Book.zip",
                "files": 2,
                "bytes": 6,
                "error": None,
                "members": [
                    {"path": "Book/01.mp3", "size_bytes": 3},
                    {"path": "Book/02.mp3", "size_bytes": 3},
                ],
            },
        }
    )
    assert isinstance(parsed.extraction, DirectExtraction)
    assert parsed.extraction.state == "ok"
    assert [item.path for item in parsed.extraction.members] == [
        "Book/01.mp3",
        "Book/02.mp3",
    ]


def test_transfer_stage_holds_when_extraction_failed_but_keeps_the_archive_visible():
    current = selection()
    done = state(
        state="complete",
        completed=True,
        reported_complete=True,
        total_bytes=30,
        extraction=DirectExtraction(
            state="failed", archive="Book.7z", error="no extractor installed"
        ),
    )
    assert transfer_stage(current, done) == (
        "held",
        "Download complete but the archive could not be unpacked: "
        "no extractor installed. The archive was kept.",
    )


def test_transfer_stage_reports_the_unpacked_count():
    current = selection()
    done = state(
        state="complete",
        completed=True,
        reported_complete=True,
        total_bytes=30,
        extraction=DirectExtraction(state="ok", archive="Book.7z", files=12, members=[]),
    )
    assert transfer_stage(current, done) == (
        "complete",
        "Download complete; 12 file(s) unpacked from the archive; "
        "file inspection and library confirmation are still required",
    )


def test_manifest_descriptor_keeps_duplicate_file_names_apart():
    release = sidecar_release()
    manifest = {
        "exact": True,
        "name": "Kristodd Jay",
        "files": [
            {"file_id": "9001", "name": "Bratobójca", "size_bytes": 10, "size_exact": True},
            {"file_id": "9002", "name": "Bratobójca", "size_bytes": 20, "size_exact": True},
        ],
    }

    descriptor, _content, files = manifest_descriptor(release, manifest)

    # Writing both under one name would make the second overwrite the first.
    assert [item.path for item in descriptor.files] == [
        "Kristodd Jay/Bratobójca",
        "Kristodd Jay/Bratobójca-1",
    ]
    assert [item["name"] for item in files] == ["Bratobójca", "Bratobójca-1"]
    assert descriptor.torrent_bytes == 30


def test_an_archive_folder_with_an_audio_title_is_an_audiobook() -> None:
    release = release_from_result(
        {
            "source_id": "folder:2558815:10",
            "title": "cesarstwo świtu - wampire cesarstwo tom 3 audiobook",
            "folder_name": "cesarstwo świtu - wampire cesarstwo tom 3 audiobook",
            "file_type": "7z",
            "size_exact": False,
            "files": [
                {
                    "file_id": "10749365418",
                    "name": "Kristoff Jay - 03 Cesarstwo świtu (czyta Albert Osik) 67 kbps",
                    "size_bytes": 942636,
                }
            ],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    # Listing type only says "7z"; the medium comes from the folder/file names
    # and is recorded as such, because the download gate needs a medium.
    assert release.formats == ["7z"]
    assert release.medium == "audio"
    assert release.details["medium_basis"] == "release_title"


def test_file_extensions_still_decide_the_medium_without_a_guess() -> None:
    release = release_from_result(
        {
            "source_id": "folder:1:2",
            "title": "Wojna Lotosowa-02.Bratobójca",
            "folder_name": "Wojna Lotosowa-02.Bratobójca",
            "files": [{"file_id": "1", "name": "Bratobójca.epub", "size_bytes": 10}],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    assert release.medium == "ebook"
    assert "medium_basis" not in release.details


WORK = {"title": "Kinslayer", "authors": ["Jay Kristoff"]}


def test_direct_upload_credits_fill_display_authors_without_identifying_the_work() -> None:
    release = release_from_result(
        {
            "source_id": "folder:284291:408",
            "title": "Jay Kristoff - Wampirze cesarstwo 03 - Cesarstwo świtu",
            "folder_name": "Jay Kristoff - Wampirze cesarstwo 03 - Cesarstwo świtu",
            "files": [
                {
                    "file_id": "1",
                    "name": "Jay Kristoff - Wampirze cesarstwo 03 - Cesarstwo świtu (02)",
                    "size_bytes": 10,
                },
                {
                    "file_id": "2",
                    "name": "Kristoff Jay - 03 Cesarstwo świtu (czyta Albert Osik) 67 kbps",
                    "size_bytes": 20,
                },
            ],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    # Direct and inverted credits both name the catalog author exactly.
    assert upload_title_authors(release, WORK) == ["Jay Kristoff"]
    # The credit is display-only evidence: it must not identify a translated
    # work without an edition resolution.
    assert assess_release(release, WORK, ReleasePreferences()).identity == "unmatched"


def test_a_direct_name_without_a_credit_invents_no_author() -> None:
    assert upload_title_authors(sidecar_release(), WORK) == []


def test_a_trailing_direct_credit_is_recognised() -> None:
    release = release_from_result(
        {
            "source_id": "folder:20329327:4556",
            "title": "Bratobójca",
            "folder_name": "Kristodd Jay",
            "files": [{"file_id": "1", "name": "Bratobójca - Jay Kristoff", "size_bytes": 10}],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    assert upload_title_authors(release, WORK) == ["Jay Kristoff"]


def test_display_authors_from_a_corroborated_edition_are_labelled() -> None:
    base = sidecar_release()
    release = base.model_copy(
        update={
            "details": {
                **base.details,
                "edition_resolution": {
                    "authors": ["Jay Kristoff"],
                    "confidence": "corroborated",
                },
            }
        }
    )

    shown = display_release(release, WORK)

    assert shown.authors == ["Jay Kristoff"]
    assert shown.details["author_basis"] == "edition_resolution"
    assert release.authors == []


def test_display_authors_from_the_release_name_are_labelled() -> None:
    release = release_from_result(
        {
            "source_id": "folder:1:2",
            "title": "Kristoff Jay - Cesarstwo świtu",
            "files": [{"file_id": "1", "name": "Cesarstwo świtu", "size_bytes": 10}],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    shown = display_release(release, WORK)

    assert shown.authors == ["Jay Kristoff"]
    assert shown.details["author_basis"] == "release_title"


def test_a_free_text_file_type_is_not_a_format() -> None:
    release = release_from_result(
        {
            "source_id": "folder:379426:931",
            "title": "Dinniman Matt - cykl Dungeon Crawler Carl",
            "folder_name": "Dinniman Matt - cykl Dungeon Crawler Carl",
            "file_type": " dungeon crawler carl - matt dinniman",
            "files": [
                {
                    "file_id": "1",
                    "name": "01. Dungeon Crawler Carl - Matt Dinniman",
                    "size_bytes": 10,
                }
            ],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    assert release.formats == []
    assert release.medium is None


def test_a_sidecar_release_links_back_to_its_uploader() -> None:
    release = release_from_result(
        {
            "source_id": "folder:18068925:905",
            "title": "Dinniman Matt - Dungeon Crawler Carl -1-",
            "folder_name": "Dinniman Matt - Dungeon Crawler Carl -1-",
            "account_id": "18068925",
            "account_name": "uploader",
            "web_url": "https://example.invalid/uploader",
            "files": [
                {
                    "file_id": "1",
                    "name": "Matt Dinniman - Dungeon Crawler Carl",
                    "size_bytes": 10,
                }
            ],
        },
        observed_at="2026-11-26T00:00:00Z",
    )

    assert release.details["account_name"] == "uploader"
    assert release.details["web_url"] == "https://example.invalid/uploader"


async def test_direct_folder_url_requests_the_sidecar_path() -> None:
    seen = {}

    async def fake_request(method, path, *, json=None, params=None, operation=None):
        seen.update(method=method, path=path, json=json, operation=operation)
        return {
            "source_id": "folder:1:2",
            "account_name": "alice",
            "path": ["Music", "Book"],
            "web_url": "https://example.invalid/alice/Music/Book,2",
        }

    async with DirectClient("http://127.0.0.1:8210") as client:
        client.request = fake_request
        body = await client.folder_url(source_id="folder:1:2", folder_name="Book")

    assert seen == {
        "method": "POST",
        "path": "/folder-url",
        "json": {"source_id": "folder:1:2", "folder_name": "Book"},
        "operation": "folder-url",
    }
    assert body["web_url"] == "https://example.invalid/alice/Music/Book,2"
