"""Loads speech models from this computer, downloading or repairing them only when needed."""

import os
from pathlib import Path
from typing import Any, Callable, List

from smartlex.core.logger import setup_logger

logger = setup_logger(__name__)

# The xet download path stalled forever at 0 bytes on a real install.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


def cpu_threads() -> int:
    """One thread per physical core; hyper-threads make speech models slower."""
    return max(1, (os.cpu_count() or 2) // 2)


def load_whisper(name: str):
    from faster_whisper import WhisperModel  # type: ignore

    options = {"device": "cpu", "compute_type": "int8", "cpu_threads": cpu_threads()}
    try:
        # Without this, a slow connection delays even a model that was downloaded long ago.
        return WhisperModel(name, local_files_only=True, **options)
    except Exception as e:
        logger.info(f"Downloading the speech model {name}: {e}")
        return WhisperModel(name, **options)


def load_from_hub(repo: str, revision: str, patterns: List[str], create: Callable[[str], Any]) -> Any:
    """Returns `create(folder)` for a model folder that is downloaded once."""
    from huggingface_hub import snapshot_download  # type: ignore

    wanted = {"repo_id": repo, "revision": revision, "allow_patterns": patterns}
    try:
        folder = snapshot_download(local_files_only=True, **wanted)
        return create(folder)
    except MemoryError:
        raise
    except Exception as e:
        logger.info(f"Downloading the speech model {repo}: {e}")

    folder = snapshot_download(**wanted)
    _delete_damaged_files(repo, revision, Path(folder))
    return create(snapshot_download(**wanted))


def _delete_damaged_files(repo: str, revision: str, folder: Path) -> None:
    """Deletes files whose size is wrong, so that they are downloaded again."""
    from huggingface_hub import HfApi  # type: ignore

    for expected in HfApi().model_info(repo, revision=revision, files_metadata=True).siblings:
        path = folder / expected.rfilename
        if path.exists() and path.stat().st_size != expected.size:
            logger.warning(f"The model file {path.name} is damaged and is downloaded again.")
            path.resolve().unlink()
            path.unlink(missing_ok=True)
