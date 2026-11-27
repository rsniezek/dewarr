"""Legacy compatibility names for the direct-sidecar contract.

Provider-specific code is no longer part of Dewarr core. This module keeps old
imports and old stored snapshots readable; new code must use
``app.adapters.direct`` and the generic ``DirectRelease`` model.

The only chomikuj-specific behavior left here is the uploader page fallback:
old sidecars returned ``account_name`` instead of a ready ``web_url``. New
sidecars should return ``web_url`` themselves.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import quote

from app.adapters.direct import (
    DirectClient,
    DirectExtractedFile,
    DirectExtraction,
    DirectFile,
    DirectRelease,
    DirectState,
)
from app.adapters.direct import manifest_descriptor as _manifest_descriptor
from app.adapters.direct import release_from_result as _release_from_result
from app.adapters.direct import releases_from_results as _releases_from_results

ChomikujExtractedFile = DirectExtractedFile
ChomikujExtraction = DirectExtraction
ChomikujState = DirectState
ChomikujFile = DirectFile
ChomikujRelease = DirectRelease
manifest_descriptor = _manifest_descriptor


class ChomikujClient(DirectClient):
    """Deprecated alias for a sidecar that reports itself as chomikuj."""

    def __init__(self, endpoint: str, token: str = ""):
        super().__init__(endpoint, token, provider="chomikuj")


def _legacy_result(result: dict[str, Any]) -> dict[str, Any]:
    value = dict(result)
    account_name = str(value.get("account_name") or "").strip()
    if account_name and not value.get("web_url"):
        value["web_url"] = f"https://chomikuj.pl/{quote(account_name, safe='')}"
    return value


def release_from_result(
    result: dict[str, Any],
    *,
    resolutions: list[dict[str, Any]] | None = None,
    observed_at: datetime,
) -> DirectRelease:
    return _release_from_result(
        _legacy_result(result),
        provider="chomikuj",
        resolutions=resolutions,
        observed_at=observed_at,
    )


def releases_from_results(
    results: list[dict[str, Any]],
    *,
    resolutions: list[dict[str, Any]] | None = None,
    observed_at: datetime,
) -> list[DirectRelease]:
    return _releases_from_results(
        [_legacy_result(result) for result in results],
        provider="chomikuj",
        resolutions=resolutions,
        observed_at=observed_at,
    )
