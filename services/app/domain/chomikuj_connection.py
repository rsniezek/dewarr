"""chomikuj.pl as a search source: the sidecar that also performs downloads.

There is one chomikuj endpoint, configured once as a downloader (kind
``chomikuj``). The search source row mirrors that downloader so
``book_sources`` can enumerate it, and so the generation it stamps on a search
changes exactly when the downloader settings do. Nothing is configured twice.

A search runs the English query and, when a Lubimy Czytać provider is
configured, the Polish edition queries resolved for this work. Results keep
their Polish folder titles; the resolution travels as evidence
(``details["edition_resolution"]``) so assessment can accept them without
pretending the translated title is the English one.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from app.adapters.chomikuj import (
    ChomikujClient,
    ChomikujFile,
    ChomikujRelease,
    releases_from_results,
)
from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.lubimyczytac import LubimyCzytacClient
from app.adapters.source_releases import release_value
from app.config import get_settings
from app.db.models import AuditEvent, SourceArtifact, SourceConnection
from app.db.session import session_factory
from app.domain import edition_resolution
from app.domain.operations import transaction_lock
from app.domain.source_network import check_actor
from app.security import decrypt_secrets, encrypt_secrets

KEY = "chomikuj"
SEARCH_LEASE_SECONDS = 240
# The provider scrapes one page per match, so a search must not wait on it
# forever: a timeout degrades to the English query.
PLAN_TIMEOUT_SECONDS = 45
MAX_QUERY_VARIANTS = 4


class SearchOutcome(NamedTuple):
    """What the search did, for the caller's progress and evidence columns."""

    releases: list[ChomikujRelease]
    generation: int
    queries: list[str]
    warnings: list[str]


async def sync_source(db, downloader):
    """Mirror a chomikuj downloader row into the search-source row."""

    if downloader.kind != KEY:
        return None
    source = await db.get(SourceConnection, KEY)
    if source is None:
        source = SourceConnection(key=KEY, generation=max(1, downloader.credential_generation or 1))
        db.add(source)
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


def _work(argument):
    return {
        "title": str(argument.get("title") or argument.get("q") or ""),
        "authors": [str(author) for author in argument.get("authors") or []],
        "identifiers": [str(value) for value in argument.get("identifiers") or []],
        "series": [item for item in argument.get("series") or [] if isinstance(item, dict)],
    }


async def _edition_plan(work, medium):
    """Resolve Polish editions, fail-open and cached per work."""

    settings = get_settings()
    if not settings.lubimyczytac_url:
        return {
            "matches": [],
            "queries": [],
            "warnings": [
                "Polish edition lookup is not configured (BOOK_LUBIMYCZYTAC_URL); "
                "searching the English title only"
            ],
        }

    async def load():
        async with LubimyCzytacClient(
            settings.lubimyczytac_url, settings.lubimyczytac_token.get_secret_value()
        ) as client:
            try:
                async with asyncio.timeout(PLAN_TIMEOUT_SECONDS):
                    return await edition_resolution.plan(client, work, medium=medium)
            except (TimeoutError, AdapterError) as error:
                # Never fail the source search because the Polish catalog is slow.
                return {
                    "failed": True,
                    "matches": [],
                    "queries": [],
                    "warnings": [f"Polish edition lookup skipped: {error}"],
                }

    return await edition_resolution.cached_plan(
        work, medium, load, cacheable=lambda result: not result.get("failed")
    )


def _queries(argument, plan):
    """Query text plus the plan keys that produced it, deduped and bounded.

    The same text can be both the catalog title and a Polish edition title
    (book 1 is "Dungeon Crawler Carl" in both languages). Keep every key so
    ranking still knows the Polish query matched.
    """

    queries: dict[str, tuple[str, list[str]]] = {}

    def add(key: str, value) -> None:
        text = " ".join(str(value or "").split())
        if not text:
            return
        canonical = text.casefold()
        existing = queries.get(canonical)
        if existing is None:
            queries[canonical] = (text, [key])
        elif key not in existing[1]:
            existing[1].append(key)

    add("book", argument.get("q"))
    for entry in plan.get("queries") or []:
        add(str(entry.get("key") or "edition"), entry.get("query"))
    return list(queries.values())[:MAX_QUERY_VARIANTS]


async def collect(*, endpoint, token, argument, plan=None) -> list[ChomikujRelease]:
    """Run every query variant against chomikujd and build source releases."""

    medium = argument.get("medium") or "all"
    plan = plan if plan is not None else await _edition_plan(_work(argument), medium)
    seen: dict[str, tuple[dict, list[str]]] = {}
    failure: AdapterError | None = None
    async with ChomikujClient(endpoint, token) as client:
        for query, query_keys in _queries(argument, plan):
            try:
                # No author filter: chomikujd matches it as a substring, and
                # Polish uploads write "Kristoff Jay" as often as "Jay Kristoff".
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
        resolutions=plan.get("matches") or [],
        observed_at=argument.get("observed_at") or datetime.now(UTC),
    )


