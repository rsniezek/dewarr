"""Generic direct-download sidecar: provider-agnostic models, parser and client.

A direct sidecar owns a provider account and performs the transfer itself. It
speaks the versioned HTTP/JSON contract in ``docs/direct-sidecar-contract.md``:
search results are *claims*, ``/manifest`` supplies byte-exact sizes, and a
frozen file list is submitted once and then only observed.

Dewarr core knows only this contract. Provider names come from the sidecar's
``/capabilities`` response, and provider-specific formatting belongs in the
sidecar or in an optional compatibility module outside the core.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.adapters.contracts import (
    AdapterError,
    Capabilities,
    DownloadFile,
    DownloadState,
    FailureKind,
    Release,
)
from app.adapters.media import medium_from_names
from app.adapters.torrent_descriptor import TorrentDescriptor, TorrentFile
from app.domain.edition_evidence import attach

CONTRACT = "direct-v1"
TIMEOUT = 15
STATUS = {"queued", "transferring", "finalizing", "complete", "failed", "paused"}

AUDIO_FORMATS = frozenset(
    {"mp3", "m4a", "m4b", "flac", "ogg", "opus", "wav", "aac", "wma", "ape", "alac"}
)
EBOOK_FORMATS = frozenset(
    {"epub", "mobi", "azw3", "azw", "pdf", "fb2", "djvu", "txt", "rtf", "doc", "docx", "html"}
)


class DirectExtractedFile(BaseModel):
    path: str = Field(min_length=1)
    size_bytes: int = Field(ge=0)


class DirectExtraction(BaseModel):
    """What the sidecar unpacked next to the download (archives are kept)."""

    model_config = ConfigDict(extra="ignore")

    state: str
    archive: str | None = None
    files: int = 0
    bytes: int = 0
    error: str | None = None
    members: list[DirectExtractedFile] = Field(default_factory=list)


class DirectState(DownloadState):
    reported_complete: bool = False
    extraction: DirectExtraction | None = None
    progress: float | None = Field(default=None, ge=0, le=1)
    total_bytes: int | None = Field(default=None, ge=0)
    bytes_downloaded: int | None = Field(default=None, ge=0)
    speed_bytes_per_sec: int | None = Field(default=None, ge=0)
    eta_seconds: int | None = Field(default=None, ge=0)
    failed: bool = False


class DirectFile(BaseModel):
    file_id: str = Field(min_length=1, max_length=400)
    name: str = Field(min_length=1, max_length=2048)
    size_bytes: int = Field(ge=0)


class DirectRelease(Release):
    """One sidecar folder (or single file) as a source observation."""

    source: Literal["direct"] = "direct"
    # Provider identity as declared by the sidecar. It is a label, not a branch.
    provider: str = Field(default="direct", min_length=1, max_length=120)
    title: str
    protocol: Literal["direct"] = "direct"
    observed_at: datetime
    folder_id: str | None = None
    folder_name: str | None = None
    account_id: str | None = None
    files: list[DirectFile] = Field(default_factory=list)
    # Byte-exactness of the listed sizes: false for search results, true after
    # the sidecar's /manifest resolves every size.
    size_exact: bool = False
    acquisition_supported: bool = True
    limitation: str | None = None


def _format(name: str) -> str:
    """A real extension only: "02.Bratobójca - Jay Kristoff" has none."""

    extension = os.path.splitext(str(name or ""))[1].lstrip(".").lower()
    return extension if re.fullmatch(r"[a-z0-9]{1,5}", extension) else ""


def result_formats(result: dict[str, Any], files: list[dict[str, Any]] | None = None) -> list[str]:
    """Explicit formats from the sidecar plus real extensions in file names."""

    formats = {_format(item.get("name")) for item in files or []} - {""}
    reported = result.get("formats")
    if isinstance(reported, list):
        formats |= {
            str(value).strip().lower()
            for value in reported
            if re.fullmatch(r"[a-z0-9]{1,5}", str(value).strip().lower())
        }
    # Legacy sidecars report one type instead of a list. Treat it as a claim
    # only when it looks like an extension, never as free text.
    legacy = str(result.get("file_type") or "").strip().lower()
    if re.fullmatch(r"[a-z0-9]{1,5}", legacy):
        formats.add(legacy)
    return sorted(formats)


def result_medium(
    result: dict[str, Any],
    files: list[dict[str, Any]] | None = None,
    formats: list[str] | None = None,
) -> Literal["audio", "ebook"] | None:
    claimed = str(result.get("medium") or "").strip().lower()
    if claimed in {"audio", "ebook"}:
        return claimed
    formats = set(
        formats if formats is not None else {_format(item.get("name")) for item in files or []}
    ) - {""}
    if formats & AUDIO_FORMATS:
        return "audio"
    if formats & EBOOK_FORMATS:
        return "ebook"
    return None


def release_from_result(
    result: dict[str, Any],
    *,
    provider: str,
    resolutions: list[dict[str, Any]] | None = None,
    observed_at: datetime,
) -> DirectRelease:
    """Build a source release from one sidecar /search result (no I/O)."""

    files = [
        DirectFile(
            file_id=str(item.get("file_id")),
            name=str(item.get("name")),
            size_bytes=max(0, int(item.get("size_bytes") or 0)),
        )
        for item in result.get("files") or []
        if item.get("file_id") and item.get("name")
    ]
    title = str(result.get("title") or (files[0].name if files else "")).strip()
    formats = result_formats(result, [item.model_dump() for item in files])
    details: dict[str, Any] = dict(result.get("details") or {})
    details.update(
        {
            "source_id": str(result.get("source_id") or ""),
            "provider": provider,
            "folder_id": result.get("folder_id"),
            "folder_name": result.get("folder_name"),
            "account_id": result.get("account_id"),
            "files": [item.model_dump() for item in files],
            "size_exact": bool(result.get("size_exact")),
        }
    )
    # Search may split a bulk folder into one result per matching file. Keep
    # that scope explicit: the transfer uses only this list, while the folder
    # link still resolves through folder_source_id.
    for key in ("single_file", "bulk_folder", "folder_source_id"):
        if result.get(key):
            details[key] = result[key]
    query_keys = result.get("query_keys")
    if isinstance(query_keys, list) and query_keys:
        details["query_keys"] = [str(key) for key in query_keys]
    for key in ("account_name", "web_url"):
        value = str(result.get(key) or "").strip()
        if value:
            details[key] = value[:2000]
    medium = result_medium(result, [item.model_dump() for item in files], formats)
    if medium is None:
        inferred = medium_from_names(
            title, result.get("folder_name"), *(item.name for item in files)
        )
        if inferred:
            medium = inferred
            details["medium_basis"] = "release_title"
    size_bytes = result.get("size_bytes")
    release = DirectRelease(
        source_id=str(result.get("source_id") or ""),
        provider=provider or "direct",
        raw_title=str(result.get("raw_title") or title),
        title=title,
        observed_at=observed_at,
        medium=medium,
        formats=formats,
        size_bytes=(
            max(0, int(size_bytes))
            if isinstance(size_bytes, (int, str)) and str(size_bytes).isdigit()
            else None
        )
        or sum(item.size_bytes for item in files)
        or None,
        language=str(result.get("language") or "").strip() or None,
        folder_id=(str(result["folder_id"]) if result.get("folder_id") is not None else None),
        folder_name=result.get("folder_name"),
        account_id=(str(result["account_id"]) if result.get("account_id") is not None else None),
        files=files,
        size_exact=bool(result.get("size_exact")),
        details=details,
        acquisition_supported=bool(result.get("acquisition_supported", True)),
        limitation=(
            str(result.get("limitation") or "").strip()
            or (
                None
                if result.get("size_exact")
                else "Listing sizes are estimates; /manifest is required before freezing"
            )
        ),
    )
    return attach(release, resolutions)


def releases_from_results(
    results: list[dict[str, Any]],
    *,
    provider: str,
    resolutions: list[dict[str, Any]] | None = None,
    observed_at: datetime,
) -> list[DirectRelease]:
    return [
        release_from_result(
            result,
            provider=provider,
            resolutions=resolutions,
            observed_at=observed_at,
        )
        for result in results
    ]


_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f]")
_MAX_COMPONENT = 180


def _safe_component(value: Any, fallback: str) -> str:
    """Sanitize a path exactly once, before the descriptor is frozen.

    The sidecar must write the frozen path; otherwise the completion check
    would reject a correct transfer. This is a generic filesystem rule, not a
    provider-specific convention.
    """

    text = _UNSAFE_NAME.sub("", str(value or "")).strip()
    text = text.replace("/", "_").replace("\\", "_")
    if text in ("", ".", ".."):
        return fallback
    return text[:_MAX_COMPONENT]


def safe_folder_name(value: Any) -> str:
    text = str(value or "").replace("\\", "/")
    parts = [_safe_component(part, "") for part in text.split("/") if part.strip() not in ("", ".")]
    parts = [part for part in parts if part]
    return "/".join(parts) if parts else "download"


def safe_file_name(value: Any, file_id: str) -> str:
    base = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    return _safe_component(base, f"file-{file_id}")


def manifest_descriptor(
    release: DirectRelease, manifest: dict[str, Any]
) -> tuple[TorrentDescriptor, bytes, list[dict[str, Any]]]:
    """Freeze a byte-exact sidecar file list without pretending it is a torrent.

    ``/manifest`` resolved every size, and the names are sanitized the way the
    sidecar writes them, so the frozen list can be compared exactly with the
    completed transfer. The returned details are the same names and sizes,
    ready to replace the estimate from search.
    """

    folder = safe_folder_name(manifest.get("name") or release.folder_name or release.title)
    paths: list[TorrentFile] = []
    details: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for entry in manifest.get("files") or []:
        file_id = str(entry.get("file_id") or "")
        size = int(entry.get("size_bytes") or 0)
        name = safe_file_name(entry.get("name"), file_id or str(len(paths)))
        if not file_id or size <= 0:
            raise AdapterError(FailureKind.PARSER, "the direct sidecar manifest is incomplete")
        # One folder can list the same file name twice; writing both would make
        # one overwrite the other. Keep both under a stable suffix, and send
        # that name to the transfer so the sidecar writes what is frozen.
        count = seen.get(name, 0)
        seen[name] = count + 1
        if count:
            stem, dot, suffix = name.rpartition(".")
            name = f"{stem}-{count}.{suffix}" if dot else f"{name}-{count}"
        paths.append(
            TorrentFile(
                index=len(paths),
                path=f"{folder}/{name}"[:2048],
                size_bytes=size,
            )
        )
        details.append(
            {
                "file_id": file_id,
                "name": name,
                "size_bytes": size,
                "size_exact": True,
            }
        )
    if not paths:
        raise AdapterError(FailureKind.PARSER, "the direct sidecar manifest returned no files")
    content = json.dumps(
        {
            "source_id": release.source_id,
            "provider": release.provider,
            "name": folder,
            "files": [item.model_dump() for item in paths],
        },
        sort_keys=True,
    ).encode()
    total = sum(item.size_bytes for item in paths)
    return (
        TorrentDescriptor(
            name=folder[:255],
            artifact_sha256=hashlib.sha256(content).hexdigest(),
            private=False,
            content_bytes=max(total, 1),
            torrent_bytes=max(total, 1),
            padding_bytes=0,
            files=paths,
            parser="direct-file-list",
        ),
        content,
        details,
    )


def _safe(value: Any, limit: int = 300) -> str:
    return str(value or "")[:limit]


class DirectClient:
    """JSON client for a direct-download sidecar. Provider identity is remote."""

    def __init__(self, endpoint: str, token: str = "", *, provider: str = ""):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.label = provider or "direct sidecar"
        self.client = httpx.AsyncClient(
            base_url=self.endpoint,
            timeout=TIMEOUT,
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": token} if token else {},
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    def _error(self, response, operation):
        detail = ""
        try:
            payload = response.json()
            detail = payload.get("detail") or payload.get("error") or ""
        except ValueError:
            detail = response.text
        if response.status_code == 409:
            return AdapterError(
                FailureKind.UNCERTAIN,
                f"{self.label} reported a conflicting {operation}: {_safe(detail)}",
            )
        if response.status_code in {400, 404, 422}:
            kind = {
                400: FailureKind.PARSER,
                404: FailureKind.NOT_FOUND,
                422: FailureKind.UNSUPPORTED,
            }[response.status_code]
            return AdapterError(kind, f"{self.label} rejected {operation}: {_safe(detail)}")
        if response.status_code in {401, 403}:
            return AdapterError(FailureKind.AUTHENTICATION, f"{self.label} refused the request")
        if response.status_code == 429:
            return AdapterError(
                FailureKind.RATE_LIMIT,
                f"{self.label} is rate limited",
                retry_after=30,
            )
        return AdapterError(
            FailureKind.UNAVAILABLE,
            f"{self.label} could not answer {operation}",
        )

    async def request(self, method, path, *, json=None, params=None, operation=None):
        try:
            response = await self.client.request(method, path, json=json, params=params)
        except httpx.TimeoutException as error:
            raise AdapterError(
                FailureKind.TIMEOUT, f"{self.label} did not answer in time"
            ) from error
        except httpx.HTTPError as error:
            raise AdapterError(FailureKind.UNAVAILABLE, f"{self.label} is unreachable") from error
        if response.status_code >= 400:
            raise self._error(response, operation or path)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as error:
            raise AdapterError(
                FailureKind.PARSER, f"{self.label} returned an unreadable response"
            ) from error

    async def capabilities(self):
        try:
            body = await self.request("GET", "/capabilities", operation="capabilities")
        except AdapterError as error:
            if error.kind != FailureKind.NOT_FOUND:
                raise
            # Legacy sidecars expose only /health. Accept it without inventing
            # a contract version that was never declared.
            body = await self.request("GET", "/health", operation="health")
        if not isinstance(body, dict):
            raise AdapterError(FailureKind.PARSER, f"{self.label} returned invalid capabilities")
        contract = str(body.get("contract") or "").strip()
        if contract and not contract.startswith("direct-v1"):
            raise AdapterError(
                FailureKind.UNSUPPORTED,
                f"{self.label} speaks unsupported contract {contract[:40]}",
            )
        operations = body.get("operations")
        protocols = body.get("protocols")
        languages = body.get("languages")
        roles = body.get("roles")
        account = body.get("account")
        provider = str(body.get("provider") or "").strip() or self.label
        self.label = provider
        return Capabilities(
            version=_safe(body.get("version"), 40) or None,
            provider=provider[:120],
            contract=contract or (CONTRACT if "account" in body or "version" in body else None),
            roles=(
                {str(value).strip() for value in roles if str(value).strip()}
                if isinstance(roles, list)
                else set()
            ),
            languages=(
                [str(value).strip().lower()[:20] for value in languages if str(value).strip()][:50]
                if isinstance(languages, list)
                else []
            ),
            operations=(
                {str(value) for value in operations}
                if isinstance(operations, list)
                else {"attempt-tagging", "byte-progress"}
            ),
            protocols=(
                {str(value) for value in protocols} if isinstance(protocols, list) else {"direct"}
            ),
            limitations=(
                [str(value)[:300] for value in body.get("limitations") or []]
                if isinstance(body.get("limitations"), list)
                else [f"Signed in as {_safe(account, 120)}"]
                if account
                else []
            ),
        )

    async def download_location(self, _category=""):
        raise AdapterError(
            FailureKind.UNSUPPORTED,
            "the direct sidecar writes to the folder configured for each transfer",
        )

    async def submit(
        self, *, transfer_id, source_id, files, destination, folder_name, extract=False
    ):
        payload = {
            "transfer_id": transfer_id,
            "source_id": source_id,
            "files": [file.model_dump() for file in files],
            "destination": destination,
            "folder_name": folder_name,
            # The sidecar keeps archives and reports unpacked members
            # separately, so the frozen file list still verifies exactly.
            "extract": bool(extract),
        }
        await self.request("POST", "/transfers", json=payload, operation="submit")
        return transfer_id

    async def status(self, transfer_id):
        body = await self.request("GET", f"/transfers/{transfer_id}", operation="status")
        if not isinstance(body, dict):
            raise AdapterError(FailureKind.PARSER, f"{self.label} returned an invalid transfer")
        return self._state(body)

    async def find(self, *, attempt_tag, torrent_hash=None):
        del torrent_hash
        body = await self.request(
            "GET", "/transfers", params={"tag": attempt_tag}, operation="find"
        )
        # A sidecar may return a bare array; accept an object envelope too so a
        # future API addition cannot silently hide transfers.
        items = body.get("transfers") if isinstance(body, dict) else body
        return [self._state(item) for item in items or [] if isinstance(item, dict)]

    async def cancel(self, transfer_id):
        await self.request("DELETE", f"/transfers/{transfer_id}", operation="cancel")

    def _state(self, body):
        state = str(body.get("state") or "unknown")
        if state == "paused":
            # The recovery observer recognizes the torrent-style paused name.
            state = "pausedDL"
        files = [
            DownloadFile(
                index=index,
                relative_path=str(item.get("relative_path") or ""),
                size_bytes=int(item.get("size_bytes") or 0),
                complete=bool(item.get("complete")),
            )
            for index, item in enumerate(body.get("files") or [])
            if isinstance(item, dict) and item.get("relative_path")
        ]
        total = body.get("total_bytes")
        done = body.get("bytes_downloaded")
        progress = done / total if total else None
        return DirectState(
            progress=progress,
            external_id=str(body.get("transfer_id") or ""),
            state=state if state in STATUS else "unknown",
            completed=bool(body.get("completed")),
            reported_complete=state == "complete",
            failed=state == "failed",
            save_path=str(body.get("save_path") or ""),
            files=files,
            association_verified=True,
            total_bytes=total,
            bytes_downloaded=done,
            speed_bytes_per_sec=body.get("speed_bytes_per_sec"),
            eta_seconds=body.get("eta_seconds"),
            extraction=(
                DirectExtraction.model_validate(body["extraction"])
                if isinstance(body.get("extraction"), dict)
                else None
            ),
        )

    async def manifest(self, *, source_id=None, files=None):
        """Byte-exact sizes for the files a descriptor will freeze.

        Search listing sizes may be rounded or estimated, so a descriptor built
        from them would fail the manifest check against downloaded files. The
        sidecar resolves the real sizes; it answers ``exact: false`` rather
        than inventing a size, and an inexact manifest is never frozen.
        """

        payload = {}
        if source_id:
            payload["source_id"] = str(source_id)
        if files:
            payload["files"] = [
                {"file_id": str(item["file_id"]), "name": str(item.get("name") or "")}
                for item in files
            ]
        body = await self.request("POST", "/manifest", json=payload, operation="manifest")
        if not isinstance(body, dict):
            raise AdapterError(FailureKind.PARSER, f"{self.label} returned an invalid manifest")
        if not body.get("exact"):
            unresolved = [
                _safe(item.get("name") or item.get("file_id"), 120)
                for item in body.get("files") or []
                if not item.get("size_exact")
            ]
            raise AdapterError(
                FailureKind.PARSER,
                "the direct sidecar could not resolve exact file sizes"
                + (f" for {len(unresolved)} file(s)" if unresolved else ""),
            )
        return body

    async def folder_url(self, *, source_id: str, folder_name: str):
        """Resolve the provider's public web directory for a folder result."""
        body = await self.request(
            "POST",
            "/folder-url",
            json={"source_id": str(source_id), "folder_name": str(folder_name)},
            operation="folder-url",
        )
        if not isinstance(body, dict):
            raise AdapterError(FailureKind.PARSER, f"{self.label} returned an invalid folder link")
        return body

    async def search(self, query: str, author: str = "", medium: str | None = None):
        """Run one release search against the sidecar."""
        body = await self.request(
            "POST",
            "/search",
            json={"query": query, "author": author or None, "medium": medium},
            operation="search",
        )
        if isinstance(body, list):
            results = body
        elif isinstance(body, dict):
            results = body.get("results", [])
        else:
            results = None
        if not isinstance(results, list) or len(results) > 500:
            raise AdapterError(FailureKind.PARSER, f"{self.label} returned invalid search results")
        return [item for item in results if isinstance(item, dict)]


async def probe(endpoint: str, token: str = "") -> Capabilities:
    async with asyncio.timeout(TIMEOUT * 2), DirectClient(endpoint, token) as client:
        return await client.capabilities()
