"""Soulseek settings live on a source connection and the slskd downloader together."""

import math
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.slskd import SEARCH_BUDGET_SECONDS, SEARCH_CALL_TIMEOUT, SlskdClient
from app.db.models import AuditEvent, Integration, SourceConnection
from app.db.session import session_factory
from app.domain.downloaders import SETTINGS_LOCK, remember_download_root
from app.domain.operations import transaction_lock
from app.domain.source_network import check_actor
from app.importing.storage import prune_unused_sources
from app.security import decrypt_secrets, encrypt_secrets

# Cover a timed-out create, the search poll, the response fetch, and the delete.
LEASE_SECONDS = SEARCH_CALL_TIMEOUT * 3 + SEARCH_BUDGET_SECONDS + 15
TEST_INTERVAL = 2


def blank_config():
    return {"save_path": "", "category": "", "mappings": [], "client_managed": True}


async def integration(db):
    return await db.scalar(
        select(Integration)
        .where(
            Integration.kind == "slskd",
            Integration.owner_id.is_(None),
            Integration.deleted_at.is_(None),
        )
        .order_by(Integration.created_at)
        .limit(1)
    )


async def save(db, admin, body):
    await transaction_lock(db, SETTINGS_LOCK)
    await transaction_lock(db, "source:slskd")
    source = await db.get(SourceConnection, "slskd")
    client = await integration(db)
    current = source.generation if source else 0
    if current != body.expected_generation:
        raise HTTPException(409, "Soulseek settings changed. Reload before saving.")
    if source and body.expected_enabled is not None and source.enabled != body.expected_enabled:
        raise HTTPException(409, "Soulseek availability changed. Reload before saving.")
    secrets = decrypt_secrets(source.encrypted_secrets) if source else {}
    if (not source or source.base_url != body.base_url) and not body.api_key:
        raise HTTPException(422, "Enter an API key when connecting slskd")
    if body.api_key:
        secrets["api_key"] = body.api_key.get_secret_value()
    if "api_key" not in secrets:
        raise HTTPException(422, "Enter an API key when connecting slskd")
    if (
        source
        and client
        and source.base_url == body.base_url == client.base_url
        and decrypt_secrets(client.encrypted_secrets) == {"api_key": secrets["api_key"]}
        and decrypt_secrets(source.encrypted_secrets) == secrets
    ):
        source.enabled = client.enabled = body.enabled
        db.add(AuditEvent(actor_id=admin.id, action="source.slskd.updated", entity_id=client.id))
        return source, client
    if not source:
        source = SourceConnection(key="slskd", generation=0)
        db.add(source)
    if not client:
        client = Integration(kind="slskd", name="Soulseek", credential_generation=0)
        db.add(client)
    encoded = encrypt_secrets({"api_key": secrets["api_key"]})
    source.deleted_at = None
    source.base_url = body.base_url
    source.enabled = body.enabled
    source.encrypted_secrets = encoded
    source.generation += 1
    source.status, source.last_error, source.last_success_at = "untested", None, None
    source.last_checked_at = None
    previous_url = client.__dict__.get("base_url")
    client.name = "Soulseek"
    client.base_url = body.base_url
    client.enabled = body.enabled
    client.encrypted_secrets = encoded
    previous_mappings = (client.config or {}).get("mappings", [])
    client.config = (
        {**blank_config(), **(client.config or {})}
        if previous_url == body.base_url
        else blank_config()
    )
    client.credential_generation += 1
    client.capabilities = {}
    client.status, client.last_error, client.last_success_at = "untested", None, None
    client.last_checked_at = None
    await db.flush()
    await prune_unused_sources(
        db, admin.id, candidates={item["source_key"] for item in previous_mappings}
    )
    db.add(AuditEvent(actor_id=admin.id, action="source.slskd.updated", entity_id=client.id))
    return source, client


async def test_connection(user_id):
    token = uuid4()
    async with session_factory()() as db, db.begin():
        await transaction_lock(db, SETTINGS_LOCK)
        await transaction_lock(db, "source:slskd")
        await check_actor(db, user_id, admin=True)
        source = await db.get(SourceConnection, "slskd")
        client_row = await integration(db)
        if not source or not client_row or not source.enabled:
            raise HTTPException(409, "Save and enable Soulseek before testing it")
        now = datetime.now(UTC)
        if source.lease_until and source.lease_until > now:
            raise AdapterError(FailureKind.RATE_LIMIT, "A Soulseek test is running.", retry_after=2)
        if source.next_request_at and source.next_request_at > now:
            raise AdapterError(
                FailureKind.RATE_LIMIT,
                "Wait before testing Soulseek again.",
                retry_after=math.ceil((source.next_request_at - now).total_seconds()),
            )
        generation, endpoint = source.generation, source.base_url
        api_key = decrypt_secrets(source.encrypted_secrets).get("api_key")
        if not api_key:
            raise HTTPException(422, "Enter an API key when connecting slskd")
        source.lease_token = token
        source.lease_until = now + timedelta(seconds=LEASE_SECONDS)
        source.next_request_at = now + timedelta(seconds=TEST_INTERVAL)
    failure = None
    observed = None
    try:
        async with SlskdClient(endpoint, api_key) as client:
            observed = await client.test()
    except AdapterError as error:
        failure = error
    except TimeoutError:
        failure = AdapterError(FailureKind.TIMEOUT, "slskd timed out")
    async with session_factory()() as db, db.begin():
        await transaction_lock(db, SETTINGS_LOCK)
        await transaction_lock(db, "source:slskd")
        source = await db.get(SourceConnection, "slskd")
        client_row = await integration(db)
        if not source or not client_row or source.lease_token != token:
            raise HTTPException(409, "A newer Soulseek test superseded this result")
        source.lease_token, source.lease_until = None, None
        changed = source.generation != generation or not source.enabled
        status = failure.kind.value if failure else "connected"
        if not changed:
            source.last_checked_at = client_row.last_checked_at = datetime.now(UTC)
            source.status = client_row.status = status
            source.last_error = client_row.last_error = str(failure) if failure else None
            if not failure and observed:
                source.last_success_at = client_row.last_success_at = datetime.now(UTC)
                client_row.capabilities = {
                    "protocols": ["soulseek"],
                    "version": observed["version"],
                }
                await remember_download_root(db, client_row, observed["download_root"])
        if failure:
            source.next_request_at = datetime.now(UTC) + timedelta(
                seconds=max(60, failure.retry_after or 0)
            )
    async with session_factory()() as db:
        await check_actor(db, user_id, admin=True)
    if changed:
        raise HTTPException(
            409, "Soulseek settings changed during the test; test the saved settings"
        )
    if failure:
        raise failure


