"""Lossless source observations with one explicit discriminator registry."""

from typing import Annotated

from pydantic import Field

from app.adapters.audiobookbay import ABBRelease
from app.adapters.direct import DirectRelease
from app.adapters.mam import MAMRelease
from app.adapters.prowlarr import ProwlarrRelease
from app.adapters.slskd import SlskdRelease

SourceRelease = Annotated[
    MAMRelease | ProwlarrRelease | ABBRelease | SlskdRelease | DirectRelease,
    Field(discriminator="source"),
]
RELEASE_TYPES = {
    "mam": MAMRelease,
    "prowlarr": ProwlarrRelease,
    "audiobookbay": ABBRelease,
    "slskd": SlskdRelease,
    "direct": DirectRelease,
}
SOURCE_NAMES = {
    "mam": "MAM",
    "prowlarr": "Prowlarr indexers",
    "audiobookbay": "AudiobookBay",
    "slskd": "Soulseek",
    "direct": "Direct sidecar",
}


def source_display_name(key, row=None) -> str:
    name = str(getattr(row, "name", "") or "").strip() if row is not None else ""
    return name or SOURCE_NAMES.get(key, str(key))


def release_value(source_key, snapshot):
    if source_key in RELEASE_TYPES and snapshot.get("source") == source_key:
        return RELEASE_TYPES[source_key].model_validate(snapshot)
    # A direct sidecar's source key is a configuration name, not a protocol.
    # Old snapshots say ``source: "chomikuj"``; new ones say ``source: "direct"``
    # with a provider label. Both normalize to one generic model.
    if snapshot.get("protocol") == "direct" and snapshot.get("source"):
        return DirectRelease.model_validate(
            {
                **snapshot,
                "source": "direct",
                "provider": str(snapshot.get("provider") or source_key),
            }
        )
    raise ValueError("Stored release does not match its source")
