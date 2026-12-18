import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# Render Qt widgets without a visible window (works on CI and headless machines)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QLabel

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
        self.drives_patch.stop()
        self.temp_dir.cleanup()

    def _search(self, text):
        self.window.search_input.setText(text)
        self.window.search_timer.stop()  # run synchronously instead of after the debounce
        self.window.perform_search()
        self.app.processEvents()

    def _result_paths(self):
        result_list = self.window.result_list
        return [result_list.item(row).data(Qt.UserRole) for row in range(result_list.count())]

    def _click_pill(self, category_key):
        button = self.window.filter_bar._buttons_by_key[category_key]
        QTest.mouseClick(button, Qt.LeftButton)
        self.app.processEvents()


    def test_results_are_rendered_as_cards_with_highlighted_snippets(self):
        self._search("forecast")

        self.assertEqual(self._result_paths(), [str(self.notes_path)])
        self.assertEqual(self.window.results_label.text(), "Results: 1")

        result_list = self.window.result_list
        card = result_list.itemWidget(result_list.item(0))
        self.assertEqual(card.objectName(), "ResultCard")

        labels = {label.objectName(): label for label in card.findChildren(QLabel)}
        self.assertEqual(labels["CardTitle"].text(), "revenue_notes.md")
        self.assertEqual(labels["CardPath"].text(), str(self.root))
        self.assertIn("forecast</span>", labels["CardSnippet"].text())
        self.assertTrue(labels["CardMeta"].text().startswith("MD Document"))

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
        self.window.search_timer.stop()
        self._click_pill("doc")
        self.assertEqual(self._result_paths(), [str(self.notes_path)])

        # No images indexed: a single, non-openable message row
        self._click_pill("image")
        self.assertEqual(self._result_paths(), [None])
        self.assertEqual(self.window.results_label.text(), "Results: 0")

        # "All" with an empty box clears the list; Escape/Clear resets the pill
        self._click_pill("")
        self.assertEqual(self.window.result_list.count(), 0)
        self._click_pill("video")
        self.window.clear_search()
        self.assertEqual(self.window.filter_bar.current_category(), "")

    def test_progress_bar_follows_indexing_messages(self):
        progress_bar = self.window.index_progress
        self.assertFalse(progress_bar.isVisible())

        progress_bar.setVisible(True)
        self.window._on_indexing_progress("Indexing contents: 32/128 files (0 unchanged skipped)...")
        self.assertEqual((progress_bar.maximum(), progress_bar.value()), (128, 32))
        self.assertEqual(self.window.status_label.text().split(" (")[0], "Indexing contents: 32/128 files")

        self.window._on_indexing_progress("Saving compressed binary index to disk...")
        self.assertEqual(progress_bar.maximum(), 0)  # busy animation

        self.window._on_indexing_thread_stopped()
        self.assertFalse(progress_bar.isVisible())
        self.assertTrue(self.window.sync_button.isEnabled())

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
        labels = {label.objectName(): label for label in card.findChildren(QLabel)}
        self.assertEqual(labels["CardTitle"].text(), "<b>bold_file.txt")
        self.assertEqual(labels["CardTitle"].textFormat(), Qt.PlainText)
        self.assertIn("&lt;script&gt;", labels["CardSnippet"].text())
        self.assertIn("File no longer exists", labels["CardMeta"].text())

    def _patch_speech_settings(self, enabled=False, model="small", installed=True):
        """Replaces the saved settings with a dict; returns the dict the window writes to."""
        settings = {"ASR_ENABLED": enabled, "ASR_MODEL": model}
        for patcher in (
            mock.patch("smartlex.gui.main_window.load_config", return_value=settings),
            mock.patch("smartlex.gui.main_window.save_user_setting", side_effect=settings.__setitem__),
            mock.patch("smartlex.gui.main_window.is_asr_installed", return_value=installed),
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
            QTest.qWait(500)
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
            self.window.speech_action.trigger()
        self.assertFalse(settings["ASR_ENABLED"])
        self.assertFalse(self.window.speech_action.isChecked())
        self.window.trigger_incremental_sync.assert_not_called()

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.window.speech_action.trigger()
        self.assertTrue(settings["ASR_ENABLED"])
        self.window.trigger_incremental_sync.assert_called_once()

    def test_turning_speech_on_explains_a_missing_package(self):
        from PyQt5.QtWidgets import QMessageBox

        settings = self._patch_speech_settings(installed=False)
        with mock.patch.object(QMessageBox, "information") as information:
            self.window.speech_action.trigger()
        self.assertIn("smartlex-search[audio]", information.call_args[0][2])
        self.assertFalse(settings["ASR_ENABLED"])
        self.assertFalse(self.window.speech_action.isChecked())

    def test_declining_a_quality_change_keeps_the_current_model(self):
        from PyQt5.QtWidgets import QMessageBox

        settings = self._patch_speech_settings(enabled=True)
        self.window.quality_actions["small"].setChecked(True)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.window.quality_actions["base"].trigger()
        self.assertEqual(settings["ASR_MODEL"], "small")
        self.assertTrue(self.window.quality_actions["small"].isChecked())

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.window.quality_actions["base"].trigger()
        self.assertEqual(settings["ASR_MODEL"], "base")
        self.window.trigger_incremental_sync.assert_called_once()


if __name__ == "__main__":
    unittest.main()

