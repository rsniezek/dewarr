"""Compatibility shim for the former provider-specific edition client.

New code uses ``app.adapters.abs_editions`` and a configured
``custom:<slug>`` metadata provider. The old names remain importable while
stored evidence and integrations are migrated.
"""

from app.adapters.abs_editions import (
    MAX_EDITIONS,
    SEARCH_TIMEOUT,
    AbsEdition,
    AbsEditionClient,
    LubimyCzytacClient,
    LubimyCzytacEdition,
    editions_from_payload,
    language_code,
)

__all__ = [
    "MAX_EDITIONS",
    "SEARCH_TIMEOUT",
    "AbsEdition",
    "AbsEditionClient",
    "LubimyCzytacClient",
    "LubimyCzytacEdition",
    "editions_from_payload",
    "language_code",
]
