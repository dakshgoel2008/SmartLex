import json
import sqlite3
from pathlib import Path

from PyQt5.QtCore import QThread, pyqtSignal

from smartlex.core.catalog import is_damage
from smartlex.core.config import load_config
from smartlex.core.files import write_text_atomically
from smartlex.core.index_manager import generate_autocomplete, save_index
from smartlex.core.logger import setup_logger
from smartlex.core.processor import process_all_batches
from smartlex.core.scanner import scan_all_drives
from smartlex.gui.error_handling import describe_error

logger = setup_logger(__name__)


class IndexingThread(QThread):
    progress = pyqtSignal(str)
    tier_ready_signal = pyqtSignal(object, list)
    finished_signal = pyqtSignal(object, list)
    error_signal = pyqtSignal(str)

    def __init__(self, parent=None, engine=None):
        super().__init__(parent)
        self.cfg = load_config()
        self.engine = engine
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True
        logger.info("Indexing cancellation requested")

    def _on_tier_ready(self, live_engine):
        if not self._is_cancelled:
            words = generate_autocomplete(live_engine, self.cfg["AUTOCOMPLETE_WORDS"])
            self.tier_ready_signal.emit(live_engine, words)

    def run(self):
        try:
            try:
                self._sync()
            except sqlite3.DatabaseError as e:
                if not is_damage(e):
                    raise
                self.engine.catalog.start_over()
                self._sync()
        except Exception as e:
            logger.error("Indexing stopped", exc_info=True)
            self._emit_error(describe_error(e))

    def _sync(self):
        self._emit_progress("Looking for new files...")
        batch_files = scan_all_drives(
            extensions=self.cfg["SUPPORTED_FORMATS"],
            num_processes=self.cfg["NUM_PROCESSES"],
            output_folder=self.cfg["INDEX_FOLDER"],
            progress_callback=self._emit_progress,
        )
        if self._is_cancelled:
            return
        if not batch_files:
            self._emit_error("No files to search were found on this computer.")
            return

        # File names first, then contents, then text in images and speech
        engine = process_all_batches(
            batch_files,
            self.cfg["TOP_KEYWORDS"],
            progress_callback=self._emit_progress,
            engine=self.engine,
            on_tier_ready=self._on_tier_ready,
            should_cancel=lambda: self._is_cancelled,
        )
        if self._is_cancelled:
            return

        self._emit_progress("Saving...")
        words = generate_autocomplete(engine, self.cfg["AUTOCOMPLETE_WORDS"])
        self.finished_signal.emit(engine, words)
        if not save_index(engine, self.cfg["INDEX_FILE"]):
            self._emit_error("The index could not be saved. Is your disk full? Searching still works.")
            return
        write_text_atomically(Path(self.cfg["AUTOCOMPLETE_FILE"]), json.dumps(words, indent=2))
        logger.info(f"Indexing completed: {len(engine)} files, {len(words)} autocomplete words")

    def _emit_progress(self, message):
        if not self._is_cancelled:
            self.progress.emit(message)

    def _emit_error(self, message):
        logger.error(message)
        self.error_signal.emit(message)
