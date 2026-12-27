import os
import sqlite3
import time
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QIcon, QKeySequence
from PyQt5.QtWidgets import (
    QApplication,
    QMenu,
    QMessageBox,
    QPushButton,
    QShortcut,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from smartlex.core.config import load_config
from smartlex.core.index_manager import generate_autocomplete
from smartlex.core.logger import setup_logger
from smartlex.core.media_extractors import asr_model_problem
from smartlex.core.native_engine import SmartLexEngine
from smartlex.core.scanner import get_available_drives
from smartlex.core.watcher import RealTimeFileWatcher
from smartlex.gui.data_removal import ask_to_remove, start_removal
from smartlex.gui.error_handling import describe_error
from smartlex.gui.file_actions import (
    find_media_player,
    open_file_with_default_app,
    play_from_time,
    reveal_in_file_manager,
)
from smartlex.gui.header import Header
from smartlex.gui.home_page import HomePage
from smartlex.gui.icons import LOGO_FILE
from smartlex.gui.missing_files import MissingFileFinder
from smartlex.gui.preview_panel import PreviewPanel
from smartlex.gui.recent_searches import clear_recent_searches, load_recent_searches, remember_search
from smartlex.gui.result_formatting import build_search_query, format_clock
from smartlex.gui.search_widgets import ResultListWidget
from smartlex.gui.settings_page import SettingsPage
from smartlex.gui.status_bar import StatusBar
from smartlex.gui.theme import apply_theme
from smartlex.gui.threads import IndexingThread
from smartlex.gui.widgets import CustomCompleter, make_label

logger = setup_logger(__name__)

# On close, how long to wait for background work to stop before exiting anyway
SHUTDOWN_WAIT_SECONDS = 5
SHUTDOWN_POLL_MS = 100

# Waits after the last key press before searching, and after a selection before previewing
SEARCH_DELAY_MS = 120
PREVIEW_DELAY_MS = 60

# Pasting a whole page would otherwise freeze the window while every word is looked up.
MAX_QUERY_LENGTH = 300

WINDOW_SIZE = (1200, 780)
MIN_WINDOW_SIZE = (920, 640)
# Part of the screen the window may take at first; the rest is left for its title bar.
SCREEN_SHARE = 0.9


def _ranking(results):
    return [(result["path"], result["score"]) for result in results]


class MyWidget(QWidget):
    """The SmartLex window: search page, settings page and the status bar below them."""

    watcher_updated_signal = pyqtSignal()
    closing = pyqtSignal()

    def __init__(self, autocomplete_words, engine, start_sync_immediately=False):
        super().__init__()
        self.engine = engine
        self.indexing_thread = None
        self.file_watcher = None
        self._sync_again = False
        self._closing = False
        self._shutdown_deadline = 0.0

        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.timeout.connect(self.perform_search)
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._update_preview)

        self._missing_files = MissingFileFinder(self)
        self._missing_files.found_late.connect(self._on_files_missing)

        apply_theme(load_config()["APPEARANCE"])
        self._build_ui()
        self._setup_shortcuts()
        self.completer = CustomCompleter(autocomplete_words, self)
        self.search_input.setCompleter(self.completer)
        self.search_input.setFocus()

        self.watcher_updated_signal.connect(self._on_watcher_updated)
        self._start_realtime_watcher()
        if start_sync_immediately:
            QTimer.singleShot(50, self.trigger_incremental_sync)

    # Layout

    def _build_ui(self):
        self.setObjectName("Window")
        self.setWindowTitle("SmartLex")
        self.setWindowIcon(QIcon(str(LOGO_FILE)))
        self.setMinimumSize(*MIN_WINDOW_SIZE)
        self.resize(*WINDOW_SIZE)

        self.header = Header()
        self.header.search_box.clear_clicked.connect(self.clear_search)
        self.header.filter_bar.category_changed.connect(lambda _category: self.perform_search())
        self.header.settings_button.clicked.connect(self.show_settings)
        self.filter_bar = self.header.filter_bar
        self.search_input = self.header.search_box.input
        self.search_input.setMaxLength(MAX_QUERY_LENGTH)
        self.search_input.textChanged.connect(lambda _text: self.search_timer.start(SEARCH_DELAY_MS))

        self.home_page = HomePage()
        self.home_page.search_requested.connect(self._search_for)
        self.home_page.settings_requested.connect(self.show_settings)
        self.home_page.clear_recent_requested.connect(self._clear_recent)
        self._refresh_home()

        self.body = QStackedWidget()
        self.results_page = self._build_results_page()
        self.empty_page = self._build_empty_page()
        for page in (self.home_page, self.results_page, self.empty_page):
            self.body.addWidget(page)

        self.search_page = QWidget()
        search_layout = QVBoxLayout(self.search_page)
        search_layout.setContentsMargins(0, 0, 0, 0)
        search_layout.setSpacing(0)
        search_layout.addWidget(self.header)
        search_layout.addWidget(self.body, stretch=1)

        self.settings_page = SettingsPage()
        self.settings_page.close_requested.connect(self._close_settings)
        self.settings_page.speech_changed.connect(self._on_speech_changed)
        self.settings_page.appearance_changed.connect(self._on_appearance_changed)
        self.settings_page.removal_requested.connect(self._remove_data)

        self.pages = QStackedWidget()
        self.pages.addWidget(self.search_page)
        self.pages.addWidget(self.settings_page)

        self.status_bar = StatusBar()
        self.status_bar.sync_button.clicked.connect(self.trigger_incremental_sync)
        self.status_bar.show_ready(len(self.engine))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.pages, stretch=1)
        layout.addWidget(self.status_bar)

    def _build_results_page(self):
        self.results_label = make_label("", "SectionTitle")
        self.results_label.setContentsMargins(16, 0, 0, 0)
        self.result_list = ResultListWidget()
        self.result_list.itemDoubleClicked.connect(self._open_selected)
        self.result_list.open_item_requested.connect(self._open_selected)
        self.result_list.currentRowChanged.connect(lambda _row: self._preview_timer.start(PREVIEW_DELAY_MS))
        self.result_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.result_list.customContextMenuRequested.connect(self._show_result_context_menu)

        list_side = QWidget()
        list_side.setMinimumWidth(440)
        list_layout = QVBoxLayout(list_side)
        list_layout.setContentsMargins(14, 14, 8, 8)
        list_layout.setSpacing(8)
        list_layout.addWidget(self.results_label)
        list_layout.addWidget(self.result_list, stretch=1)

        self.preview = PreviewPanel()
        self.preview.open_requested.connect(self._open_file)
        self.preview.play_requested.connect(self._play_file)
        self.preview.reveal_requested.connect(self._reveal_file)
        self.preview.copy_requested.connect(self._copy_path)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(4)
        splitter.addWidget(list_side)
        splitter.addWidget(self.preview)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([760, 440])
        return splitter

    def _build_empty_page(self):
        self.empty_title = make_label("", "EmptyTitle", wrap=True)
        self.empty_hint = make_label("", wrap=True)
        for label in (self.empty_title, self.empty_hint):
            label.setAlignment(Qt.AlignCenter)
        self.search_all_button = QPushButton("Search all file types")
        self.search_all_button.setCursor(Qt.PointingHandCursor)
        self.search_all_button.clicked.connect(self._search_all_types)

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 96, 24, 24)
        layout.setSpacing(10)
        layout.addWidget(self.empty_title)
        layout.addWidget(self.empty_hint)
        layout.addSpacing(8)
        layout.addWidget(self.search_all_button, alignment=Qt.AlignHCenter)
        layout.addStretch()
        return page

    def _setup_shortcuts(self):
        shortcuts = {
            "Ctrl+F": self._focus_search,
            "Ctrl+,": self.show_settings,
            "Escape": self._on_escape,
            "Ctrl+Return": self._reveal_selected_result,
            "Ctrl+Enter": self._reveal_selected_result,
        }
        for keys, action in shortcuts.items():
            QShortcut(QKeySequence(keys), self).activated.connect(action)

        copy_shortcut = QShortcut(QKeySequence(QKeySequence.Copy), self.result_list)
        copy_shortcut.setContext(Qt.WidgetShortcut)
        copy_shortcut.activated.connect(self._copy_selected_result_path)

    # Background work

    def _start_realtime_watcher(self):
        if self._closing or self.file_watcher is not None:
            return
        self.file_watcher = RealTimeFileWatcher(
            engine=self.engine,
            watch_roots=get_available_drives(),
            supported_extensions=load_config()["SUPPORTED_FORMATS"],
            on_index_updated=lambda _engine: self.watcher_updated_signal.emit(),
            is_syncing=lambda: self.indexing_thread is not None and self.indexing_thread.isRunning(),
        )
        self.file_watcher.start()

    def _on_watcher_updated(self):
        self.update_index(self.engine, generate_autocomplete(self.engine, load_config()["AUTOCOMPLETE_WORDS"]))

    def closeEvent(self, event):
        if not self._closing:
            self._closing = True
            self.closing.emit()
            self._shutdown_deadline = time.monotonic() + SHUTDOWN_WAIT_SECONDS
            self.search_timer.stop()
            self._preview_timer.stop()
            if self.file_watcher is not None:
                self.file_watcher.request_stop()
            if self.indexing_thread is not None and self.indexing_thread.isRunning():
                self.indexing_thread.cancel()
            if self._background_work_running():
                # Waiting here would freeze the window, so hide it and check back shortly.
                self.hide()
                QTimer.singleShot(SHUTDOWN_POLL_MS, self._continue_shutdown)

        if self._background_work_running():
            event.ignore()
            return
        super().closeEvent(event)

    def _background_work_running(self):
        indexing = self.indexing_thread is not None and self.indexing_thread.isRunning()
        watching = self.file_watcher is not None and self.file_watcher.is_running()
        return indexing or watching

    def _continue_shutdown(self):
        if not self._background_work_running():
            self.close()
        elif time.monotonic() < self._shutdown_deadline:
            QTimer.singleShot(SHUTDOWN_POLL_MS, self._continue_shutdown)
        else:
            # A speech or OCR step cannot be interrupted. Exiting mid-step is safe: saved
            # files are replaced in one step and finished work is already in the catalog.
            logger.info("Exiting while background work finishes its current step.")
            self._forget_interrupted_reads()
            os._exit(0)

    def _forget_interrupted_reads(self):
        # The files being read now did not crash the app; the user closed it.
        try:
            self.engine.catalog.forget_interrupted_reads()
        except sqlite3.Error as e:
            logger.warning(f"Could not update the catalog while closing: {e}")

    def fit_to_screen(self):
        """Opens no larger than the screen, so a small laptop screen shows the whole window."""
        screen = self.screen()
        if screen is None:
            return
        room = screen.availableGeometry()
        width, height = int(room.width() * SCREEN_SHARE), int(room.height() * SCREEN_SHARE)
        self.setMinimumSize(min(MIN_WINDOW_SIZE[0], width), min(MIN_WINDOW_SIZE[1], height))
        self.resize(min(WINDOW_SIZE[0], width), min(WINDOW_SIZE[1], height))

    def bring_to_front(self):
        """Called when SmartLex is started again while this window is open."""
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def trigger_incremental_sync(self):
        if self._closing:
            return
        if self.indexing_thread and self.indexing_thread.isRunning():
            return
        self._sync_again = False
        self.status_bar.show_syncing()

        self.indexing_thread = IndexingThread(self, engine=self.engine)
        self.indexing_thread.progress.connect(self.status_bar.show_progress)
        self.indexing_thread.tier_ready_signal.connect(self.update_index)
        self.indexing_thread.finished_signal.connect(self._on_sync_finished)
        self.indexing_thread.error_signal.connect(self.status_bar.show_problem)
        # QThread's built-in `finished` fires after run() returns for ANY reason
        # (success, error, or cancel) and after all of its other signals.
        self.indexing_thread.finished.connect(self._on_indexing_thread_stopped)
        self.indexing_thread.start()

    def _on_sync_finished(self, engine, words):
        self.update_index(engine, words)
        if asr_model_problem():
            self.status_bar.show_problem(f"{asr_model_problem()} Then press Check for new files.")

    def _on_indexing_thread_stopped(self):
        self.status_bar.show_ready(len(self.engine))
        if self._sync_again:
            self.trigger_incremental_sync()

    def update_index(self, engine, autocomplete_words):
        self.engine = engine
        self.completer.set_words(autocomplete_words)
        if self.body.currentWidget() is not self.home_page:
            self.perform_search(keep_position=True)

    # Searching

    def _current_query(self):
        """The full query sent to the engine: typed text + selected filter pill."""
        return build_search_query(self.search_input.text(), self.filter_bar.current_category())

    def perform_search(self, keep_position=False):
        """Shows the results of the current query. `keep_position` keeps the selected file and scroll."""
        self.search_timer.stop()
        query = self._current_query()
        if not query:
            self._show_home()
            return

        started = time.perf_counter()
        try:
            results = self._without_missing_files(self.engine.search_detailed(query, with_snippets=False))
            # A background update that changed nothing here must not disturb what the user is reading.
            showing_results = self.body.currentWidget() is self.results_page
            if keep_position and showing_results and _ranking(results) == _ranking(self.result_list.results):
                return
            if results:
                self._show_results(results, keep_position)
            else:
                self._show_nothing_found()
        except Exception as e:
            logger.error(f"Search error for '{query}': {e}")
            self.status_bar.show_problem(f"This search did not work: {e}")
            return
        logger.info(f"'{query}': {len(results)} results in {(time.perf_counter() - started) * 1000:.0f} ms")

    def _without_missing_files(self, results):
        missing = set(self._missing_files.find([result["path"] for result in results]))
        if not missing:
            return results
        self._on_files_missing(missing)
        return [result for result in results if result["path"] not in missing]

    def _on_files_missing(self, paths):
        """The watcher takes them out of the index, which then refreshes the results."""
        if self.file_watcher is not None:
            self.file_watcher.notify_missing(paths)

    def _show_home(self):
        self.result_list.clear()
        self._refresh_home()
        self.header.set_compact(False)
        self.body.setCurrentWidget(self.home_page)

    def _refresh_home(self):
        self.home_page.show_recent(load_recent_searches())
        self.home_page.show_examples(load_config()["ASR_ENABLED"])

    def _show_nothing_found(self):
        typed = self.search_input.text().strip()
        filtered = bool(self.filter_bar.current_category())
        self.empty_title.setText(f"Nothing found for “{typed}”" if typed else "No files of this type yet")
        if self.indexing_thread and self.indexing_thread.isRunning():
            self.empty_hint.setText("SmartLex is still reading your files, so it may appear soon.")
        else:
            self.empty_hint.setText("Check the spelling, or try fewer words." if typed else "")
        self.search_all_button.setVisible(filtered and bool(typed))
        self.result_list.clear()
        self.header.set_compact(True)
        self.body.setCurrentWidget(self.empty_page)

    def _show_results(self, results, keep_position):
        selected_path = self.result_list.selected_file_path() if keep_position else None
        scroll_bar = self.result_list.verticalScrollBar()
        scroll_position = scroll_bar.value() if keep_position else 0
        card_count = self.result_list.count() if keep_position else 0

        # The page is shown first so the cards are measured at their final width.
        self.setUpdatesEnabled(False)
        try:
            self.header.set_compact(True)
            self.body.setCurrentWidget(self.results_page)
            count = len(results)
            self.results_label.setText(
                "1 file matches" if count == 1 else f"{count}{'+' if count == 100 else ''} files match, best first"
            )
            self.result_list.show_results(results, self._snippet_for, card_count)
            self.result_list.setCurrentRow(max(0, self.result_list.row_of(selected_path)))
            scroll_bar.setValue(scroll_position)
        finally:
            self.setUpdatesEnabled(True)

    def _snippet_for(self, result):
        try:
            return self.engine.catalog.generate_snippet(result["path"], result.get("matched_words", []))
        except sqlite3.Error as e:
            logger.error(f"No snippet for {result['path']}: {e}")
            return ""

    def _update_preview(self):
        result = self.result_list.selected_result()
        if result is None:
            return
        try:
            self.preview.show_result(result, self.engine.catalog.get_document_text(result["path"]))
        except Exception as e:
            logger.error(f"No preview for {result['path']}: {e}")

    def _search_for(self, text):
        self.search_input.setText(text)
        self.search_input.setFocus()
        self.perform_search()

    def _search_all_types(self):
        self.filter_bar.reset()
        self.perform_search()
        self.search_input.setFocus()

    def clear_search(self):
        self.search_input.clear()
        self.filter_bar.reset()
        self.perform_search()
        self.search_input.setFocus()

    def _clear_recent(self):
        clear_recent_searches()
        self._refresh_home()

    # Settings

    def show_settings(self):
        self.pages.setCurrentWidget(self.settings_page)

    def _close_settings(self):
        self._refresh_home()
        self.pages.setCurrentWidget(self.search_page)
        self.search_input.setFocus()

    def _on_speech_changed(self):
        if self.indexing_thread and self.indexing_thread.isRunning():
            # Finished work is saved, so a restart only changes what is still to be read.
            self._sync_again = True
            self.indexing_thread.cancel()
        elif load_config()["ASR_ENABLED"]:
            self.trigger_incremental_sync()

    def _on_appearance_changed(self, appearance):
        apply_theme(appearance)
        if self.body.currentWidget() is self.results_page:
            self._show_results(self.result_list.results, keep_position=True)

    def _remove_data(self):
        with_models = ask_to_remove(self)
        if with_models is None:
            return
        try:
            start_removal(with_models)
        except OSError as e:
            QMessageBox.warning(self, "Nothing was removed", describe_error(e))
            return
        self.close()

    # Keyboard

    def _focus_search(self):
        if self.pages.currentWidget() is self.settings_page:
            self._close_settings()
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _on_escape(self):
        if self.pages.currentWidget() is self.settings_page:
            self._close_settings()
        else:
            self.clear_search()

    def keyPressEvent(self, event):
        if not self.search_input.hasFocus():
            super().keyPressEvent(event)
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.perform_search()
            remember_search(self.search_input.text())
        elif event.key() == Qt.Key_Down and self.result_list.count():
            self.result_list.setFocus()
            self.result_list.setCurrentRow(min(1, self.result_list.count() - 1))

    # Result actions

    def _open_selected(self, _item=None):
        """Double click and Enter do what the main button of the preview does."""
        file_path = self.result_list.selected_file_path()
        if not file_path:
            return
        self._update_preview()  # it may still show the file selected before
        if not self.preview.press_main_button(file_path):
            self._open_file(file_path)

    def _reveal_selected_result(self):
        file_path = self.result_list.selected_file_path()
        if file_path:
            self._reveal_file(file_path)

    def _copy_selected_result_path(self):
        file_path = self.result_list.selected_file_path()
        if file_path:
            self._copy_path(file_path)

    def _show_result_context_menu(self, position):
        # For list widgets, `position` is in viewport coordinates
        item = self.result_list.itemAt(position)
        if item is None:
            return
        self.result_list.setCurrentItem(item)
        file_path = self.result_list.selected_file_path()

        menu = QMenu(self)
        menu.addAction("Open").triggered.connect(lambda: self._open_file(file_path))
        menu.addAction("Show in folder").triggered.connect(lambda: self._reveal_file(file_path))
        menu.addSeparator()
        menu.addAction("Copy path").triggered.connect(lambda: self._copy_path(file_path))
        menu.exec_(self.result_list.viewport().mapToGlobal(position))
        menu.deleteLater()  # a new menu is made for every right click

    def _open_file(self, file_path):
        self._run_file_action(file_path, f"Opened {Path(file_path).name}", lambda: open_file_with_default_app(file_path))

    def _reveal_file(self, file_path):
        name = Path(file_path).name
        self._run_file_action(file_path, f"Showing {name} in its folder", lambda: reveal_in_file_manager(file_path))

    def _play_file(self, file_path, start_seconds):
        player = find_media_player()
        if player is None:
            self._open_file(file_path)  # the player was removed meanwhile
            return
        self._run_file_action(
            file_path,
            f"Playing {Path(file_path).name} from {format_clock(start_seconds)}",
            lambda: play_from_time(player, file_path, start_seconds),
        )

    def _run_file_action(self, file_path, done_message, action):
        """Runs an action on a result's file and reports the outcome in the status bar."""
        if not Path(file_path).exists():
            logger.warning(f"The file no longer exists: {file_path}")
            QMessageBox.warning(
                self, "File not found", f"This file was moved or deleted:\n{file_path}"
            )
            self._on_files_missing([file_path])
            return
        try:
            action()
        except Exception as e:
            logger.error(f"File action failed: {e} - {file_path}")
            self.status_bar.show_problem(f"That did not work: {e}")
            return
        remember_search(self.search_input.text())
        self.status_bar.show_message(done_message)

    def _copy_path(self, file_path):
        QApplication.clipboard().setText(file_path)
        self.status_bar.show_message("Path copied")
