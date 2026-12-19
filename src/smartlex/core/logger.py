import logging
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from smartlex.core.config import get_app_data_dir, uses_local_config

MAX_LOG_BYTES = 2_000_000


def get_log_dir() -> Path:
    """Returns ./logs inside the SmartLex project folder and ~/.smartlex/logs everywhere else."""
    log_dir = Path("logs") if uses_local_config() else get_app_data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


@lru_cache(maxsize=None)
def _file_handler(log_file: str) -> Optional[logging.Handler]:
    """One handler per file, shared by all loggers: the size limit only works that way."""
    try:
        return RotatingFileHandler(
            get_log_dir() / log_file, maxBytes=MAX_LOG_BYTES, backupCount=1, encoding="utf-8", errors="replace"
        )
    except OSError:
        return None


def setup_logger(name: str = "search_engine", log_file: str = "search_engine.log") -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)

    if not logger.handlers:
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        for handler in (_file_handler(log_file), logging.StreamHandler()):
            if handler is not None:
                handler.setFormatter(formatter)
                logger.addHandler(handler)

    return logger
