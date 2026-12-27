import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from smartlex.core.native_engine import NativeIndex
from smartlex.gui import file_actions
from smartlex.core.snippets import make_snippet
from smartlex.gui.file_actions import build_open_command, build_reveal_command
from smartlex.gui.preview_text import document_passages, transcript_passages
from smartlex.gui.result_formatting import (
    CATEGORY_EXTENSIONS,
    FILTER_CATEGORIES,
    build_search_query,
    clean_snippet,
    describe_file,
    describe_progress,
    find_playback_start,
    format_file_size,
    get_file_category,
    highlight_snippet_html,
    parse_indexing_progress,
    short_folder,
    split_place,
)


class TestPhase4GuiHelpers(unittest.TestCase):
    """Qt-free search window logic: filter pills, snippet highlighting, details and progress."""


    def test_build_search_query_combines_text_and_pill(self):
        self.assertEqual(build_search_query("invoice 2024", ""), "invoice 2024")
        self.assertEqual(build_search_query("  invoice 2024  ", "doc"), "invoice 2024 type:doc")
        self.assertEqual(build_search_query("", "image"), "type:image")
        self.assertEqual(build_search_query("   ", ""), "")

    def test_users_own_type_filter_wins_over_pill(self):
        # The C++ engine UNIONs multiple ext:/type: filters, so the pill must not be appended
        self.assertEqual(build_search_query("logo ext:svg", "image"), "logo ext:svg")
        self.assertEqual(build_search_query("TYPE:audio interview", "video"), "TYPE:audio interview")
        # An exclusion like "-ext:pdf" or a bare "ext:" is NOT a filter, so the pill still applies
        self.assertEqual(build_search_query("report -ext:pdf", "doc"), "report -ext:pdf type:doc")
        self.assertEqual(build_search_query("ext:", "doc"), "ext: type:doc")

    def test_every_pill_except_all_has_a_category(self):
        self.assertEqual(FILTER_CATEGORIES[0].key, "")
        for category in FILTER_CATEGORIES[1:]:
            self.assertIn(category.key, CATEGORY_EXTENSIONS)

    def test_python_categories_match_cpp_type_filters(self):
        """Indexes one virtual file per extension and checks `type:<key>` in C++ returns exactly that set."""
        index = NativeIndex()
        all_extensions = set().union(*CATEGORY_EXTENSIONS.values()) | {".srt", ".unknownext"}
        for extension in sorted(all_extensions):
            index.add_document(f"/virtual/sample{extension}", "content")

        for category_key, expected_extensions in CATEGORY_EXTENSIONS.items():
            paths = index.search_paths(f"type:{category_key}", 1000)
            found_extensions = {Path(p).suffix for p in paths}
            self.assertEqual(found_extensions, expected_extensions, f"type:{category_key}")

        self.assertEqual(get_file_category("/x/Report.PDF"), "doc")
        self.assertEqual(get_file_category("/x/subtitles.srt"), "")


    def test_highlight_wraps_matched_words_case_insensitively(self):
        html_text = highlight_snippet_html("Total due for Invoice 2024", ["invoice", "2024"])
        highlighted = re.findall(r"<span[^>]*>(.*?)</span>", html_text)
        self.assertEqual(highlighted, ["Invoice", "2024"])

    def test_highlight_marks_whole_words_and_their_other_forms(self):
        text = "He runs, ran and was running; rerunning. Art starts at the artist's art"
        html_text = highlight_snippet_html(text, ["running", "art"])
        highlighted = re.findall(r"<span[^>]*>(.*?)</span>", html_text)
        self.assertEqual(highlighted, ["runs", "running", "Art", "art"])

    def test_highlight_splits_words_like_the_search(self):
        def highlighted(text, words):
            return re.findall(r"<span[^>]*>(.*?)</span>", highlight_snippet_html(text, words))

        self.assertEqual(highlighted("über alles, ber", ["ber"]), ["ber"])
        self.assertEqual(highlighted("नमस्ते दुनिया", ["दुनिया"]), ["दुनिया"])
        self.assertEqual(highlighted("an exam\u00adple", ["example"]), ["exam\u00adple"])
        self.assertEqual(highlighted("İstanbul", ["istanbul"]), ["İstanbul"])

    def test_long_words_wrap_and_stay_highlighted(self):
        word = "supercalifragilisticexpialidociously"
        link = "https://example.com/" + "a" * 70
        html_text = highlight_snippet_html(clean_snippet(f"see {link} and {word}"), [word])
        highlighted = re.findall(r"<span[^>]*>(.*?)</span>", html_text)
        self.assertEqual([text.replace("\u200b", "") for text in highlighted], [word])
        self.assertIn("https://example.com/aaaaaaaaaa\u200b", html_text)
        self.assertTrue(all(len(run) <= 30 for run in re.split(r"[\s\u200b]|<[^>]*>", html_text)))

    def test_highlight_escapes_html_and_never_matches_inside_entities(self):
        html_text = highlight_snippet_html("<script>alert(1)</script> Tom & Jerry", ["amp", "tom"])
        self.assertNotIn("<script>", html_text)
        self.assertIn("&lt;script&gt;", html_text)
        self.assertIn("&amp;", html_text)
        highlighted = re.findall(r"<span[^>]*>(.*?)</span>", html_text)
        self.assertEqual(highlighted, ["Tom"])

    def test_highlight_without_words_or_text(self):
        self.assertEqual(highlight_snippet_html("", ["x"]), "")
        self.assertEqual(highlight_snippet_html("a < b", []), "a &lt; b")


    def test_format_file_size(self):
        self.assertEqual(format_file_size(0), "0 B")
        self.assertEqual(format_file_size(1023), "1023 B")
        self.assertEqual(format_file_size(1024), "1.0 KB")
        self.assertEqual(format_file_size(1536), "1.5 KB")
        self.assertEqual(format_file_size(1024 * 1024), "1.0 MB")
        self.assertEqual(format_file_size(5 * 1024**3), "5.0 GB")

    def test_describe_existing_and_missing_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            file_path = os.path.join(temp_dir, "budget_2026.xlsx")
            Path(file_path).write_bytes(b"x" * 2048)

            details = describe_file(file_path)
            self.assertTrue(details.exists)
            self.assertEqual(details.name, "budget_2026.xlsx")
            self.assertEqual(details.folder, temp_dir)
            self.assertEqual(details.type_name, "XLSX Spreadsheet")
            self.assertEqual(details.size_text, "2.0 KB")
            self.assertRegex(details.modified_text, r"^\d{2} \w{3} \d{4}, \d{2}:\d{2}$")

        missing = describe_file("/definitely/missing/README")
        self.assertFalse(missing.exists)
        self.assertEqual(missing.type_name, "File")
        self.assertEqual(missing.size_text, "")


    def test_parse_indexing_progress(self):
        self.assertEqual(
            parse_indexing_progress("Indexing contents: 64/250 files (12 unchanged skipped)..."),
            (64, 250),
        )
        self.assertEqual(parse_indexing_progress("Indexing contents: 300/250 files"), (250, 250))
        self.assertEqual(parse_indexing_progress("Transcribing audio: 3/12 files..."), (3, 12))
        self.assertIsNone(parse_indexing_progress("Indexing contents: 0/0 files"))
        self.assertIsNone(parse_indexing_progress("Looking for files in /home..."))
        self.assertIsNone(parse_indexing_progress("Saving..."))

    def test_progress_messages_are_reworded(self):
        self.assertEqual(
            describe_progress("Transcribing audio: 3/13 files (lecture.mp4 40%)..."), "Listening to recordings, 3 of 13"
        )
        self.assertEqual(describe_progress("Saving..."), "Saving")

    def test_folders_in_the_home_folder_are_shortened(self):
        self.assertEqual(short_folder(str(Path.home() / "Music" / "Live")), str(Path("Music/Live")))
        self.assertEqual(short_folder(str(Path.home())), "Home folder")
        self.assertEqual(short_folder("/elsewhere/files"), "/elsewhere/files")

    def test_snippets_lose_technical_notes(self):
        self.assertEqual(split_place("[Page 3] ...some words"), ("Page 3", "...some words"))
        self.assertEqual(split_place("plain words"), ("", "plain words"))
        self.assertEqual(clean_snippet("[Audio WAV 11025Hz 1ch [00:24]] [00:04] hello", True), "hello")
        self.assertEqual(clean_snippet("...[00:49] lorem [00:50] ipsum", True), "...lorem ipsum")
        # In code "[10:20]" is not a time
        self.assertEqual(clean_snippet("rows[10:20]"), "rows[10:20]")

    def test_transcript_preview_centres_on_the_best_line(self):
        text = "\n".join(f"[00:{i:02d}] line {i}" for i in range(30)) + "\n[01:02:03] the final budget"
        passages = transcript_passages(text, ["final", "budget"])
        self.assertEqual([p.text for p in passages], ["line 28", "line 29", "the final budget"])
        self.assertEqual((passages[-1].place, passages[-1].start_seconds), ("1:02:03", 3723))
        self.assertEqual([p.is_match for p in passages], [False, False, True])
        self.assertEqual(transcript_passages("no timestamps", ["no"]), [])

    def test_transcript_preview_marks_only_lines_with_the_whole_word(self):
        passages = transcript_passages("[00:01] the person\n[00:02] so true", ["so"])
        self.assertEqual([(p.text, p.is_match) for p in passages], [("the person", False), ("so true", True)])

    def test_document_preview_prefers_passages_with_more_words(self):
        filler = "filler " * 100
        text = f"[Page 1] budget {filler}[Page 2] the final budget {filler}"
        passages = document_passages(text, ["final", "budget"])
        self.assertEqual([p.place for p in passages], ["Page 1", "Page 2"])
        self.assertIn("the final budget", passages[1].text)
        self.assertNotIn("[Page", passages[1].text)
        # Without matched words the preview is the beginning of the file
        self.assertTrue(document_passages(text, [])[0].text.startswith("budget filler"))
        self.assertEqual(document_passages("", ["budget"]), [])

    def test_document_preview_counts_whole_words_only(self):
        filler = "filler " * 100
        text = f"[Page 1] the start of the artistry {filler}[Page 2] modern art"
        passages = document_passages(text, ["art"])
        self.assertEqual([p.place for p in passages], ["Page 2"])

    def test_started_programs_are_normal_children_with_their_output_in_a_log(self):
        actions = [
            lambda: file_actions.play_from_time("/usr/bin/vlc", "/music/song.mp3", 31),
            lambda: file_actions.reveal_in_file_manager("/music/song.mp3"),
        ]
        if sys.platform != "win32":
            actions.append(lambda: file_actions.open_file_with_default_app("/music/song.mp3"))
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(file_actions, "get_log_dir", return_value=Path(folder)):
            for action in actions:
                with mock.patch.object(file_actions.subprocess, "Popen") as popen:
                    action()
                options = popen.call_args.kwargs
                self.assertNotIn("start_new_session", options)
                self.assertEqual(options["stdin"], subprocess.DEVNULL)
                self.assertEqual(options["stderr"], subprocess.STDOUT)
                self.assertEqual(Path(options["stdout"].name), Path(folder) / file_actions.PROGRAMS_LOG)
                self.assertTrue(options["stdout"].closed)

    @unittest.skipIf(sys.platform == "win32", "uses a shell script as the player")
    def test_a_recording_played_replaces_the_one_playing(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            file_actions, "get_log_dir", return_value=Path(folder)
        ), mock.patch.object(file_actions, "_player", None):
            player = Path(folder) / "vlc"
            player.write_text("#!/bin/sh\nexec sleep 30\n")
            player.chmod(0o755)
            file_actions.play_from_time(str(player), "/music/song.mp3", 31)
            first = file_actions._player
            file_actions.play_from_time(str(player), "/music/song.mp3", 95)
            second = file_actions._player
            try:
                self.assertIsNotNone(first.wait(5))
                self.assertIsNone(second.poll())
            finally:
                second.kill()
                second.wait()

    def test_players_are_found_where_they_are_installed_outside_the_path(self):
        with mock.patch.dict(os.environ, {"ProgramFiles": "C:\\Program Files", "ProgramFiles(x86)": "C:\\Program Files (x86)"}):
            self.assertIn("C:\\Program Files\\VideoLAN\\VLC\\vlc.exe", file_actions._installed_players("win32"))
        self.assertIn("/Applications/VLC.app/Contents/MacOS/VLC", file_actions._installed_players("darwin"))
        self.assertIn("/var/lib/flatpak/exports/bin/org.videolan.VLC", file_actions._installed_players("linux"))

        installed = "/opt/players/vlc"
        with mock.patch.object(file_actions.shutil, "which", return_value=None), mock.patch.object(
            file_actions, "_installed_players", return_value=["/missing/mpv", installed]
        ), mock.patch.object(file_actions.os.path, "isfile", side_effect=lambda path: path == installed):
            self.assertEqual(file_actions.find_media_player(), installed)
            file_actions._installed_players.return_value = ["/missing/mpv"]
            self.assertIsNone(file_actions.find_media_player())

    def test_words_said_across_two_lines_play_from_the_first_line_everywhere(self):
        text = "Title: Budget Talk\n[00:10] we discussed the quarterly\n[00:14] budget then\n[00:20] budget again"
        words = ["quarterly", "budget"]
        self.assertEqual(find_playback_start(make_snippet(text, words, has_timestamps=True), words), 10)
        self.assertEqual([passage.start_seconds for passage in transcript_passages(text, words) if passage.is_start], [10])

    def test_words_found_only_in_the_tags_have_no_moment_to_play_from(self):
        text = "Title: Harbour Song\n[00:12] we sail at dawn\n[01:05] the harbour lights"
        self.assertIsNone(find_playback_start(make_snippet(text, ["harbour"], has_timestamps=True), ["harbour"]))
        passages = transcript_passages(text, ["harbour"])
        self.assertEqual([passage.start_seconds for passage in passages if passage.is_start], [])
        self.assertEqual([passage.start_seconds for passage in passages if passage.is_match], [65])

    def test_programs_log_starts_again_when_full_and_programs_start_without_it(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / file_actions.PROGRAMS_LOG
            log.write_bytes(b"x" * (file_actions.MAX_PROGRAMS_LOG_BYTES + 1))
            with mock.patch.object(file_actions, "get_log_dir", return_value=Path(folder)):
                file_actions._open_programs_log().close()
            self.assertEqual(log.stat().st_size, 0)
        with mock.patch.object(file_actions, "get_log_dir", side_effect=PermissionError("read-only")), mock.patch.object(
            file_actions.subprocess, "Popen"
        ) as popen:
            file_actions.play_from_time("/usr/bin/vlc", "/music/song.mp3", 31)
        self.assertIsNone(popen.call_args.kwargs["stdout"])

    @unittest.skipIf(sys.platform == "win32", "needs a shell script as the player")
    def test_a_player_left_open_does_not_keep_the_terminal_busy(self):
        with tempfile.TemporaryDirectory() as folder:
            player = Path(folder) / "player"
            player.write_text("#!/bin/sh\necho player output\nsleep 5\n", encoding="utf-8")
            player.chmod(0o755)
            smartlex = f"from smartlex.gui.file_actions import play_from_time; play_from_time({str(player)!r}, 'a.mp3', 3)"
            started = time.monotonic()
            # Like a terminal: its output ends only when no program writes to it any more.
            output = subprocess.run(
                [sys.executable, "-c", smartlex], capture_output=True, text=True, timeout=30,
                cwd=folder, env={**os.environ, "HOME": folder},
            )
            self.assertLess(time.monotonic() - started, 4)
            self.assertNotIn("player output", output.stdout + output.stderr)
            log = Path(folder) / ".smartlex" / "logs" / file_actions.PROGRAMS_LOG
            for _ in range(50):
                if log.exists() and "player output" in log.read_text(encoding="utf-8"):
                    break
                time.sleep(0.1)
            self.assertIn("player output", log.read_text(encoding="utf-8"))

    def test_open_and_reveal_commands_per_platform(self):
        path = "/home/user/My Docs/report.pdf"
        self.assertEqual(build_open_command(path, "linux"), ["xdg-open", path])
        self.assertEqual(build_open_command(path, "darwin"), ["open", path])
        self.assertEqual(build_reveal_command(path, "linux"), ["xdg-open", "/home/user/My Docs"])
        self.assertEqual(build_reveal_command(path, "darwin"), ["open", "-R", path])
        windows_command = build_reveal_command(path, "win32")
        self.assertEqual(windows_command[:2], ["explorer", "/select,"])
        self.assertEqual(
            build_reveal_command("C:/Users/me/My Docs/report.pdf", "win32"),
            ["explorer", "/select,", "C:\\Users\\me\\My Docs\\report.pdf"],
        )


if __name__ == "__main__":
    unittest.main()

