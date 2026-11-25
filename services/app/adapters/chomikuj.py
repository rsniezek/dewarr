"""Chomikuj direct downloads through a chomikujd sidecar.

The sidecar owns the chomikuj account and performs the transfer (ticket ->
stream -> .part -> finalize), the same way slskd owns Soulseek transfers.
Dewarr only submits a frozen file list and observes progress, so this module
is a thin, redaction-safe HTTP client.

Protocol notes: the sidecar API is local-only, carries no credentials in
responses, and reports per-file byte progress so inspections can compare
exactly against the saved descriptor.
"""

import asyncio

import httpx
from pydantic import BaseModel, Field

from app.adapters.contracts import (
    AdapterError,
    Capabilities,
    DownloadFile,
    DownloadState,
    FailureKind,
)

TIMEOUT = 15
STATUS = {"queued", "transferring", "finalizing", "complete", "failed", "paused"}


class ChomikujState(DownloadState):
    reported_complete: bool = False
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

    async def submit(self, *, transfer_id, source_id, files, destination, folder_name):
        payload = {
            "transfer_id": transfer_id,
            "source_id": source_id,
            "files": [file.model_dump() for file in files],
            "destination": destination,
            "folder_name": folder_name,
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
