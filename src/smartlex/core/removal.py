"""Deletes everything SmartLex stored on this computer. The user's own files are never touched."""

import os
import shutil
import time
from pathlib import Path
from typing import List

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


def find_app_data() -> List[Path]:
    """Returns the data folder, plus index files kept elsewhere by a config.json."""
    cfg = config.load_config()
    catalog = cfg["CATALOG_FILE"]
    files = [cfg["INDEX_FILE"], cfg["AUTOCOMPLETE_FILE"], catalog, f"{catalog}-wal", f"{catalog}-shm"]
    elsewhere = [path for path in map(Path, files) if config.USER_DATA_DIR not in path.parents]
    return [path for path in (config.USER_DATA_DIR, *elsewhere) if path.exists()]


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
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        paths = [path for path in paths if path.exists()]
        if not paths:
            break
    return paths