def merge_extra_search(releases, found, *, key):
    """Merge hits from an extra query, keeping per-result provenance.

    The catalog query is the worker's base result set. A translated-title hit
    found only by an extra query is new; a folder found by both keeps the base
    release (with all its evidence) and records every query that found it.
    """

    by_id = {item.source_id: item for item in releases}
    for item in found:
        existing = by_id.get(item.source_id)
        if existing is None:
            by_id[item.source_id] = item.model_copy(
                update={
                    "details": {
                        **item.details,
                        "query_keys": [key],
                    }
                }
            )
        else:
            recorded = existing.details.get("query_keys")
            # Only the base result set has no provenance yet; it came from the
            # catalog query. A hit found by a previous extra query keeps only
            # the terms that actually found it.
            base = (
                [str(value) for value in recorded]
                if isinstance(recorded, list) and recorded
                else ["book"]
            )
            keys = sorted({*base, key})
            by_id[item.source_id] = existing.model_copy(
                update={"details": {**existing.details, "query_keys": keys}}
            )
    return list(by_id.values())


async def search_extra_queries(client, argument, terms, releases):
    """Run bounded alternate-language queries; one failure stays isolated."""

    for term in (terms or [])[:2]:
        try:
            found = await client.search(
                str(term.get("query") or ""),
                title=argument["title"],
                authors=argument["authors"],
                observed_at=argument["observed_at"],
            )
        except AdapterError:
            # The catalog-title search already succeeded; a translated term
            # failing must not hide its results.
            continue
        releases = merge_extra_search(releases, found, key=str(term.get("key") or "edition"))
    return releases


async def search(user_id, argument, *, expected_generation, extra_queries=None):
    token = uuid4()
    async with session_factory()() as db, db.begin():
        await transaction_lock(db, "source:slskd")
        await check_actor(db, user_id)
        source = await db.get(SourceConnection, "slskd")
        if not source or not source.enabled or source.generation != expected_generation:
            raise HTTPException(409, "Soulseek settings changed. Start a new search.")
        now = datetime.now(UTC)
        if source.lease_until and source.lease_until > now:
            raise AdapterError(
                FailureKind.RATE_LIMIT,
                "Soulseek is busy with another search.",
                retry_after=2,
            )
        endpoint = source.base_url
        generation = source.generation
        api_key = decrypt_secrets(source.encrypted_secrets).get("api_key")
        if not api_key:
            raise HTTPException(422, "Enter an API key when connecting slskd")
        source.lease_token = token
        source.lease_until = now + timedelta(seconds=LEASE_SECONDS)
    failure = None
    releases = None
    try:
        async with SlskdClient(endpoint, api_key, timeout=SEARCH_CALL_TIMEOUT) as client:
            releases = await client.search(
                argument["q"],
                title=argument["title"],
                authors=argument["authors"],
                observed_at=argument["observed_at"],
            )
            # Soulseek has no declared index language. Alternate-language
            # edition terms are additional queries, bounded so one search
            # cannot exhaust the source lease. Results keep per-term
            # provenance instead of pretending the catalog query found them.
            releases = await search_extra_queries(client, argument, extra_queries, releases)
    except AdapterError as error:
        failure = error
    async with session_factory()() as db, db.begin():
        await transaction_lock(db, "source:slskd")
        source = await db.get(SourceConnection, "slskd")
        if not source or source.lease_token != token:
            raise HTTPException(409, "Soulseek settings changed during this search")
        source.lease_token, source.lease_until = None, None
        changed = source.generation != generation or not source.enabled
        if not changed:
            source.last_checked_at = datetime.now(UTC)
            source.status = failure.kind.value if failure else "connected"
            source.last_error = str(failure) if failure else None
            if not failure:
                source.last_success_at = datetime.now(UTC)
    if changed:
        raise HTTPException(409, "Soulseek settings changed during this search")
    if failure:
        raise failure
    return releases, generation
