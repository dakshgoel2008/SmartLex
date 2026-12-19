"""Remembers the last few searches in a small local file."""

import json
from typing import List

from smartlex.core.config import get_app_data_dir
from smartlex.core.files import write_text_atomically

MAX_RECENT = 5


def _recent_file():
    return get_app_data_dir() / "recent_searches.json"


def load_recent_searches() -> List[str]:
    try:
        searches = json.loads(_recent_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(searches, list):
        return []
    return [search for search in searches if isinstance(search, str)][:MAX_RECENT]


def remember_search(text: str) -> None:
    """Puts a search first in the list, dropping the oldest one when the list is full."""
    text = text.strip()
    if text:
        others = [search for search in load_recent_searches() if search != text]
        _save([text] + others[: MAX_RECENT - 1])


def clear_recent_searches() -> None:
    _save([])


def _save(searches: List[str]) -> None:
    try:
        write_text_atomically(_recent_file(), json.dumps(searches, ensure_ascii=False))
    except OSError:
        pass  # Losing this list is harmless
