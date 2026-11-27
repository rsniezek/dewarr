"""Whether an edition can fulfil a member's frozen acquisition request.

The download review offers catalog editions and, when the catalog has no
edition of the requested format, an edition derived from the inspected files.
Both paths use this one rule so the button state and the import validation
cannot disagree.
"""

from app.domain import narrators
from app.domain.acquisition import language_accepts


def satisfies(rule, *, medium, language, narrator_names=(), abridged=None, version_id=None):
    """Return whether an edition satisfies medium, language, narration and edition."""

    return (
        medium == rule.get("medium")
        and language_accepts(rule.get("language"), language)
        and (rule.get("abridged") is None or abridged == rule.get("abridged"))
        and narrators.accepts(rule.get("required_narrators") or [], narrator_names or [])
        and (
            not rule.get("version_id")
            or (version_id is not None and str(version_id) == str(rule["version_id"]))
        )
    )
