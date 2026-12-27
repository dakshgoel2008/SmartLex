import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

# Render Qt widgets without a visible window (works on CI and headless machines)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt5 import sip
    from PyQt5.QtCore import QEvent, Qt, QTimer
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QLabel, QMenu, QMessageBox, QPushButton

    PYQT5_AVAILABLE = True
except ImportError:
    PYQT5_AVAILABLE = False


@unittest.skipUnless(PYQT5_AVAILABLE, "PyQt5 is not installed")
class TestRemovalLaunch(unittest.TestCase):
    def test_removal_is_a_normal_child_with_its_output_in_a_temporary_log(self):
        from smartlex.gui import data_removal

        hangup = getattr(signal, "SIGHUP", None)
        before = signal.getsignal(hangup) if hangup is not None else None
        for with_models in (True, False):
            with mock.patch.object(data_removal.subprocess, "Popen") as popen:
                data_removal.start_removal(with_models)
            (command,), options = popen.call_args
            log = Path(options["stdout"].name)
            self.addCleanup(log.unlink, missing_ok=True)
            self.assertEqual(command[-1], data_removal.REMOVE_DATA if with_models else data_removal.KEEP_MODELS)
            self.assertNotIn("start_new_session", options)
            self.assertEqual((options["stdin"], options["stderr"]), (subprocess.DEVNULL, subprocess.STDOUT))
            self.assertEqual(log.parent, Path(tempfile.gettempdir()))
            self.assertTrue(log.name.startswith("smartlex-removal-"))
        if hangup is not None:
            self.assertEqual(signal.getsignal(hangup), before)

    @unittest.skipIf(sys.platform == "win32", "needs a terminal of its own, which Windows does not have")
    def test_removal_finishes_when_the_terminal_that_started_smartlex_closes(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "removed"
            # SmartLex runs as the only program of a terminal, starts the removal and closes at once.
            script = (
                "import os, pty, sys\n"
                "from smartlex.gui.data_removal import _start_outliving_this_window\n"
                "pid, fd = pty.fork()\n"
                "if pid == 0:\n"
                f"    _start_outliving_this_window([sys.executable, '-c', \"import time; time.sleep(1); open({str(marker)!r}, 'w')\"], dict(os.environ))\n"
                "    os._exit(0)\n"
                "try:\n"
                "    while os.read(fd, 1024): pass\n"
                "except OSError:\n"
                "    pass\n"
                "os.waitpid(pid, 0)\n"
            )
            # The removal writes its log to the temporary folder; this one is removed after the test.
            subprocess.run([sys.executable, "-c", script], timeout=30, check=True, env={**os.environ, "TMPDIR": folder})
            for _ in range(50):
                if marker.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(marker.exists())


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

    def index_recording(self) -> Path:
        """Adds a recording in which "forecast" is said at 00:42."""
        from smartlex.core.media_extractors import register_asr_backend
        from smartlex.core.processor import process_files_parallel

        recording = self.root / "forecast_call.wav"
        with wave.open(str(recording), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x00\x00" * 16000)
        register_asr_backend(lambda path: "[00:05] hello everyone\n[00:42] the forecast looks strong")
        self.addCleanup(register_asr_backend, None)
        process_files_parallel([str(recording)], engine=self.engine)
        return recording

    def test_double_click_and_enter_play_a_recording_from_the_matched_words(self):
        recording = self.index_recording()
        self._search("forecast")
        result_list = self.window.result_list
        row = result_list.row_of(str(recording))
        player = "/usr/bin/vlc"
        with mock.patch("smartlex.gui.preview_panel.find_media_player", return_value=player), mock.patch(
            "smartlex.gui.main_window.find_media_player", return_value=player
        ), mock.patch("smartlex.gui.main_window.play_from_time") as play, mock.patch(
            "smartlex.gui.main_window.open_file_with_default_app"
        ) as open_mock:
            # Enter at once, before the preview shows the newly selected recording.
            result_list.setCurrentRow(row)
            QTest.keyClick(result_list, Qt.Key_Return)
            result_list.itemDoubleClicked.emit(result_list.item(row))
        self.assertEqual(play.call_args_list, [mock.call(player, str(recording), 42)] * 2)
        open_mock.assert_not_called()

    def test_card_preview_and_enter_agree_on_the_moment_to_play(self):
        song = self.root / "harbour_song.mp3"
        song.write_bytes(b"\x00" * 64)
        self.engine.add_or_update_document(
            str(song),
            "Title: Harbour Song\n[00:12] we sail at dawn\n[01:05] the harbour lights are calling\n[01:40] the harbour",
        )
        player = "/usr/bin/vlc"
        with mock.patch("smartlex.gui.preview_panel.find_media_player", return_value=player), mock.patch(
            "smartlex.gui.main_window.find_media_player", return_value=player
        ), mock.patch("smartlex.gui.main_window.play_from_time") as play, mock.patch(
            "smartlex.gui.main_window.open_file_with_default_app"
        ) as open_mock:
            for query in ("harbour lights", "harbour"):
                self._search(query)
                result_list = self.window.result_list
                row = result_list.row_of(str(song))
                result_list.setCurrentRow(row)
                card = result_list.itemWidget(result_list.item(row))
                times = [label.text() for label in card.findChildren(QLabel) if label.text() in ("01:05", "01:40")]
                self.window._update_preview()
                buttons = [button.text() for button in self.window.preview.findChildren(QPushButton)]
                QTest.keyClick(result_list, Qt.Key_Return)
                if query == "harbour lights":
                    self.assertEqual(times, ["01:05"])
                    self.assertIn("Play from 01:05", buttons)
                    self.assertEqual(self.window.status_bar.label.text(), "Playing harbour_song.mp3 from 01:05")
                else:
                    # Found by its title, a song has no moment to play from and opens at its start.
                    self.assertEqual(times, [])
                    self.assertIn("Open", buttons)
        self.assertEqual(play.call_args_list, [mock.call(player, str(song), 65)])
        open_mock.assert_called_once_with(str(song))

    def test_preview_says_how_to_play_from_the_words_without_a_player(self):
        from smartlex.gui.preview_panel import PreviewPanel

        with mock.patch("smartlex.gui.preview_panel.find_media_player", return_value=None):
            panel = PreviewPanel()
            self.addCleanup(sip.delete, panel)
            panel.show_result(
                {"path": "/talks/call.mp4", "matched_words": ["budget"]},
                "[00:05] good morning\n[12:41] the budget was approved",
            )
            labels = [label.text() for label in panel.findChildren(QLabel)]
            buttons = [button.text() for button in panel.findChildren(QPushButton)]
        self.assertIn("To play from 12:41, install VLC or mpv.", labels)
        self.assertIn("Open", buttons)
        self.assertNotIn("12:41", buttons)

    def test_recording_opens_in_its_own_app_without_a_player(self):
        recording = self.index_recording()
        self._search("forecast")
        with mock.patch("smartlex.gui.preview_panel.find_media_player", return_value=None), mock.patch(
            "smartlex.gui.main_window.open_file_with_default_app"
        ) as open_mock:
            self.window.result_list.setCurrentRow(self.window.result_list.row_of(str(recording)))
            QTest.keyClick(self.window.result_list, Qt.Key_Return)
        open_mock.assert_called_once_with(str(recording))

    def test_window_opens_no_larger_than_the_screen(self):
        from PyQt5.QtCore import QRect

        for usable, expected in (((1366, 728), (1200, 655)), ((1920, 1040), (1200, 780))):
            screen = mock.Mock()
            screen.availableGeometry.return_value = QRect(0, 0, *usable)
            self.window.resize(1200, 780)
            with mock.patch.object(self.window, "screen", return_value=screen):
                self.window.fit_to_screen()
            self.assertEqual((self.window.width(), self.window.height()), expected)

    def test_logo_and_settings_button_stay_put_when_results_appear(self):
        header = self.window.header

        def places():
            self.app.processEvents()
            return [header._brand.geometry(), header.settings_button.geometry()]

        home = places()
        self._search("forecast")
        self.assertEqual(places(), home)
        self._search("nothing matches this zzqx")
        self.assertEqual(places(), home)
        self.window.clear_search()
        self.assertEqual(places(), home)

    def close_menu_or_dialog_when_open(self):
        def close():
            popup = QApplication.activePopupWidget() or QApplication.activeModalWidget()
            if popup is None:
                QTimer.singleShot(20, close)
            else:
                popup.close()

        QTimer.singleShot(20, close)

    def test_closed_menus_do_not_stay_in_memory(self):
        self._search("forecast")
        rect = self.window.result_list.visualItemRect(self.window.result_list.item(0))
        for _ in range(3):
            self.close_menu_or_dialog_when_open()
            self.window._show_result_context_menu(rect.center())
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.assertEqual(self.window.findChildren(QMenu), [])

    # Showing a message box makes Qt 5 on Windows ask for its native window, which the offscreen
    # platform of these tests does not have. Real windows have one.
    @unittest.skipIf(sys.platform == "win32", "Qt 5 cannot show a message box on the offscreen platform of Windows")
    def test_closed_removal_questions_do_not_stay_in_memory(self):
        from smartlex.gui import data_removal

        for _ in range(3):
            self.close_menu_or_dialog_when_open()
            self.assertIsNone(data_removal.ask_to_remove(self.window))
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.assertEqual(self.window.findChildren(QMessageBox), [])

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

