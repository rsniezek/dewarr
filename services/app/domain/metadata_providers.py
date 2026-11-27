"""Named Audiobookshelf-compatible metadata providers, configured by name.

A provider is a URL, an optional bearer token, a role and the languages it can
answer for. Dewarr does not know which product sits behind the URL. The
existing single ``custom`` provider remains valid; additional providers use
``custom:<slug>`` so their cached books, work links and diagnostic labels stay
distinct.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

from app.config import get_settings

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")


class CustomMetadataProvider(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=2000)
    token: SecretStr = SecretStr("")
    role: Literal["primary", "supplemental"] = "supplemental"
    languages: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("id")
    @classmethod
    def slug(cls, value):
        value = value.strip().lower()
        if not SLUG.fullmatch(value):
            raise ValueError("Custom metadata provider ids use lowercase letters, numbers, - and _")
        return value

    @field_validator("name", "url")
    @classmethod
    def text(cls, value):
        return value.strip()

    @field_validator("url")
    @classmethod
    def endpoint(cls, value):
        from app.adapters.http import configured_url

        return configured_url(value)

    @field_validator("languages")
    @classmethod
    def language_codes(cls, values):
        from app.domain.catalog_language import catalog_language

        codes = {
            catalog_language(str(value)).split("-", 1)[0] for value in values if str(value).strip()
        }
        return sorted(code for code in codes if code)

    @property
    def provider(self) -> str:
        return provider_id(self.id)


def provider_id(slug: str) -> str:
    return "custom" if slug == "custom" else f"custom:{slug}"


def _legacy() -> CustomMetadataProvider | None:
    settings = get_settings()
    if not settings.custom_metadata_url:
        return None
    return CustomMetadataProvider(
        id="custom",
        name="Custom metadata",
        url=settings.custom_metadata_url,
        token=settings.custom_metadata_token or SecretStr(""),
    )


def _legacy_language_provider() -> CustomMetadataProvider | None:
    """Deprecated single-provider settings, kept working during migration."""

    settings = get_settings()
    if not settings.lubimyczytac_url:
        return None
    return CustomMetadataProvider(
        id="lc",
        name="Regional metadata",
        url=settings.lubimyczytac_url,
        token=settings.lubimyczytac_token or SecretStr(""),
        role="supplemental",
        languages=["pl"],
    )


def configured() -> list[CustomMetadataProvider]:
    settings = get_settings()
    values = [
        CustomMetadataProvider.model_validate(value)
        for value in settings.custom_metadata_providers or []
    ]
    legacy = _legacy()
    if legacy and all(value.id != "custom" for value in values):
        values.insert(0, legacy)
    language_legacy = _legacy_language_provider()
    if language_legacy and all(value.id != "lc" for value in values):
        values.append(language_legacy)
    return values


def by_id(provider: str) -> CustomMetadataProvider | None:
    value = str(provider or "").strip().lower()
    if value == "custom":
        return next((item for item in configured() if item.id == "custom"), _legacy())
    if value.startswith("custom:"):
        slug = value.split(":", 1)[1]
        return next((item for item in configured() if item.id == slug), None)
    return None


def endpoint(provider: str) -> str | None:
    row = by_id(provider)
    return row.url if row else None


def token(provider: str) -> str:
    row = by_id(provider)
    return row.token.get_secret_value() if row and row.token else ""


def provider_ids() -> list[str]:
    return [item.provider for item in configured()]


def is_custom(provider: str) -> bool:
    return str(provider or "").split(":", 1)[0] == "custom"


def edition_providers() -> list[CustomMetadataProvider]:
    """Providers that can resolve an edition in a declared language."""

    return [item for item in configured() if item.languages]
