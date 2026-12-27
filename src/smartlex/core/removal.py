"""Deletes everything SmartLex stored on this computer. The user's own files are never touched."""

import json
import os
import shutil
import time
from pathlib import Path
from typing import List, Set

from smartlex.core import config
from smartlex.core.fast_speech import EUROPEAN_MODEL, HINDI_MODEL

SPEECH_MODEL_REPOS = (
    EUROPEAN_MODEL.repo,
    HINDI_MODEL.repo,
    "Systran/faster-whisper-tiny",
    "Systran/faster-whisper-base",
    "Systran/faster-whisper-small",
    "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
)

# A closing window or a virus scanner can hold a file for a moment.
DELETE_ATTEMPTS = 10
RETRY_SECONDS = 0.5

# What SmartLex makes in its data folder. Its files may also end in one of the suffixes.
OWN_NAMES = {
    "index.slex", "smartlex_catalog.db", "autocomplete_words.json", "output.json", "config.json",
    "recent_searches.json", "smartlex.lock", "all", "logs", "folders",
}
OWN_SUFFIXES = ("", ".tmp", "-wal", "-shm", "-journal")
PATH_SETTINGS = ("INDEX_FILE", "CATALOG_FILE", "AUTOCOMPLETE_FILE", "OUTPUT_FILE", "INDEX_FOLDER")
MAX_WORD_LIST_BYTES = 20_000_000


def find_app_data() -> List[Path]:
    """Returns what SmartLex stored and nothing else: its data folder, or only the entries SmartLex
    made in it when other files are there too, and its files that a config.json keeps elsewhere."""
    cfg = config.load_config()
    data_dir = config.USER_DATA_DIR
    found: List[Path] = []
    try:
        entries = list(data_dir.iterdir()) if data_dir.is_dir() else None
    except OSError:
        entries = None  # a folder that cannot be listed may hold anything, so it stays
    if entries is not None:
        names = _own_names(cfg, data_dir)
        own = [entry for entry in entries if any(entry.name == name + suffix for name in names for suffix in OWN_SUFFIXES)]
        found.extend([data_dir] if len(own) == len(entries) and not data_dir.is_symlink() else own)

    catalog = Path(cfg["CATALOG_FILE"])
    elsewhere: List[tuple] = [(Path(cfg["INDEX_FILE"]), _is_index), (Path(cfg["AUTOCOMPLETE_FILE"]), _is_word_list)]
    for path, written_by_smartlex in elsewhere + [(catalog, _is_catalog)]:
        if path.parent == data_dir or not path.is_file() or not written_by_smartlex(path):
            continue
        found.append(path)
        if path == catalog:
            found.extend(side for side in (Path(f"{catalog}-wal"), Path(f"{catalog}-shm")) if side.is_file())
    return found


def _own_names(cfg: dict, data_dir: Path) -> Set[str]:
    """OWN_NAMES, plus the names a config.json gives SmartLex's files in the data folder."""
    renamed = {Path(cfg[key]).name for key in PATH_SETTINGS if Path(cfg[key]).parent == data_dir}
    return OWN_NAMES | renamed


def _starts_with(path: Path, header: bytes) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(len(header)) == header
    except OSError:
        return False


def _is_index(path: Path) -> bool:
    return _starts_with(path, b"SLEX")


def _is_catalog(path: Path) -> bool:
    """True for an SQLite file whose tables have SmartLex's own column names."""
    if not _starts_with(path, b"SQLite format 3\0"):
        return False
    try:
        with open(path, "rb") as f:
            start = f.read(1_000_000)
    except OSError:
        return False
    return b"content_hash" in start and b"compressed_text" in start


def _is_word_list(path: Path) -> bool:
    """True for a JSON list of words, as SmartLex saves its search suggestions."""
    try:
        if path.stat().st_size > MAX_WORD_LIST_BYTES:
            return False
        words = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(words, list) and all(isinstance(word, str) for word in words)


def find_speech_models() -> List[Path]:
    """Returns the downloaded models SmartLex uses; models of other programs are left out."""
    try:
        from huggingface_hub.constants import HF_HUB_CACHE  # type: ignore
    except ImportError:
        HF_HUB_CACHE = Path.home() / ".cache" / "huggingface" / "hub"
    names = ["models--" + repo.replace("/", "--") for repo in SPEECH_MODEL_REPOS]
    folders = [Path(HF_HUB_CACHE) / parent / name for name in names for parent in ("", ".locks")]
    return [folder for folder in folders if folder.exists()]


def total_size(paths: List[Path]) -> int:
    """Returns the bytes used by files and folders."""
    files = set()
    for path in paths:
        if path.is_dir():
            files.update(Path(folder, name) for folder, _folders, names in os.walk(path) for name in names)
        else:
            files.add(path)
    return sum(file.lstat().st_size for file in files)


def delete_all(paths: List[Path]) -> List[Path]:
    """Deletes files and folders and returns those that could not be deleted."""
    for attempt in range(DELETE_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_SECONDS)
        for path in paths:
            # A link is removed itself; what it points to is never touched.
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        paths = [path for path in paths if path.exists() or path.is_symlink()]
        if not paths:
            break
    return paths
