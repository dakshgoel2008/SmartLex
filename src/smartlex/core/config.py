import json
from pathlib import Path
from typing import NamedTuple

from smartlex.core.files import write_text_atomically

CONFIG_FILE = Path("config.json")
USER_DATA_DIR = Path.home() / ".smartlex"

# ASR_MODEL value that selects the models in fast_speech.py; any other value is a Whisper model.
FAST_SPEECH = "fast"


class SpeechQuality(NamedTuple):
    """One speech-to-text choice shown in the settings."""

    name: str
    about: str
    model: str
    download_size: str


SPEECH_QUALITIES = (
    SpeechQuality("Fast", "European languages and Hindi", FAST_SPEECH, "up to 900 MB"),
    SpeechQuality("Best quality for English", "Slower, and better with noisy recordings", "large-v3-turbo", "1.6 GB"),
    SpeechQuality("Balanced", "Most languages, medium speed", "small", "460 MB"),
    SpeechQuality("Smallest", "English only", "base", "140 MB"),
)

# Spoken languages shown in the app: label -> language code, where "" detects it per file
SPEECH_LANGUAGES = {
    "Automatic": "",
    "English": "en",
    "Hindi": "hi",
}

DEFAULT_CONFIG = {
    "NUM_PROCESSES": 8,
    "TOP_KEYWORDS": 150,
    "AUTOCOMPLETE_WORDS": 200,
    "SUPPORTED_FORMATS": [
        # Office Documents & E-Books
        ".pdf",
        ".docx",
        ".xlsx",
        ".pptx",
        ".epub",
        ".odt",
        ".ods",
        ".odp",
        # Plain Text, Data & Source Code
        ".txt",
        ".md",
        ".csv",
        ".json",
        ".py",
        ".cpp",
        ".c",
        ".h",
        ".hpp",
        ".js",
        ".ts",
        ".html",
        ".htm",
        ".xml",
        ".yaml",
        ".yml",
        # Images & Screenshots (EXIF/Metadata + OCR)
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
        ".tiff",
        ".tif",
        ".gif",
        # Audio Recordings (ID3/RIFF/Vorbis/MP4 Tags + Transcripts/ASR)
        ".mp3",
        ".wav",
        ".flac",
        ".m4a",
        ".ogg",
        ".aac",
        ".opus",
        # Video & Subtitle Tracks (Metadata + [MM:SS] Subtitles/ASR)
        ".mp4",
        ".mkv",
        ".mov",
        ".webm",
        ".avi",
        ".m4v",
        ".srt",
        ".vtt",
        ".lrc",
    ],
    "INDEX_FOLDER": "all",
    "OUTPUT_FILE": "output.json",
    "INDEX_FILE": "index.slex",
    "CATALOG_FILE": "smartlex_catalog.db",
    "AUTOCOMPLETE_FILE": "autocomplete_words.json",
    # Speech-to-text is opt-in because its model is downloaded on first use.
    "ASR_ENABLED": False,
    "ASR_MODEL": FAST_SPEECH,
    # Language code such as "hi" or "en"; empty detects it per file.
    "ASR_LANGUAGE": "",
    # "light", "dark" or empty to follow the system.
    "APPEARANCE": "",
}


def get_app_data_dir() -> Path:
    """
    Returns `~/.smartlex` for global PyPI installations so SmartLex can be
    launched from any working directory without scattering index files.
    """
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return USER_DATA_DIR


def _read_settings(config_file: Path) -> dict:
    """Returns the settings in a file, or {} if it is missing or damaged."""
    try:
        settings = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(settings, dict):
        return {}
    return {key.upper(): value for key, value in settings.items()}


def uses_local_config() -> bool:
    """True when started in the SmartLex project folder. Many other projects also have a
    config.json, so the file counts only if it holds SmartLex settings.
    """
    return any(key in DEFAULT_CONFIG for key in _read_settings(CONFIG_FILE))


def _is_usable(value, default) -> bool:
    """Rejects values that were edited by hand into something the app cannot work with."""
    if type(value) is not type(default) or (default and not value and value is not False):
        return False
    if type(value) is int:
        return value > 0
    if isinstance(value, list):
        return all(isinstance(item, str) and item for item in value)
    return True


def save_user_setting(key: str, value) -> None:
    """Stores one setting in the config file load_config reads, keeping the other settings."""
    config_file = CONFIG_FILE if uses_local_config() else get_app_data_dir() / "config.json"
    settings = _read_settings(config_file)
    settings[key] = value
    write_text_atomically(config_file, json.dumps(settings, indent=2))


def load_config() -> dict:
    """Loads ./config.json (in the repo) or ~/.smartlex/config.json, merged over DEFAULT_CONFIG."""
    is_local = uses_local_config()
    data_dir = Path() if is_local else get_app_data_dir()
    merged = dict(DEFAULT_CONFIG)
    for key, value in _read_settings(CONFIG_FILE if is_local else data_dir / "config.json").items():
        if key not in DEFAULT_CONFIG or _is_usable(value, DEFAULT_CONFIG[key]):
            merged[key] = value

    if not is_local:
        # Installed with pip: keep the index and catalog in ~/.smartlex/
        for path_key in ("INDEX_FOLDER", "OUTPUT_FILE", "INDEX_FILE", "CATALOG_FILE", "AUTOCOMPLETE_FILE"):
            merged[path_key] = str(data_dir / merged[path_key])
    return merged
