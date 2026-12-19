import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# Render Qt widgets without a visible window (works on CI and headless machines)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt5 import sip
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QLabel, QPushButton

    PYQT5_AVAILABLE = True
except ImportError:
    PYQT5_AVAILABLE = False


@unittest.skipUnless(PYQT5_AVAILABLE, "PyQt5 is not installed")
class TestPhase4SearchWindow(unittest.TestCase):
    """Drives the real search window offscreen: cards, filters, progress and file actions."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # Imported here so the module can still be collected when PyQt5 is missing
        from smartlex.core.native_engine import SmartLexEngine
        from smartlex.core.processor import process_files_parallel
        from smartlex.gui.main_window import MyWidget

        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

        self.notes_path = self.root / "revenue_notes.md"
        self.sheet_path = self.root / "revenue_table.csv"
        self.notes_path.write_text(
            "Meeting notes: quarterly revenue forecast looks strong.", encoding="utf-8"
        )
        self.sheet_path.write_text("region,revenue\nnorth,1200\n", encoding="utf-8")

        self.engine = SmartLexEngine(
            index_file=str(self.root / "test.slex"),
            catalog_file=str(self.root / "test.db"),
        )
        process_files_parallel([str(self.notes_path), str(self.sheet_path)], engine=self.engine)

        # Keep the real-time watcher scoped to the temp folder instead of the home directory
        self.drives_patch = mock.patch(
            "smartlex.gui.main_window.get_available_drives", return_value=[str(self.root)]
        )
        self.drives_patch.start()
        # Keep the recent searches of these tests out of the real home folder
        self.recent_patch = mock.patch(
            "smartlex.gui.recent_searches.get_app_data_dir", return_value=self.root
        )
        self.recent_patch.start()

        self.window = MyWidget([], self.engine, start_sync_immediately=False)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        # Closing no longer blocks, so let the watcher threads finish before deleting their folder.
        for _ in range(250):
            if not self.window._background_work_running():
                break
            QTest.qWait(20)
        # Python might otherwise delete it while Qt restyles the next window, which crashes.
        sip.delete(self.window)
        self.drives_patch.stop()
        self.recent_patch.stop()
        self.temp_dir.cleanup()

    def _search(self, text):
        self.window.search_input.setText(text)
        self.window.perform_search()  # run now instead of after the typing delay
        self.app.processEvents()

    def _result_paths(self):
        result_list = self.window.result_list
        return [result_list.item(row).data(Qt.UserRole) for row in range(result_list.count())]

    def _click_pill(self, category_key):
        button = self.window.filter_bar._buttons_by_key[category_key]
        QTest.mouseClick(button, Qt.LeftButton)
        self.app.processEvents()


    def _labels(self, widget):
        return {label.objectName(): label for label in widget.findChildren(QLabel)}

    def test_results_are_rendered_as_cards_with_highlighted_snippets(self):
        self._search("forecast")

        self.assertEqual(self._result_paths(), [str(self.notes_path)])
        self.assertEqual(self.window.results_label.text(), "1 file matches")

        result_list = self.window.result_list
        card = result_list.itemWidget(result_list.item(0))
        self.assertEqual(card.objectName(), "ResultCard")

        labels = self._labels(card)
        self.assertEqual(labels["CardTitle"].text(), "revenue_notes.md")
        self.assertIn(str(self.root), labels["CardPath"].text())
        self.assertIn("forecast</span>", labels["CardSnippet"].text())

        # The card fills the list width and is tall enough for its wrapped content
        self.assertGreaterEqual(card.width(), result_list.viewport().width() - 20)
        self.assertGreaterEqual(card.height(), card.minimumSizeHint().height())

    def test_filter_pills_narrow_results_and_support_browsing(self):
        self._search("revenue")
        self.assertEqual(set(self._result_paths()), {str(self.notes_path), str(self.sheet_path)})

        self._click_pill("sheet")
        self.assertEqual(self._result_paths(), [str(self.sheet_path)])

        # Pill only, empty search box: lists every file of that category
        self.window.search_input.clear()
        self._click_pill("doc")
        self.assertEqual(self._result_paths(), [str(self.notes_path)])

        # "All" with an empty box goes home; clearing resets the pill
        self._click_pill("")
        self.assertIs(self.window.body.currentWidget(), self.window.home_page)
        self._click_pill("video")
        self.window.clear_search()
        self.assertEqual(self.window.filter_bar.current_category(), "")

    def test_empty_results_offer_to_drop_the_filter(self):
        self._click_pill("image")
        self.assertIs(self.window.body.currentWidget(), self.window.empty_page)
        self.assertTrue(self.window.search_all_button.isHidden())

        self._search("forecast")
        self.assertIn("forecast", self.window.empty_title.text())
        self.window.search_all_button.click()
        self.assertEqual(self._result_paths(), [str(self.notes_path)])

    def test_typing_keeps_focus_while_the_page_changes(self):
        self.window.activateWindow()
        self.window.search_input.setFocus()
        QTest.keyClicks(self.window.search_input, "forecast")
        QTest.qWait(300)
        self.assertIs(self.window.body.currentWidget(), self.window.results_page)
        self.assertTrue(self.window.search_input.hasFocus())

        QTest.keyClick(self.window, Qt.Key_Escape)
        self.assertIs(self.window.body.currentWidget(), self.window.home_page)
        self.assertEqual(self.window.search_input.text(), "")

    def test_long_results_are_built_in_portions(self):
        for i in range(50):
            # Real contents, because the watcher may read the files during the test
            path = self.root / f"file{i}.txt"
            path.write_text("shared words", encoding="utf-8")
            self.engine.add_or_update_document(str(path), "shared words")
        self._search("shared")
        result_list = self.window.result_list
        self.assertEqual(self.window.results_label.text(), "50 files match, best first")
        self.assertLess(result_list.count(), 50)

        for _ in range(10):
            result_list.verticalScrollBar().setValue(result_list.verticalScrollBar().maximum())
            QTest.qWait(20)
        paths = self._result_paths()
        self.assertEqual(len(paths), 50)
        self.assertEqual(len(set(paths)), 50)

    def test_background_updates_keep_the_selected_result(self):
        self._search("revenue")
        self.window.result_list.setCurrentRow(1)
        selected = self.window.result_list.selected_file_path()

        with mock.patch.object(self.window.result_list, "show_results") as rebuild:
            self.window.update_index(self.engine, [])
        rebuild.assert_not_called()

        (self.root / "new.txt").touch()
        self.engine.add_or_update_document(str(self.root / "new.txt"), "revenue revenue revenue")
        self.window.update_index(self.engine, [])
        self.assertEqual(self.window.result_list.count(), 3)
        self.assertEqual(self.window.result_list.selected_file_path(), selected)

    def test_missing_files_are_not_shown_and_leave_the_index(self):
        ghost = str(self.root / "ghost.txt")
        self.engine.add_or_update_document(ghost, "revenue")
        self._search("revenue")
        self.assertEqual(len(self._result_paths()), 2)
        self.assertNotIn(ghost, self._result_paths())

        for _ in range(250):
            if ghost not in self.engine:
                break
            QTest.qWait(20)
        self.assertNotIn(ghost, self.engine)

    def test_slow_drive_does_not_hold_up_the_search(self):
        from smartlex.gui.missing_files import MissingFileFinder

        drive_answers = threading.Event()

        def slow_check(_path):
            drive_answers.wait(10)
            return True

        finder = MissingFileFinder()
        late = []
        finder.found_late.connect(late.extend)
        with mock.patch("smartlex.gui.missing_files.is_missing", side_effect=slow_check):
            started = time.monotonic()
            self.assertEqual(finder.find(["a.txt"]), [])
            self.assertEqual(finder.find(["a.txt"]), [])
            self.assertLess(time.monotonic() - started, 1)
            drive_answers.set()
            finder._thread.join(10)
        QTest.qWait(20)
        self.assertEqual(late, ["a.txt"])

    def test_preview_shows_the_selected_file(self):
        self._search("forecast")
        QTest.qWait(150)
        labels = self._labels(self.window.preview)
        self.assertEqual(labels["PreviewTitle"].text(), "revenue_notes.md")
        self.assertIn("forecast</span>", labels["CardSnippet"].text())

    def test_preview_plays_a_recording_from_the_matched_words(self):
        from smartlex.gui.preview_panel import PreviewPanel

        with mock.patch("smartlex.gui.preview_panel.find_media_player", return_value="vlc"):
            panel = PreviewPanel()
            self.addCleanup(sip.delete, panel)
            played = []
            panel.play_requested.connect(lambda path, start: played.append((path, start)))
            panel.show_result(
                {"path": "/talks/call.mp3", "matched_words": ["budget"]},
                "[00:05] good morning\n[12:41] the budget was approved",
            )
            button = next(b for b in panel.findChildren(QPushButton) if b.text() == "Play from 12:41")
            button.click()
        self.assertEqual(played, [("/talks/call.mp3", 761)])

    def test_recent_searches_are_kept_when_a_result_is_used(self):
        self._search("forecast")
        self.window.clear_search()
        self.assertTrue(self.window.home_page._recent_column.isHidden())

        self._search("forecast")
        with mock.patch("smartlex.gui.main_window.open_file_with_default_app"):
            self.window._open_selected()
        self.window.clear_search()
        self.assertFalse(self.window.home_page._recent_column.isHidden())

        self.window._clear_recent()
        self.assertTrue(self.window.home_page._recent_column.isHidden())

    def test_status_bar_follows_a_sync(self):
        status_bar = self.window.status_bar
        self.assertEqual(status_bar.label.text(), "2 files ready to search")

        status_bar.show_syncing()
        self.assertTrue(status_bar.sync_button.isHidden())
        self.assertEqual(status_bar.progress_bar.maximum(), 0)  # busy animation
        status_bar.show_progress("Indexing contents: 32/128 files (0 unchanged skipped)...")
        self.assertEqual((status_bar.progress_bar.maximum(), status_bar.progress_bar.value()), (128, 32))
        self.assertEqual(status_bar.label.text(), "Reading new files, 32 of 128")

        # A message stays visible while progress continues behind it
        status_bar.show_message("Path copied")
        status_bar.show_progress("Indexing contents: 64/128 files (0 unchanged skipped)...")
        self.assertEqual(status_bar.label.text(), "Path copied")

        self.window._on_indexing_thread_stopped()
        self.assertFalse(status_bar.sync_button.isHidden())

    def test_light_and_dark_restyle_the_window(self):
        from smartlex.gui.theme import DARK, LIGHT, apply_theme, current_theme

        self.addCleanup(apply_theme, "light")
        self._search("forecast")
        self.window._on_appearance_changed("dark")
        self.assertIs(current_theme(), DARK)
        self.assertEqual(self._result_paths(), [str(self.notes_path)])
        self.window._on_appearance_changed("light")
        self.assertIs(current_theme(), LIGHT)

    def test_enter_opens_selected_result_exactly_once(self):
        self._search("forecast")
        with mock.patch("smartlex.gui.main_window.open_file_with_default_app") as open_mock:
            QTest.keyClick(self.window.result_list, Qt.Key_Return)
            self.app.processEvents()
        open_mock.assert_called_once_with(str(self.notes_path))

    def test_reveal_and_copy_path_actions(self):
        self._search("forecast")

        with mock.patch("smartlex.gui.main_window.reveal_in_file_manager") as reveal_mock:
            self.window._reveal_selected_result()
        reveal_mock.assert_called_once_with(str(self.notes_path))

        QApplication.clipboard().clear()
        self.window._copy_selected_result_path()
        self.assertEqual(QApplication.clipboard().text(), str(self.notes_path))

    def test_card_shows_untrusted_names_and_snippets_safely(self):
        from smartlex.gui.search_widgets import ResultCard

        card = ResultCard(
            {
                "path": "/missing/<b>bold_file.txt",
                "snippet": "Tom & Jerry <script>",
                "matched_words": ["tom"],
            }
        )
        labels = self._labels(card)
        self.assertEqual(labels["CardTitle"].text(), "<b>bold_file.txt")
        self.assertEqual(labels["CardTitle"].textFormat(), Qt.PlainText)
        self.assertIn("&lt;script&gt;", labels["CardSnippet"].text())
        self.assertIn("File no longer exists", labels["CardDate"].text())

    def _patch_speech_settings(self, enabled=False, model="small", installed=True):
        """Replaces the saved settings with a dict; returns the dict the window writes to."""
        settings = {"ASR_ENABLED": enabled, "ASR_MODEL": model, "ASR_LANGUAGE": "", "APPEARANCE": "light"}
        # The page was built from the real settings, which may differ.
        self.settings_page = self.window.settings_page
        self.settings_page.speech_toggle.setChecked(enabled)
        self.settings_page._select_quality(model)
        for patcher in (
            mock.patch("smartlex.gui.main_window.load_config", return_value=settings),
            mock.patch("smartlex.gui.settings_page.load_config", return_value=settings),
            mock.patch("smartlex.gui.settings_page.save_user_setting", side_effect=settings.__setitem__),
            mock.patch("smartlex.gui.settings_page.is_asr_installed", return_value=installed),
            mock.patch.object(self.window, "trigger_incremental_sync"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return settings

    def _fake_indexing_thread(self):
        thread = mock.Mock()
        thread.isRunning.return_value = True
        self.window.indexing_thread = thread
        return thread

    def test_closing_hides_at_once_and_finishes_when_work_stops(self):
        thread = self._fake_indexing_thread()
        started = time.monotonic()
        self.window.close()

        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(self.window.isVisible())
        thread.cancel.assert_called_once()
        self.assertTrue(self.window.file_watcher._stop_event.is_set())

        thread.isRunning.return_value = False
        with mock.patch.object(self.window, "close", wraps=self.window.close) as close:
            # The file watcher can take more than a second to stop on Windows.
            deadline = time.monotonic() + 4
            while not close.called and time.monotonic() < deadline:
                QTest.qWait(20)
        close.assert_called()
        self.window.indexing_thread = None

    def test_closing_exits_directly_if_work_cannot_stop_in_time(self):
        self._fake_indexing_thread()
        with (
            mock.patch("smartlex.gui.main_window.SHUTDOWN_WAIT_SECONDS", 0.2),
            mock.patch("smartlex.gui.main_window.os._exit") as force_exit,
        ):
            self.window.close()
            force_exit.assert_not_called()
            QTest.qWait(600)
        force_exit.assert_called_once_with(0)
        self.window.indexing_thread = None

    def test_no_new_background_work_starts_while_closing(self):
        self._fake_indexing_thread()
        self.window.close()
        self.window.indexing_thread.isRunning.return_value = False
        with mock.patch("smartlex.gui.main_window.IndexingThread") as new_thread:
            self.window.trigger_incremental_sync()
        new_thread.assert_not_called()
        self.window.indexing_thread = None

    def test_turning_speech_on_needs_the_user_to_accept_the_download(self):
        from PyQt5.QtWidgets import QMessageBox

        settings = self._patch_speech_settings()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.settings_page.speech_toggle.click()
        self.assertFalse(settings["ASR_ENABLED"])
        self.assertFalse(self.settings_page.speech_toggle.isChecked())
        self.window.trigger_incremental_sync.assert_not_called()

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.settings_page.speech_toggle.click()
        self.assertTrue(settings["ASR_ENABLED"])
        self.window.trigger_incremental_sync.assert_called_once()

    def test_turning_speech_on_explains_a_missing_package(self):
        from PyQt5.QtWidgets import QMessageBox

        settings = self._patch_speech_settings(installed=False)
        with mock.patch.object(QMessageBox, "information") as information:
            self.settings_page.speech_toggle.click()
        self.assertIn("smartlex-search[audio]", information.call_args[0][2])
        self.assertFalse(settings["ASR_ENABLED"])
        self.assertFalse(self.settings_page.speech_toggle.isChecked())

    def test_declining_a_quality_change_keeps_the_current_model(self):
        from PyQt5.QtWidgets import QMessageBox

        settings = self._patch_speech_settings(enabled=True)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.settings_page.quality_buttons["base"].click()
        self.assertEqual(settings["ASR_MODEL"], "small")
        self.assertTrue(self.settings_page.quality_buttons["small"].isChecked())

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.settings_page.quality_buttons["base"].click()
        self.assertEqual(settings["ASR_MODEL"], "base")
        self.window.trigger_incremental_sync.assert_called_once()

    def test_choosing_a_language_syncs_only_when_speech_is_on(self):
        settings = self._patch_speech_settings(enabled=False)
        self.settings_page.language_control.buttons["hi"].click()
        self.assertEqual(settings["ASR_LANGUAGE"], "hi")
        self.window.trigger_incremental_sync.assert_not_called()

        settings["ASR_ENABLED"] = True
        self.settings_page.language_control.buttons["hi"].click()
        self.window.trigger_incremental_sync.assert_not_called()
        self.settings_page.language_control.buttons["en"].click()
        self.assertEqual(settings["ASR_LANGUAGE"], "en")
        self.window.trigger_incremental_sync.assert_called_once()

    def test_removing_data_asks_first_and_then_closes_the_window(self):
        button = self.window.settings_page.remove_button
        with mock.patch("smartlex.gui.main_window.start_removal") as start:
            with mock.patch("smartlex.gui.main_window.ask_to_remove", return_value=None):
                button.click()
            start.assert_not_called()
            self.assertFalse(self.window._closing)

            with mock.patch("smartlex.gui.main_window.ask_to_remove", return_value=False):
                button.click()
            start.assert_called_once_with(False)
            self.assertTrue(self.window._closing)

    def test_data_is_kept_while_a_window_is_open(self):
        from smartlex.gui import data_removal
        from smartlex.gui.single_instance import SingleInstance

        open_window = SingleInstance(self.root)
        self.assertTrue(open_window.is_first())
        settings = {"APPEARANCE": "light", "INDEX_FILE": str(self.root / "test.slex")}
        with mock.patch.object(data_removal, "load_config", return_value=settings), mock.patch.object(
            data_removal, "delete_all"
        ) as delete_all, mock.patch("smartlex.gui.single_instance.CLOSING_WAIT_MS", 50), mock.patch.object(
            data_removal.QMessageBox, "warning"
        ) as warning:
            data_removal.remove_data(with_models=True)
        delete_all.assert_not_called()
        warning.assert_called_once()
        open_window.stop_listening()

    def test_changing_speech_settings_restarts_a_running_sync(self):
        settings = self._patch_speech_settings(enabled=True)
        thread = self._fake_indexing_thread()
        self.settings_page.language_control.buttons["hi"].click()
        self.assertEqual(settings["ASR_LANGUAGE"], "hi")
        thread.cancel.assert_called_once()
        self.window.trigger_incremental_sync.assert_not_called()

        self.window._on_indexing_thread_stopped()
        self.window.trigger_incremental_sync.assert_called_once()
        self.window.indexing_thread = None


if __name__ == "__main__":
    unittest.main()

