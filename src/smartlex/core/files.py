"""Small file helpers that hold up when things go wrong."""

import os
from pathlib import Path
from typing import Iterable, List

# Windows and macOS flags for files that OneDrive, iCloud and similar keep online only
_WINDOWS_ONLINE_ONLY = 0x1000 | 0x40000 | 0x400000
_MACOS_ONLINE_ONLY = 0x40000000


def write_text_atomically(path: Path, text: str) -> None:
    """Replaces a file in one step, so a crash or a full disk never leaves half of it."""
    temp_path = path.with_name(path.name + ".tmp")
    try:
        temp_path.write_text(text, encoding="utf-8")
        os.replace(temp_path, path)
    except OSError:
        temp_path.unlink(missing_ok=True)
        raise


# Paths in a path list end with a NUL, the one character no file name can contain.
_PATH_END = "\0"


def write_path_list(list_file, paths: Iterable[str]) -> None:
    """Writes paths to a file for process_all_batches(). Names with line breaks or edge spaces survive."""
    with open(list_file, "w", encoding="utf-8", newline="") as f:
        for path in paths:
            f.write(path + _PATH_END)


def read_path_lists(list_files: Iterable[str]) -> List[str]:
    """Reads the paths that write_path_list() wrote, skipping lists that are gone."""
    paths: List[str] = []
    for list_file in list_files:
        try:
            with open(list_file, "r", encoding="utf-8", newline="") as f:
                paths.extend(path for path in f.read().split(_PATH_END) if path)
        except FileNotFoundError:
            continue
    return paths


def is_missing(path: str) -> bool:
    """True only if the file is surely gone, and not just unreadable or slow to answer."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False
    return False


def is_online_only(path: str) -> bool:
    """True if opening the file would first download it from the cloud."""
    try:
        info = os.stat(path)
    except OSError:
        return False
    windows_flags = getattr(info, "st_file_attributes", 0)
    macos_flags = getattr(info, "st_flags", 0)
    return bool(windows_flags & _WINDOWS_ONLINE_ONLY or macos_flags & _MACOS_ONLINE_ONLY)


def decode_text(raw: bytes) -> str:
    """Decodes UTF-8, UTF-16 with a byte order mark, and older Windows text files."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    text = raw.decode("utf-8", errors="ignore")
    if text.isascii() and not raw.isascii() and b"\x00" not in raw:
        # Every accented letter was invalid UTF-8, so the file uses the Windows code page.
        return raw.decode("cp1252", errors="ignore")
    return text
