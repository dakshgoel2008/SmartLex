"""Cross-platform "open file" and "show in folder" commands, kept Qt-free for testing."""

import ntpath
import os
import posixpath
import shutil
import subprocess
import sys
from typing import BinaryIO, List, Optional

from smartlex.core.logger import get_log_dir

# What started programs print, for when one does not open. Started again once it grows past the limit.
PROGRAMS_LOG = "opened_programs.log"
MAX_PROGRAMS_LOG_BYTES = 1_000_000

# Times of lines are rounded to the second, so playing starts a moment early to keep the first word.
PLAY_LEAD_IN_SECONDS = 1

# The player started last. A new recording replaces it, so two never play at once.
_player: Optional[subprocess.Popen] = None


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


def _installed_players(platform: str = sys.platform) -> List[str]:
    """Where VLC and mpv are installed when they are not on the PATH, as when started from a menu."""
    if platform == "win32":
        folders = {os.environ.get(name) for name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")}
        return [ntpath.join(folder, "VideoLAN", "VLC", "vlc.exe") for folder in sorted(filter(None, folders))]
    if platform == "darwin":
        apps = [posixpath.join(folder, "Applications") for folder in ("/", os.path.expanduser("~"))]
        return [posixpath.join(apps_folder, *app) for apps_folder in apps for app in (
            ("VLC.app", "Contents", "MacOS", "VLC"), ("mpv.app", "Contents", "MacOS", "mpv"),
        )] + ["/opt/homebrew/bin/mpv", "/usr/local/bin/mpv"]
    flatpak_bins = ["/var/lib/flatpak/exports/bin", os.path.expanduser("~/.local/share/flatpak/exports/bin")]
    return [posixpath.join(folder, app) for folder in flatpak_bins for app in ("io.mpv.Mpv", "org.videolan.VLC")]


def find_media_player() -> Optional[str]:
    """Returns a player that can start at a given time, or None. Default apps cannot."""
    found = shutil.which("mpv") or shutil.which("vlc")
    return found or next((path for path in _installed_players() if os.path.isfile(path)), None)


def build_play_command(player: str, file_path: str, start_seconds: int) -> List[str]:
    start = max(0, start_seconds - PLAY_LEAD_IN_SECONDS)
    if "mpv" in os.path.basename(player).lower():
        # Without a window, mpv would play a song unseen, with no way to stop it.
        return [player, "--player-operation-mode=pseudo-gui", f"--start={start}", file_path]
    return [player, f"--start-time={start}", file_path]


def open_file_with_default_app(file_path: str) -> None:
    """Opens a file with the operating system's default application."""
    if sys.platform == "win32":
        os.startfile(file_path)  # type: ignore[attr-defined]  (Windows-only API)
    else:
        _start(build_open_command(file_path))


def play_from_time(player: str, file_path: str, start_seconds: int) -> None:
    """Plays a recording from a second, in place of the one SmartLex played before."""
    global _player
    if _player is not None and _player.poll() is None:
        _player.terminate()
    _player = _start(build_play_command(player, file_path, start_seconds))


def reveal_in_file_manager(file_path: str) -> None:
    """Shows a file in the operating system's file manager."""
    _start(build_reveal_command(file_path))


def _start(command: List[str]) -> subprocess.Popen:
    """Starts a program as a normal child. Its output goes to a log file and it never reads from
    SmartLex's terminal, so that terminal is free as soon as SmartLex closes."""
    log = _open_programs_log()
    try:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    finally:
        if log is not None:
            log.close()


def _open_programs_log() -> Optional[BinaryIO]:
    """The log for started programs, or None if it cannot be written; they then print where SmartLex does."""
    try:
        path = get_log_dir() / PROGRAMS_LOG
        too_big = path.exists() and path.stat().st_size > MAX_PROGRAMS_LOG_BYTES
        return open(path, "wb" if too_big else "ab")
    except OSError:
        return None

