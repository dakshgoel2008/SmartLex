import json
import os
import signal
import sqlite3
import sys
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QMessageBox

from smartlex.core.config import load_config
from smartlex.core.index_manager import load_index
from smartlex.core.logger import setup_logger
from smartlex.gui.data_removal import KEEP_MODELS, REMOVE_DATA, remove_data
from smartlex.gui.error_handling import describe_error, keep_running_after_errors
from smartlex.gui.main_window import MyWidget
from smartlex.gui.single_instance import SingleInstance

logger = setup_logger("main")


def load_autocomplete_words(file_path: str) -> list:
    """Returns the saved word list, or [] if it is missing or damaged; the next sync saves it again."""
    try:
        words = json.loads(Path(file_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [word for word in words if isinstance(word, str)] if isinstance(words, list) else []


def open_window() -> MyWidget:
    """Opens the window at once; files are checked in the background."""
    cfg = load_config()
    index_file, legacy_file = cfg["INDEX_FILE"], cfg["OUTPUT_FILE"]
    use_legacy = os.path.exists(legacy_file) and not os.path.exists(index_file)
    engine = load_index(legacy_file if use_legacy else index_file, cfg["CATALOG_FILE"])
    words = load_autocomplete_words(cfg["AUTOCOMPLETE_FILE"])
    window = MyWidget(words, engine, start_sync_immediately=True)
    window.fit_to_screen()
    window.show()
    return window


def main():
    # Ctrl+C in the terminal would otherwise be ignored. Stopping at any moment is safe.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    # Sizes are in pixels, so high-resolution screens need Qt to scale them.
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    app = QApplication(sys.argv)
    app.setApplicationName("SmartLex")
    if REMOVE_DATA in sys.argv:
        remove_data(with_models=KEEP_MODELS not in sys.argv)
        return
    keep_running_after_errors()

    logger.info("Starting SmartLex")
    try:
        instance = SingleInstance(Path(load_config()["INDEX_FILE"]).parent)
        if not instance.is_first():
            logger.info("SmartLex is already open")
            return
        app.main_window = open_window()
    except (OSError, sqlite3.Error) as e:
        logger.error("SmartLex could not start", exc_info=True)
        QMessageBox.critical(None, "SmartLex could not start", describe_error(e))
        sys.exit(1)

    instance.show_requested.connect(app.main_window.bring_to_front)
    app.main_window.closing.connect(instance.stop_listening)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