async def search(user_id, argument, *, expected_generation):
    """Search chomikuj.pl for one source unit (mirrors the Soulseek lease)."""

    token = uuid4()
    async with session_factory()() as db, db.begin():
        source = await db.get(SourceConnection, KEY)
        if not source or not source.enabled or source.generation != expected_generation:
            raise HTTPException(409, "chomikuj.pl settings changed. Start a new search.")
        await check_actor(db, user_id)
        now = datetime.now(UTC)
        if source.lease_until and source.lease_until > now:
            raise AdapterError(
                FailureKind.RATE_LIMIT,
                "chomikuj.pl is busy with another search.",
                retry_after=2,
            )
        endpoint, generation = source.base_url, source.generation
        shared_secret = decrypt_secrets(source.encrypted_secrets).get("token", "")
        source.lease_token, source.lease_until = (
            token,
            now + timedelta(seconds=SEARCH_LEASE_SECONDS),
        )

    failure = None
    releases = None
    plan = {"matches": [], "queries": [], "warnings": []}
    try:
        plan = await _edition_plan(_work(argument), argument.get("medium") or "all")
        releases = await collect(
            endpoint=endpoint, token=shared_secret, argument=argument, plan=plan
        )
    except AdapterError as error:
        failure = error

    async with session_factory()() as db, db.begin():
        source = await db.get(SourceConnection, KEY)
        if not source or source.lease_token != token:
            raise HTTPException(409, "chomikuj.pl settings changed during this search")
        source.lease_token, source.lease_until = None, None
        changed = source.generation != generation or not source.enabled
        if not changed:
            source.last_checked_at = datetime.now(UTC)
            source.status = failure.kind.value if failure else "connected"
            source.last_error = str(failure) if failure else None
            if not failure:
                source.last_success_at = datetime.now(UTC)
    if changed:
        raise HTTPException(409, "chomikuj.pl settings changed during this search")
    if failure:
        raise failure
    return SearchOutcome(
        releases=releases,
        generation=generation,
        queries=[query for query, _ in _queries(argument, plan)],
        warnings=list(plan.get("warnings") or []),
    )


async def folder_url(user_id, release):
    """Resolve a chomikuj folder's public web path, when the API can."""
    async with session_factory()() as db, db.begin():
        await check_actor(db, user_id)
        source = await db.get(SourceConnection, KEY)
        if not source or not source.enabled:
            raise HTTPException(409, "chomikuj.pl is not enabled")
        endpoint = source.base_url
        token = decrypt_secrets(source.encrypted_secrets).get("token", "")
    async with ChomikujClient(endpoint, token) as client:
        return await client.folder_url(
            # A single matching file from a bulk folder still names its folder.
            source_id=release.details.get("folder_source_id") or release.source_id,
            folder_name=release.folder_name or release.title,
        )


async def persist_manifest(user_id, release, generation):
    """Freeze a byte-exact chomikuj file list as a source artifact.

    The search only knows KB-rounded sizes, so the file list a transfer will be
    compared against is resolved through the sidecar's ``/manifest`` here, once,
    before anything is selected. Serializing the list gives the artifact its
    identity, like a torrent's infohash.
    """

    from app.adapters.chomikuj import manifest_descriptor

    async with session_factory()() as db:
        await check_actor(db, user_id)
        source = await db.get(SourceConnection, KEY)
        if not source or not source.enabled or source.generation != generation:
            raise HTTPException(409, "chomikuj.pl settings changed. Search again.")
        endpoint = source.base_url
        token = decrypt_secrets(source.encrypted_secrets).get("token", "")
        await db.rollback()

    async with ChomikujClient(endpoint, token) as client:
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
                ChomikujFile(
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
        await transaction_lock(db, f"source:{KEY}")
        await check_actor(db, user_id)
        source = await db.get(SourceConnection, KEY, populate_existing=True)
        if not source or not source.enabled or source.generation != generation:
            raise HTTPException(409, "chomikuj.pl settings changed. Search again.")
        existing = await db.scalar(
            select(SourceArtifact).where(
                SourceArtifact.owner_id == user_id,
                SourceArtifact.source_key == KEY,
                SourceArtifact.source_id == release.source_id,
                SourceArtifact.source_generation == generation,
                SourceArtifact.sha256 == digest,
            )
        )
        if existing:
            return existing.id, release_value(KEY, existing.release_snapshot)
        row = SourceArtifact(
            owner_id=user_id,
            source_key=KEY,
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
