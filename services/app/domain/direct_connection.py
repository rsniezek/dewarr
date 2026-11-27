"""A direct sidecar as a search source and a self-executing downloader.

One integration row owns the endpoint and token. Its ``SourceConnection`` row
makes it searchable and stamps source generations, so changing downloader
settings invalidates old search results exactly once. Dewarr never needs to
know which provider the sidecar talks to.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.direct import (
    DirectClient,
    DirectFile,
    DirectRelease,
    manifest_descriptor,
    releases_from_results,
)
from app.adapters.source_releases import release_value
from app.db.models import AuditEvent, SourceArtifact, SourceConnection
from app.db.session import session_factory
from app.domain import edition_queries
from app.domain.edition_queries import language_allowed
from app.domain.operations import transaction_lock
from app.domain.source_network import check_actor
from app.security import decrypt_secrets, encrypt_secrets

SEARCH_LEASE_SECONDS = 240
MAX_QUERY_VARIANTS = 4


class SearchOutcome(NamedTuple):
    """What the search did, for the caller's progress and evidence columns."""

    releases: list[DirectRelease]
    generation: int
    queries: list[str]
    warnings: list[str]
    provider: str


def _work(argument):
    return {
        "title": str(argument.get("title") or argument.get("q") or ""),
        "authors": [str(author) for author in argument.get("authors") or []],
        "identifiers": [str(value) for value in argument.get("identifiers") or []],
        "series": [item for item in argument.get("series") or [] if isinstance(item, dict)],
    }


def _queries(argument, plan):
    """Query text plus the plan keys that produced it, deduped and bounded.

    The same text can be both the catalog title and an edition title (book 1
    often has the same title in both languages). Keep every key so ranking
    still knows the edition query matched.
    """

    queries: dict[str, tuple[str, list[str], str | None]] = {}

    def add(key: str, value, language: str | None = None) -> None:
        text = " ".join(str(value or "").split())
        if not text:
            return
        canonical = text.casefold()
        existing = queries.get(canonical)
        if existing is None:
            queries[canonical] = (text, [key], language)
        elif key not in existing[1]:
            existing[1].append(key)
            if existing[2] is None:
                queries[canonical] = (existing[0], existing[1], language)

    add("book", argument.get("q"))
    for entry in plan.get("queries") or []:
        add(
            str(entry.get("key") or "edition"),
            entry.get("query"),
            str(entry.get("language") or "").strip() or None,
        )
    return list(queries.values())[:MAX_QUERY_VARIANTS]


async def collect(
    *, endpoint, token, argument, plan=None, provider="direct"
) -> list[DirectRelease]:
    """Run every query variant the sidecar can answer and build releases."""

    medium = argument.get("medium") or "all"
    plan = plan if plan is not None else await edition_queries.plan(_work(argument), medium)
    seen: dict[str, tuple[dict, list[str]]] = {}
    failure: AdapterError | None = None
    async with DirectClient(endpoint, token, provider=provider) as client:
        capabilities = None
        try:
            capabilities = await client.capabilities()
        except AdapterError:
            # A legacy sidecar may omit capabilities but still search. Do not
            # hide results because a diagnostic endpoint is unavailable.
            pass
        if capabilities and capabilities.provider:
            provider = capabilities.provider
        declared = capabilities.languages if capabilities else []
        for query, query_keys, language in _queries(argument, plan):
            if not language_allowed(language, declared):
                continue
            try:
                results = await client.search(
                    query, author="", medium=None if medium == "all" else medium
                )
            except AdapterError as error:
                failure = failure or error
                continue
            for result in results:
                source_id = str(result.get("source_id") or "")
                if not source_id:
                    continue
                existing = seen.get(source_id)
                if existing is None:
                    seen[source_id] = (result, list(query_keys))
                else:
                    for key in query_keys:
                        if key not in existing[1]:
                            existing[1].append(key)
    if not seen and failure is not None:
        raise failure
    return releases_from_results(
        [{**result, "query_keys": keys} for result, keys in seen.values()],
        provider=provider,
        resolutions=plan.get("matches") or plan.get("editions") or [],
        observed_at=argument.get("observed_at") or datetime.now(UTC),
    )


