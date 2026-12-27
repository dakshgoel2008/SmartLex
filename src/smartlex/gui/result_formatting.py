"""Qt-free helpers for the search window: filter pills, result details, snippets and progress."""

import html
import os
import re
import time
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple

from smartlex.core.snippets import FILE_NOTE_PATTERN, best_matches, find_matches


CATEGORY_EXTENSIONS = {
    "doc": {".pdf", ".docx", ".doc", ".odt", ".rtf", ".txt", ".md", ".epub", ".rst"},
    "sheet": {".xlsx", ".xls", ".csv", ".tsv", ".ods"},
    "slide": {".pptx", ".ppt", ".odp"},
    "image": {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif", ".gif", ".svg"},
    "audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".wma", ".opus"},
    "video": {".mp4", ".mkv", ".mov", ".webm", ".avi", ".flv", ".wmv", ".m4v"},
    "code": {
        ".py", ".cpp", ".c", ".h", ".hpp", ".js", ".ts", ".html", ".htm", ".css",
        ".json", ".xml", ".yaml", ".yml", ".sh", ".rs", ".go", ".java",
    },
}

# Singular, human-friendly names shown on result cards (e.g. "PDF Document")
CATEGORY_DISPLAY_NAMES = {
    "doc": "Document",
    "sheet": "Spreadsheet",
    "slide": "Presentation",
    "image": "Image",
    "audio": "Audio",
    "video": "Video",
    "code": "Code",
    "": "File",
}


@dataclass(frozen=True)
class FilterCategory:
    """One filter pill shown under the search bar."""

    key: str
    label: str


# Order in which the pills appear in the UI
FILTER_CATEGORIES = (
    FilterCategory("", "All"),
    FilterCategory("doc", "Documents"),
    FilterCategory("sheet", "Sheets"),
    FilterCategory("slide", "Slides"),
    FilterCategory("image", "Images"),
    FilterCategory("audio", "Audio"),
    FilterCategory("video", "Video"),
    FilterCategory("code", "Code"),
)


# parser: the word must START with the operator and have a value after the colon).
_USER_TYPE_FILTER_PATTERN = re.compile(r"(?:^|\s)(?:ext|type):\S", re.IGNORECASE)


def build_search_query(user_text: str, category_key: str) -> str:
    """Appends the selected pill's `type:` filter to the typed query, e.g. "invoice type:doc"."""
    query = user_text.strip()
    if not category_key:
        return query
    if _USER_TYPE_FILTER_PATTERN.search(query):
        return query
    return f"{query} type:{category_key}".strip()


def get_file_category(file_path: str) -> str:
    """Returns the category key ("doc", "image", ...) for a path, or "" if unknown."""
    extension = Path(file_path).suffix.lower()
    for category_key, extensions in CATEGORY_EXTENSIONS.items():
        if extension in extensions:
            return category_key
    return ""


@dataclass(frozen=True)
class FileDetails:
    """Everything a result card needs to display about one file."""

    name: str
    folder: str
    type_name: str      # e.g. "PDF Document", "MP3 Audio"
    size_text: str      # e.g. "1.4 MB" ("" if the file is missing)
    modified_text: str  # e.g. "16 Oct 2026, 21:24" ("" if the file is missing)
    exists: bool


def format_file_size(size_bytes: int) -> str:
    """Formats a byte count as a short human-readable string (e.g. "1.5 KB")."""
    if size_bytes < 1024:
        return f"{size_bytes} B"

    size = float(size_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TB"  # unreachable, keeps type-checkers happy


def format_modified_time(epoch_seconds: float) -> str:
    """Formats a modification timestamp in local time (e.g. "16 Oct 2026, 21:24")."""
    return time.strftime("%d %b %Y, %H:%M", time.localtime(epoch_seconds))


def short_folder(folder: str) -> str:
    """Shortens a folder inside the home folder, e.g. "/home/me/Music/Live" to "Music/Live"."""
    try:
        relative = Path(folder).relative_to(Path.home())
    except ValueError:
        return folder
    return str(relative) if relative.parts else "Home folder"


def describe_file(file_path: str) -> FileDetails:
    """Collects display details for a search result (one cheap `os.stat` call)."""
    path = Path(file_path)
    category_key = get_file_category(file_path)

    extension_label = path.suffix.lstrip(".").upper()
    category_name = CATEGORY_DISPLAY_NAMES[category_key]
    type_name = f"{extension_label} {category_name}" if extension_label else category_name

    try:
        stat_result = os.stat(file_path)
        size_text = format_file_size(stat_result.st_size)
        modified_text = format_modified_time(stat_result.st_mtime)
        exists = True
    except OSError:
        size_text = ""
        modified_text = ""
        exists = False

    return FileDetails(
        name=path.name,
        folder=str(path.parent),
        type_name=type_name,
        size_text=size_text,
        modified_text=modified_text,
        exists=exists,
    )


# Dark text on yellow, like a marker pen; readable in both the light and the dark theme
HIGHLIGHT_STYLE = "background-color:#FFE37D; color:#151A22; font-weight:600;"


# 30 characters without a space, then more
_LONG_RUN_PATTERN = re.compile(r"\S{30}(?=\S)")


def highlight_snippet_html(snippet: str, matched_words: Iterable[str]) -> str:
    """Returns the snippet as escaped HTML with the matched words highlighted, and with
    break points in very long words, such as links, so that they wrap."""
    if not snippet:
        return ""

    break_points = [run.end() for run in _LONG_RUN_PATTERN.finditer(snippet)]
    html_pieces = []
    last_end = 0
    for match in find_matches(snippet, list(matched_words)):
        html_pieces.append(_escape(snippet, last_end, match.start, break_points))
        word = _escape(snippet, match.start, match.end, break_points)
        html_pieces.append(f'<span style="{HIGHLIGHT_STYLE}">{word}</span>')
        last_end = match.end
    html_pieces.append(_escape(snippet, last_end, len(snippet), break_points))
    return "".join(html_pieces)


def _escape(text: str, start: int, end: int, break_points: Sequence[int]) -> str:
    """Escapes text[start:end] for HTML, with an invisible break at the break points in it."""
    pieces = []
    for point in break_points[bisect_right(break_points, start) : bisect_right(break_points, end)]:
        pieces.append(html.escape(text[start:point]))
        start = point
    pieces.append(html.escape(text[start:end]))
    return "\u200b".join(pieces)


# "[02:18]" or "[01:02:18]". A closing "]]" is a duration inside a metadata tag, not a position.
_SNIPPET_TIMESTAMP_PATTERN = re.compile(r"\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\](?!\])")


def find_playback_start(snippet: str, matched_words: Sequence[str]) -> Optional[int]:
    """Returns the second of the line where the snippet's searched words were said, the place a
    recording plays from, or None if they are not in a spoken line."""
    spoken = _SNIPPET_TIMESTAMP_PATTERN.sub(lambda stamp: " " * len(stamp.group()), snippet)
    group = best_matches(spoken, matched_words)
    if not group:
        return None
    first_match = group[0].start

    start = None
    for timestamp in _SNIPPET_TIMESTAMP_PATTERN.finditer(snippet):
        if timestamp.start() > first_match:
            break
        hours, minutes, seconds = (int(part or 0) for part in timestamp.groups())
        start = hours * 3600 + minutes * 60 + seconds
    return start


def format_clock(seconds: int) -> str:
    """Formats a position in a recording, e.g. "12:41" or "1:02:18"."""
    hours, rest = divmod(seconds, 3600)
    clock = f"{rest // 60:02d}:{rest % 60:02d}"
    return f"{hours}:{clock}" if hours else clock


# Where a snippet comes from, e.g. "[Page 3]"; shown as a label instead of inside the text
_PLACE_PATTERN = re.compile(r"^\W*\[(Page \d+|Slide \d+|Chapter \d+|Sheet: [^\]]+)\]\s*")
# Technical notes the extractors add to the text, e.g. "[Audio WAV 11025Hz 1ch [00:24]]"
_FILE_NOTE_PATTERN = re.compile(FILE_NOTE_PATTERN.pattern + r"\s*")


def has_places(category_key: str) -> bool:
    """True for files read in pages, slides or sheets; elsewhere "[Page 3]" is ordinary text."""
    return category_key in ("doc", "sheet", "slide")


def split_place(text: str) -> Tuple[str, str]:
    """Splits "[Page 3] some words" into ("Page 3", "some words")."""
    match = _PLACE_PATTERN.match(text)
    if not match:
        return "", text
    return match.group(1), text[match.end():]


def clean_snippet(text: str, has_timestamps: bool = False) -> str:
    """Removes technical notes, and the timestamps in transcripts and subtitles."""
    text = _FILE_NOTE_PATTERN.sub("", text)
    if has_timestamps:
        text = re.sub(_SNIPPET_TIMESTAMP_PATTERN.pattern + r"\s*", "", text)
    return re.sub(r"\s+", " ", text).strip()


# Matches the counted progress messages emitted by `processor.process_all_batches()`:
#   "Indexing contents: 64/250 files (12 unchanged skipped)..."
#   "Reading text in images: 8/40 images..."
#   "Transcribing audio: 3/12 files (lecture.mp4 40%)..."
_INDEXING_PROGRESS_PATTERN = re.compile(
    r"^(Indexing contents|Reading text in images|Transcribing audio): (\d+)/(\d+) (?:files|images)"
)

_PROGRESS_LABELS = {
    "Indexing contents": "Reading new files",
    "Reading text in images": "Reading text in images",
    "Transcribing audio": "Listening to recordings",
}


def parse_indexing_progress(message: str) -> Optional[Tuple[int, int]]:
    """
    Returns `(files_done, files_total)` from an indexing progress message,
    or None for messages without a count (scanning, saving, ...).
    """
    match = _INDEXING_PROGRESS_PATTERN.match(message.strip())
    if not match:
        return None
    files_done, files_total = int(match.group(2)), int(match.group(3))
    if files_total <= 0:
        return None
    return min(files_done, files_total), files_total


def describe_progress(message: str) -> str:
    """Rewords a progress message for the status bar, e.g. "Reading new files, 64 of 250"."""
    progress = parse_indexing_progress(message)
    if progress is None:
        return message.rstrip(".")
    label = _PROGRESS_LABELS[_INDEXING_PROGRESS_PATTERN.match(message.strip()).group(1)]
    return f"{label}, {progress[0]:,} of {progress[1]:,}"
