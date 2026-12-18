"""Remembers the last few searches in a small local file."""

import json
from typing import List

from smartlex.core.config import get_app_data_dir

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
        _recent_file().write_text(json.dumps(searches, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # Losing this list is harmless
