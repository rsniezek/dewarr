"""Chomikuj direct downloads through a chomikujd sidecar.

The sidecar owns the chomikuj account and performs the transfer (ticket ->
stream -> .part -> finalize), the same way slskd owns Soulseek transfers.
Dewarr only submits a frozen file list and observes progress, so this module
is a thin, redaction-safe HTTP client.

Protocol notes: the sidecar API is local-only, carries no credentials in
responses, and reports per-file byte progress so inspections can compare
exactly against the saved descriptor.

Search results are *source claims*: a folder name and a byte-estimated file
list. Sizes are kilobytes upstream, so a release is never frozen from a search
result; ``manifest()`` supplies byte-exact sizes first. A Polish title is a
different title to dewarr, so a release that belongs to an English work carries
``details["edition_resolution"]`` produced by ``domain.edition_resolution``.
"""

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote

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
from app.adapters.torrent_descriptor import TorrentDescriptor, TorrentFile

TIMEOUT = 15
STATUS = {"queued", "transferring", "finalizing", "complete", "failed", "paused"}


class ChomikujExtractedFile(BaseModel):
    path: str = Field(min_length=1)
    size_bytes: int = Field(ge=0)


class ChomikujExtraction(BaseModel):
    """What the sidecar unpacked next to the download (archives are kept)."""

    model_config = ConfigDict(extra="ignore")

    state: str
    archive: str | None = None
    files: int = 0
    bytes: int = 0
    error: str | None = None
    members: list[ChomikujExtractedFile] = Field(default_factory=list)


class ChomikujState(DownloadState):
    reported_complete: bool = False
    extraction: ChomikujExtraction | None = None
    progress: float | None = Field(default=None, ge=0, le=1)
    total_bytes: int | None = Field(default=None, ge=0)
    bytes_downloaded: int | None = Field(default=None, ge=0)
    speed_bytes_per_sec: int | None = Field(default=None, ge=0)
    eta_seconds: int | None = Field(default=None, ge=0)
    failed: bool = False


class ChomikujFile(BaseModel):
    file_id: str
    name: str
    size_bytes: int = Field(ge=0)


# A folder title is user-written, but Polish uploads usually say what they are
# ("audiobook", "czyta Albert Osik", "67 kbps"), which is the only medium hint
# when every file name is extensionless or the folder is one big archive.
_AUDIO_TITLE = re.compile(
    r"\b(audiobook|audiobooki|słuchowisko|sluchowisko|czyta|lektor|kbps|mp3|m4a|m4b)\b",
    re.IGNORECASE,
)
_EBOOK_TITLE = re.compile(r"\b(epub|pdf|mobi|azw3|ebook|e-book)\b", re.IGNORECASE)


def medium_from_names(*values: Any) -> Literal["audio", "ebook"] | None:
    text = " ".join(str(value or "") for value in values)
    if _AUDIO_TITLE.search(text):
        return "audio"
    if _EBOOK_TITLE.search(text):
        return "ebook"
    return None


AUDIO_FORMATS = frozenset(
    {"mp3", "m4a", "m4b", "flac", "ogg", "opus", "wav", "aac", "wma", "ape", "alac"}
)
EBOOK_FORMATS = frozenset(
    {"epub", "mobi", "azw3", "azw", "pdf", "fb2", "djvu", "txt", "rtf", "doc", "docx", "html"}
)


class ChomikujRelease(Release):
    """One chomikuj folder (or single file) as a source observation."""

    source: Literal["chomikuj"] = "chomikuj"
    title: str
    protocol: Literal["direct"] = "direct"
    observed_at: datetime
    folder_id: str | None = None
    folder_name: str | None = None
    account_id: str | None = None
    files: list[ChomikujFile] = Field(default_factory=list)
    # Byte-exactness of the listed sizes: false for search results, true after
    # the sidecar's /manifest resolves Content-Length per file.
    size_exact: bool = False
    acquisition_supported: bool = True
    limitation: str | None = None


def _format(name: str) -> str:
    """A real extension only: "02.Bratobójca - Jay Kristoff" has none."""

    extension = os.path.splitext(str(name or ""))[1].lstrip(".").lower()
    return extension if re.fullmatch(r"[a-z0-9]{1,5}", extension) else ""