def candidate_key(downloader) -> str:
    return f"direct:{downloader.id.hex[:8]}"


async def source_for(db, downloader):
    return await db.scalar(
        select(SourceConnection).where(SourceConnection.integration_id == downloader.id)
    )


async def sync_source(db, downloader):
    """Mirror a direct downloader into its search-source row."""

    if downloader.kind != "direct":
        return None
    source = await source_for(db, downloader)
    if source is None:
        # A pre-migration row may not have been linkable by integration id.
        # Adopt an unlinked direct row with the same endpoint instead of
        # creating a duplicate source.
        source = await db.scalar(
            select(SourceConnection).where(
                SourceConnection.source_type == "direct",
                SourceConnection.integration_id.is_(None),
                SourceConnection.base_url == downloader.base_url,
            )
        )
    if source is None:
        key = candidate_key(downloader)
        if await db.get(SourceConnection, key):
            key = f"direct:{downloader.id.hex[:12]}"
        source = SourceConnection(key=key, generation=max(1, downloader.credential_generation or 1))
        db.add(source)
    source.name = downloader.name
    source.source_type = "direct"
    source.integration_id = downloader.id
    source.base_url = downloader.base_url
    source.enabled = downloader.enabled
    source.encrypted_secrets = downloader.encrypted_secrets
    source.generation = max(1, downloader.credential_generation or source.generation)
    source.status = downloader.status
    source.last_error = downloader.last_error
    source.last_success_at = downloader.last_success_at
    source.last_checked_at = downloader.last_checked_at
    source.deleted_at = None
    return source


async def _source(db, source_key, *, user_id=None):
    source = await db.get(SourceConnection, source_key, populate_existing=True)
    if not source or not source.enabled or source.source_type != "direct":
        raise HTTPException(409, "Direct source settings changed. Start a new search.")
    if user_id is not None:
        await check_actor(db, user_id)
    return source


async def search(user_id, source_key, argument, *, expected_generation, plan=None):
    """Search one direct sidecar (mirrors the Soulseek lease).

    ``plan`` is the shared source query plan built for the whole search. Using
    it keeps the catalog title, edition terms and resolution evidence identical
    for every source and avoids a second metadata-provider lookup.
    """

    token = uuid4()
    async with session_factory()() as db, db.begin():
        source = await db.get(SourceConnection, source_key)
        if (
            not source
            or not source.enabled
            or source.source_type != "direct"
            or source.generation != expected_generation
        ):
            raise HTTPException(409, "Direct source settings changed. Start a new search.")
        await check_actor(db, user_id)
        now = datetime.now(UTC)
        if source.lease_until and source.lease_until > now:
            raise AdapterError(
                FailureKind.RATE_LIMIT,
                "The direct source is busy with another search.",
                retry_after=2,
            )
        endpoint, generation = source.base_url, source.generation
        provider = source.name or "direct"
        shared_secret = decrypt_secrets(source.encrypted_secrets).get("token", "")
        source.lease_token, source.lease_until = (
            token,
            now + timedelta(seconds=SEARCH_LEASE_SECONDS),
        )

    failure = None
    releases = None
    plan = plan if plan is not None else {"matches": [], "queries": [], "warnings": []}
    try:
        if not plan.get("queries"):
            plan = await edition_queries.plan(_work(argument), argument.get("medium") or "all")
        releases = await collect(
            endpoint=endpoint,
            token=shared_secret,
            argument=argument,
            plan=plan,
            provider=provider,
        )
    except AdapterError as error:
        failure = error

    async with session_factory()() as db, db.begin():
        source = await db.get(SourceConnection, source_key)
        if not source or source.lease_token != token:
            raise HTTPException(409, "Direct source settings changed during this search")
        source.lease_token, source.lease_until = None, None
        changed = source.generation != generation or not source.enabled
        if not changed:
            source.last_checked_at = datetime.now(UTC)
            source.status = failure.kind.value if failure else "connected"
            source.last_error = str(failure) if failure else None
            if not failure:
                source.last_success_at = datetime.now(UTC)
    if changed:
        raise HTTPException(409, "Direct source settings changed during this search")
    if failure:
        raise failure
    return SearchOutcome(
        releases=releases,
        generation=generation,
        queries=[query for query, _keys, _language in _queries(argument, plan)],
        warnings=list(plan.get("warnings") or []),
        provider=releases[0].provider if releases else provider,
    )


