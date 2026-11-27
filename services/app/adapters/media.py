"""Release-title hints shared by sources that do not expose a medium category."""

import re
from typing import Any, Literal

# A folder or release title is user-written, but Polish uploads usually say what
# they are ("audiobook", "czyta Albert Osik", "67 kbps"), which is the only
# medium hint when every file name is extensionless or the folder is one big
# archive.
_AUDIO_TITLE = re.compile(
    r"\b(audiobook|audiobooki|słuchowisko|sluchowisko|czyta|lektor|kbps|mp3|m4a|m4b)\b",
    re.IGNORECASE,
)
_EBOOK_TITLE = re.compile(r"\b(epub|pdf|mobi|azw3|ebook|e-book)\b", re.IGNORECASE)


def medium_from_names(*values: Any) -> Literal["audio", "ebook"] | None:
    text = " ".join(str(value or "") for value in values)
    if _AUDIO_TITLE.search(text):
        return "audio"
    if _EBOOK_TITLE.search(text):
        return "ebook"
    return None