def result_formats(result: dict[str, Any], files: list[dict[str, Any]]) -> list[str]:
    """Extensions from file names plus the type chomikujd reported.

    chomikuj names frequently carry no extension at all ("... Wojna Lotosowa
    (2) epub"), so the reported file type is the only format evidence there.
    """

    formats = {_format(item.get("name")) for item in files} - {""}
    reported = str(result.get("file_type") or "").strip().lower()
    # chomikujd falls back to the text after a dot in an extensionless name
    # ("01. Dungeon Crawler Carl - Matt Dinniman"), which is not a format.
    if re.fullmatch(r"[a-z0-9]{1,5}", reported):
        formats.add(reported)
    return sorted(formats)


def result_medium(
    files: list[dict[str, Any]], formats: list[str] | None = None
) -> Literal["audio", "ebook"] | None:
    formats = set(
        formats if formats is not None else {_format(item.get("name")) for item in files}
    ) - {""}
    if formats & AUDIO_FORMATS:
        return "audio"
    if formats & EBOOK_FORMATS:
        return "ebook"
    return None


def _resolution_for(
    result: dict[str, Any], resolutions: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Attach an edition resolution only when its title names this folder.

    chomikuj folders are user-named, so the folder title ("Wojna Lotosowa") and
    the volume title ("Bratobójca") rarely agree. The edition title or its
    series+volume has to appear in the folder or file names; nothing is guessed.
    """

    from app.domain.catalog_titles import parse_title_labels
    from app.domain.edition_resolution import title_key
    from app.domain.series_identity import position_key

    names = [
        result.get("title"),
        result.get("folder_name"),
        *(item.get("name") for item in result.get("files") or []),
    ]
    haystack = " ".join(title_key(value) for value in names)
    if not haystack.strip():
        return None
    tokens = haystack.split()
    # A name may spell out a volume ("..., Book 3"). When it does, that volume
    # has to be the resolved edition's volume: "Dungeon Crawler Carl" is both a
    # series and its first book, so a bare title match used to attach book 1's
    # Polish edition to a folder holding book 3.
    explicit_positions = {
        position_key(labels.sequence)
        for value in names
        if (labels := parse_title_labels(str(value or ""))).sequence
    } - {None}

    def volume_token(value: str, index: str) -> bool:
        cleaned = value.strip(".-_()[]")
        return bool(cleaned) and cleaned.lstrip("0") == index

    for resolution in resolutions:
        value_index = position_key(str(resolution.get("series_index") or "").strip())
        if value_index is not None and explicit_positions - {value_index}:
            continue
        isbn = str(resolution.get("isbn") or "").strip()
        if isbn and isbn in haystack:
            return {**resolution, "release_match": "isbn"}
        asin = str(resolution.get("asin") or "").strip()
        if asin and asin.casefold() in haystack:
            return {**resolution, "release_match": "asin"}
        title = title_key(resolution.get("title"))
        if title and len(title) >= 4 and title in haystack:
            return {**resolution, "release_match": "title"}
        series = title_key(resolution.get("series"))
        index = str(resolution.get("series_index") or "").strip()
        if (
            series
            and index
            and series in haystack
            and any(volume_token(token, index) for token in tokens)
        ):
            return {**resolution, "release_match": "series-volume"}
    return None


def release_from_result(
    result: dict[str, Any],
    *,
    resolutions: list[dict[str, Any]] | None = None,
    observed_at: datetime,
) -> ChomikujRelease:
    """Build a source release from one chomikujd /search result (no I/O)."""

    files = [
        ChomikujFile(
            file_id=str(item.get("file_id")),
            name=str(item.get("name")),
            size_bytes=max(0, int(item.get("size_bytes") or 0)),
        )
        for item in result.get("files") or []
        if item.get("file_id") and item.get("name")
    ]
    title = str(result.get("title") or (files[0].name if files else "")).strip()
    resolution = _resolution_for(result, resolutions or [])
    formats = result_formats(result, [item.model_dump() for item in files])
    details: dict[str, Any] = {
        "source_id": str(result.get("source_id") or ""),
        "folder_id": result.get("folder_id"),
        "folder_name": result.get("folder_name"),
        "account_id": result.get("account_id"),
        "files": [item.model_dump() for item in files],
        "size_exact": bool(result.get("size_exact")),
    }
    # Search may split a bulk folder into one result per matching file. Keep
    # that scope explicit: the transfer uses only this list, while the folder
    # link still resolves through folder_source_id.
    for key in ("single_file", "bulk_folder", "folder_source_id"):
        if result.get(key):
            details[key] = result[key]
    query_keys = result.get("query_keys")
    if isinstance(query_keys, list) and query_keys:
        details["query_keys"] = [str(key) for key in query_keys]
    account_name = str(result.get("account_name") or "").strip()
    if account_name:
        # The uploader's page is the reliable public entry point: a folder can
        # sit anywhere in that tree, while the search only knows its leaf name.
        details["account_name"] = account_name
        details["web_url"] = f"https://chomikuj.pl/{quote(account_name, safe='')}"
    medium = result_medium([item.model_dump() for item in files], formats)
    if medium is None:
        inferred = medium_from_names(
            title, result.get("folder_name"), *(item.name for item in files)
        )
        if inferred:
            medium = inferred
            details["medium_basis"] = "release_title"
    language = None
    if resolution:
        details["edition_resolution"] = resolution
        # A series+volume match locates an edition for review; it is not
        # evidence that this file is that Polish edition. Claiming the
        # language here made English ebooks pass a Polish request.
        if resolution.get("confidence") == "corroborated" and resolution.get("release_match") in {
            "title",
            "isbn",
            "asin",
        }:
            language = resolution.get("language")
            details["language_basis"] = "edition_resolution"
    return ChomikujRelease(
        source_id=str(result.get("source_id") or ""),
        raw_title=str(result.get("raw_title") or title),
        title=title,
        observed_at=observed_at,
        medium=medium,
        formats=formats,
        size_bytes=sum(item.size_bytes for item in files) or None,
        language=language,
        folder_id=(str(result["folder_id"]) if result.get("folder_id") is not None else None),
        folder_name=result.get("folder_name"),
        account_id=(str(result["account_id"]) if result.get("account_id") is not None else None),
        files=files,
        size_exact=bool(result.get("size_exact")),
        details=details,
        limitation=(
            None
            if result.get("size_exact")
            else "Listing sizes are KB-rounded; /manifest is required before freezing"
        ),
    )


def releases_from_results(
    results: list[dict[str, Any]],
    *,
    resolutions: list[dict[str, Any]] | None = None,
    observed_at: datetime,
) -> list[ChomikujRelease]:
    return [
        release_from_result(result, resolutions=resolutions, observed_at=observed_at)
        for result in results
    ]


_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f]")
_MAX_COMPONENT = 180


def _safe_component(value: Any, fallback: str) -> str:
    """Mirror chomikujd's transfer sanitization.

    The descriptor must name the path the sidecar actually writes, or the
    completion check would reject a correct transfer.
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
    release: ChomikujRelease, manifest: dict[str, Any]
) -> tuple[TorrentDescriptor, bytes, list[dict[str, Any]]]:
    """Freeze a byte-exact chomikuj file list without pretending it is a torrent.

    ``/manifest`` resolved every Content-Length, and the names are sanitized the
    way chomikujd writes them, so the frozen list can be compared exactly with
    the completed transfer. The returned details are the same names and sizes,
    ready to replace the KB-rounded search list.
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
            raise AdapterError(FailureKind.PARSER, "chomikujd manifest is incomplete")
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
        raise AdapterError(FailureKind.PARSER, "chomikujd manifest returned no files")
    content = json.dumps(
        {
            "source_id": release.source_id,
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
            parser="chomikuj-file-list",
        ),
        content,
        details,
    )


def _safe(value, limit=300):
    text = str(value or "")
    return text[:limit]


class ChomikujClient:
    """JSON client for the local chomikujd daemon."""

    def __init__(self, endpoint: str, token: str = ""):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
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
        if response.status_code in {400, 404, 409, 422}:
            kind = FailureKind.PARSER if response.status_code == 400 else FailureKind.NOT_FOUND
            return AdapterError(kind, f"chomikujd rejected {operation}: {_safe(detail)}")
        if response.status_code in {401, 403}:
            return AdapterError(FailureKind.AUTHENTICATION, "chomikujd refused the request")
        if response.status_code == 429:
            return AdapterError(
                FailureKind.RATE_LIMIT,
                "chomikujd is rate limited",
                retry_after=30,
            )
        return AdapterError(
            FailureKind.UNAVAILABLE,
            f"chomikujd could not answer {operation}",
        )

    async def request(self, method, path, *, json=None, params=None, operation=None):
        try:
            response = await self.client.request(method, path, json=json, params=params)
        except httpx.TimeoutException as error:
            raise AdapterError(FailureKind.TIMEOUT, "chomikujd did not answer in time") from error
        except httpx.HTTPError as error:
            raise AdapterError(FailureKind.UNAVAILABLE, "chomikujd is unreachable") from error
        if response.status_code >= 400:
            raise self._error(response, operation or path)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as error:
            raise AdapterError(
                FailureKind.PARSER, "chomikujd returned an unreadable response"
            ) from error

    async def capabilities(self):
        body = await self.request("GET", "/health", operation="health")
        account = body.get("account")
        return Capabilities(
            version=_safe(body.get("version"), 40) or None,
            operations={"attempt-tagging", "byte-progress"},
            protocols={"direct"},
            limitations=[f"Signed in as {account}"] if account else [],
        )

    async def download_location(self, _category=""):
        raise AdapterError(
            FailureKind.UNSUPPORTED,
            "chomikujd writes to the folder configured for each transfer",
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
            # The sidecar keeps the archives and reports the unpacked members
            # separately, so the frozen file list still verifies exactly.
            "extract": bool(extract),
        }
        await self.request("POST", "/transfers", json=payload, operation="submit")
        return transfer_id

    async def status(self, transfer_id):
        body = await self.request("GET", f"/transfers/{transfer_id}", operation="status")
        return self._state(body)

    async def find(self, *, attempt_tag):
        body = await self.request(
            "GET", "/transfers", params={"tag": attempt_tag}, operation="find"
        )
        # chomikujd returns a bare array; accept an object envelope too so a
        # future API addition cannot silently hide transfers.
        items = body.get("transfers") if isinstance(body, dict) else body
        return [self._state(item) for item in items or []]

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
            if item.get("relative_path")
        ]
        total = body.get("total_bytes")
        done = body.get("bytes_downloaded")
        progress = done / total if total else None
        return ChomikujState(
            progress=progress,
            external_id=str(body.get("transfer_id") or ""),
            state=state if state in STATUS else "unknown",
            completed=bool(body.get("completed")),
            reported_complete=state == "complete",
            failed=state == "failed",
            save_path=str(body.get("save_path") or ""),
            files=files,
            association_verified=True,
            total_bytes=body.get("total_bytes"),
            bytes_downloaded=body.get("bytes_downloaded"),
            speed_bytes_per_sec=body.get("speed_bytes_per_sec"),
            eta_seconds=body.get("eta_seconds"),
            extraction=(
                ChomikujExtraction.model_validate(body["extraction"])
                if isinstance(body.get("extraction"), dict)
                else None
            ),
        )

    async def manifest(self, *, source_id=None, files=None):
        """Byte-exact sizes for the files a descriptor will freeze.

        chomikuj listing sizes are whole kilobytes, so a descriptor built from
        them would fail the manifest check against the downloaded files. The
        sidecar resolves the real sizes from the signed download; it answers
        ``exact: false`` rather than inventing a size, and an inexact manifest
        must never be frozen.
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
        if not body.get("exact"):
            unresolved = [
                _safe(item.get("name") or item.get("file_id"), 120)
                for item in body.get("files") or []
                if not item.get("size_exact")
            ]
            raise AdapterError(
                FailureKind.PARSER,
                "chomikujd could not resolve exact file sizes"
                + (f" for {len(unresolved)} file(s)" if unresolved else ""),
            )
        return body

    async def folder_url(self, *, source_id: str, folder_name: str):
        """Resolve the chomikuj.pl web directory for a folder search result."""
        return await self.request(
            "POST",
            "/folder-url",
            json={"source_id": str(source_id), "folder_name": str(folder_name)},
            operation="folder-url",
        )

    async def search(self, query: str, author: str = "", medium: str | None = None):
        """Release search; used by the source adapter in a later patch."""
        body = await self.request(
            "POST",
            "/search",
            json={"query": query, "author": author or None, "medium": medium},
            operation="search",
        )
        return body.get("results", [])


async def probe(endpoint: str, token: str = "") -> Capabilities:
    async with asyncio.timeout(TIMEOUT * 2), ChomikujClient(endpoint, token) as client:
        return await client.capabilities()
