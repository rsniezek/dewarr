"""Conservative track-name evidence before downloaded metadata is available."""

import os
import re

from app.domain.catalog_titles import parse_title_labels
from app.domain.title_matching import compatible_title, exact_title_key

TRACK = re.compile(
    r"(?:(?:disc|cd|part)\s*(\d{1,4})(?:\s+|(?=track|chapter)))?"
    r"(?:(?:track|chapter)\s*)?(\d{1,4})"
)

# With a title supplied, any text remaining before the trailing number must be
# one of these markers; otherwise it is a subtitle for a different publication.
CHAPTER_MARKERS = frozenset(
    {
        "chapter",
        "chapters",
        "track",
        "tracks",
        "part",
        "disc",
        "disk",
        "cd",
        "odcinek",
        "odcinki",
        "odc",
        "rozdzial",
        "rozdzialy",
        "czesc",
        "czesci",
        "episode",
        "episodes",
        "epizod",
        "epizody",
    }
)


def numbered_positions(stems, title=""):
    """Return unique disc/track positions established by numbered names.

    Accept equivalent title spellings, not other book titles or arbitrary suffixes.
    Completeness still requires inspection of the downloaded recording.
    """
    exact = exact_title_key(title)
    prefix = exact + " " if exact else ""
    names, titled = [], []
    for stem in stems:
        name = exact_title_key(stem)
        removed = bool(prefix and name.startswith(prefix))
        if removed:
            name = name[len(prefix) :]
        names.append(name)
        titled.append(removed)

    positions, seen, unmatched = [], set(), []
    for name in names:
        match = TRACK.fullmatch(name)
        if not match:
            unmatched.append(name)
            continue
        position = (int(match[1] or 1), int(match[2]))
        if min(position) < 1 or position in seen:
            return []
        seen.add(position)
        positions.append(position)
    if not unmatched:
        return positions
    if positions:
        # Mixed exact and trailing forms do not establish one sequence.
        return []

    # Uploaders often put a descriptive prefix before the chapter number
    # ("... Sądny Dzień Carla Odcinek 001") or omit the chapter marker. One
    # shared prefix plus a gapless 1..N suffix still establishes order, but a
    # title-qualified file may only add a chapter marker, not a subtitle.
    common = os.path.commonprefix(names).rstrip(" -_.:0123456789")
    if not common:
        return []
    if prefix:
        if not all(titled):
            # The text before the number is neither the title nor a bare
            # marker, so it may name a different book.
            return []
        if common.casefold() not in CHAPTER_MARKERS:
            return []
    numbers = []
    for name in names:
        if not name.startswith(common):
            return []
        suffix = name[len(common) :].strip(" -_.:")
        if not suffix.isdigit():
            return []
        numbers.append(int(suffix))
    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        return []
    return [(1, number) for number in numbers]


def distinct_numbered_tracks(stems, title):
    return bool(numbered_positions(stems, title))


def single_part_name(stem, title):
    """Explicit chapter/part evidence, excluding a book whose actual title matches."""
    prefix = exact_title_key(title) + " "
    return not compatible_title(stem, title) and bool(
        parse_title_labels(stem).part
        or re.fullmatch(
            r"(?:chapter|track|part|disc|cd)\s*\d{1,4}",
            exact_title_key(stem).removeprefix(prefix),
        )
    )
