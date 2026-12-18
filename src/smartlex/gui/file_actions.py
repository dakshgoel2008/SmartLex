"""Cross-platform "open file" and "show in folder" commands, kept Qt-free for testing."""

import ntpath
import os
import posixpath
import shutil
import subprocess
import sys
from typing import List, Optional


def build_open_command(file_path: str, platform: str = sys.platform) -> List[str]:
    """Returns the command that opens `file_path` in its default app on macOS and Linux."""
    if platform == "darwin":
        return ["open", file_path]
    return ["xdg-open", file_path]


def build_reveal_command(file_path: str, platform: str = sys.platform) -> List[str]:
    """Returns the command that shows `file_path` in the system file manager."""
    if platform == "win32":
        # "/select," and the path are passed as separate arguments so paths
        # containing spaces are quoted correctly by subprocess.
        return ["explorer", "/select,", ntpath.normpath(file_path)]
    if platform == "darwin":
        return ["open", "-R", file_path]
    return ["xdg-open", posixpath.dirname(file_path)]


def find_media_player() -> Optional[str]:
    """Returns a player that can start at a given time, or None. Default apps cannot."""
    return shutil.which("mpv") or shutil.which("vlc")


def build_play_command(player: str, file_path: str, start_seconds: int) -> List[str]:
    if "mpv" in os.path.basename(player).lower():
        return [player, f"--start={start_seconds}", file_path]
    return [player, f"--start-time={start_seconds}", file_path]


def open_file_with_default_app(file_path: str) -> None:
    """Opens a file with the operating system's default application."""
    if sys.platform == "win32":
        os.startfile(file_path)  # type: ignore[attr-defined]  (Windows-only API)
    else:
        subprocess.Popen(build_open_command(file_path))


def play_from_time(player: str, file_path: str, start_seconds: int) -> None:
    subprocess.Popen(build_play_command(player, file_path, start_seconds))


def reveal_in_file_manager(file_path: str) -> None:
    """Shows a file in the operating system's file manager."""
    subprocess.Popen(build_reveal_command(file_path))

