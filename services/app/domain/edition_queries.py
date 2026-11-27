"""Shared alternate-language queries resolved from configured metadata providers.

The source query plan is built once per search. Every source that can answer
for an edition language consumes the same terms, so a translated title is
searched on a language-specific tracker or a language-capable sidecar without
teaching the core which language a product resolves.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

from app.adapters.abs_editions import AbsEditionClient
from app.adapters.contracts import AdapterError
from app.domain import edition_resolution
from app.domain.edition_resolution import EditionSource
from app.domain.metadata_providers import CustomMetadataProvider, edition_providers

# A provider may scrape an external catalog; a slow lookup must never block a
# source search. A timeout degrades to the catalog title only.
PLAN_TIMEOUT_SECONDS = 45


def language_allowed(language: str | None, declared: list[str] | set[str]) -> bool:
    """Unknown declarations mean "do not filter", never "English"."""

    if not declared or not language:
        return True
    wanted = str(language).lower()[:2]
    return wanted in {str(value).lower()[:2] for value in declared}


def sources(providers: list[CustomMetadataProvider] | None = None) -> list[EditionSource]:
    return [
        EditionSource(
            provider=provider.provider,
            client=AbsEditionClient(provider.url, provider.token.get_secret_value()),
            languages=frozenset(provider.languages),
        )
        for provider in (providers if providers is not None else edition_providers())
    ]


def providers_key(providers: list[CustomMetadataProvider] | None = None) -> str:
    values = providers if providers is not None else edition_providers()
    return "|".join(f"{item.provider}:{','.join(item.languages)}" for item in values)


async def plan(work: dict, medium: str | None = None) -> dict:
    """Resolve edition terms, cached per work and fail-open."""

    providers = edition_providers()
    if not providers:
        return {
            "failed": False,
            "matches": [],
            "queries": [],
            "providers": [],
            "languages": [],
            "warnings": [
                "No alternate-language metadata provider is configured; "
                "searching the catalog title only."
            ],
        }

    async def load():
        async with AsyncExitStack() as stack:
            resolved = sources(providers)
            for source in resolved:
                await stack.enter_async_context(source.client)
            try:
                async with asyncio.timeout(PLAN_TIMEOUT_SECONDS):
                    return await edition_resolution.plan_sources(resolved, work, medium=medium)
            except (TimeoutError, AdapterError) as error:
                return {
                    "failed": True,
                    "matches": [],
                    "queries": [],
                    "providers": [source.provider for source in resolved],
                    "languages": sorted(
                        {language for source in resolved for language in source.languages}
                    ),
                    "warnings": [f"Alternate-language edition lookup skipped: {error}"],
                }

    return await edition_resolution.cached_plan(
        work,
        medium,
        load,
        cacheable=lambda result: not result.get("failed"),
        providers_key=providers_key(providers),
    )