async def folder_url(user_id, source_key, release):
    """Resolve a folder's public web path when the sidecar supports it."""
    async with session_factory()() as db:
        source = await _source(db, source_key, user_id=user_id)
        endpoint = source.base_url
        token = decrypt_secrets(source.encrypted_secrets).get("token", "")
        provider = source.name or "direct"
        await db.rollback()
    async with DirectClient(endpoint, token, provider=provider) as client:
        return await client.folder_url(
            # A single matching file from a bulk folder still names its folder.
            source_id=release.details.get("folder_source_id") or release.source_id,
            folder_name=release.folder_name or release.title,
        )


async def persist_manifest(user_id, source_key, release, generation):
    """Freeze a byte-exact direct file list as a source artifact.

    Search sizes may be estimates, so the file list a transfer will be
    compared against is resolved through the sidecar's ``/manifest`` here,
    once, before anything is selected. Serializing the list gives the artifact
    its identity, like a torrent's infohash.
    """

    async with session_factory()() as db:
        source = await _source(db, source_key, user_id=user_id)
        if source.generation != generation:
            raise HTTPException(409, "Direct source settings changed. Search again.")
        endpoint = source.base_url
        token = decrypt_secrets(source.encrypted_secrets).get("token", "")
        provider = source.name or "direct"
        await db.rollback()

    async with DirectClient(endpoint, token, provider=provider) as client:
        manifest = await client.manifest(
            source_id=release.source_id,
            files=[{"file_id": item.file_id, "name": item.name} for item in release.files],
        )
    descriptor, content, files = manifest_descriptor(release, manifest)
    digest = hashlib.sha256(content).hexdigest()
    # The frozen release carries the byte-exact list the descriptor uses, so
    # the selection, the transfer request and the completion check agree.
    updated = release.model_copy(
        update={
            "files": [
                DirectFile(
                    file_id=str(item["file_id"]),
                    name=str(item["name"]),
                    size_bytes=int(item["size_bytes"]),
                )
                for item in files
            ],
            "size_exact": True,
            "size_bytes": descriptor.torrent_bytes,
            "limitation": None,
            "details": {**release.details, "files": files, "size_exact": True},
        }
    )

    async with session_factory()() as db, db.begin():
        await transaction_lock(db, f"source:{source_key}")
        await check_actor(db, user_id)
        source = await db.get(SourceConnection, source_key, populate_existing=True)
        if not source or not source.enabled or source.generation != generation:
            raise HTTPException(409, "Direct source settings changed. Search again.")
        existing = await db.scalar(
            select(SourceArtifact).where(
                SourceArtifact.owner_id == user_id,
                SourceArtifact.source_key == source_key,
                SourceArtifact.source_id == release.source_id,
                SourceArtifact.source_generation == generation,
                SourceArtifact.sha256 == digest,
            )
        )
        if existing:
            return existing.id, release_value(source_key, existing.release_snapshot)
        row = SourceArtifact(
            owner_id=user_id,
            source_key=source_key,
            source_id=release.source_id,
            source_generation=generation,
            sha256=digest,
            descriptor=descriptor.model_dump(mode="json"),
            encrypted_content=encrypt_secrets({"manifest": base64.b64encode(content).decode()}),
            release_snapshot=updated.model_dump(mode="json"),
        )
        db.add(row)
        await db.flush()
        db.add(AuditEvent(actor_id=user_id, action="source.artifact.inspected", entity_id=row.id))
        return row.id, updated
