"""Snippets: the searched words are found the way the index splits words, and each snippet
shows the place with the most of them."""

import os
import random
import tempfile
import unittest
from pathlib import Path

from smartlex.core.native_engine import SmartLexEngine, tokenize_keywords
from smartlex.core.snippets import find_matches, make_snippet
from smartlex.gui.result_formatting import find_playback_start

FILLER = "lorem ipsum dolor sit amet " * 20


class TestFindingWords(unittest.TestCase):
    def test_words_are_split_exactly_like_the_index(self):
        random.seed(5)
        pieces = ["run", "runs", "running", "Classes", "class", "İstanbul", "café", "नमस्ते", "ДОМ", "mp4",
                  "ex\u00adample", " ", ", ", "-", "\n", "\u200b", "\u200d", "😀"]
        for _ in range(2000):
            text = "".join(random.choice(pieces) for _ in range(random.randint(0, 25)))
            tokens = tokenize_keywords(text, include_stopwords=True)
            matches = find_matches(text, tokens, max_per_word=0)
            self.assertEqual([tokens[match.word] for match in matches], tokens, text)
            self.assertEqual([match.position for match in matches], list(range(len(tokens))))
            for match, token in zip(matches, tokens):
                self.assertEqual(tokenize_keywords(text[match.start : match.end], include_stopwords=True), [token])

    def test_other_forms_match_but_longer_words_do_not(self):
        text = "He runs, ran and was running; rerunning, RUN!"
        found = [(text[match.start : match.end], match.exact) for match in find_matches(text, ["running"])]
        self.assertEqual(found, [("runs", False), ("running", True), ("RUN", False)])
        self.assertEqual(len(find_matches("nationalizations", ["nationalize"])), 1)

    def test_each_word_is_kept_at_most_max_per_word_times(self):
        matches = find_matches("the the the budget the budget", ["the", "budget"], max_per_word=2)
        self.assertEqual([(match.word, match.position) for match in matches], [(0, 0), (0, 1), (1, 3), (1, 5)])

    def test_odd_text_and_words(self):
        self.assertEqual(find_matches("", ["x"]), [])
        self.assertEqual(find_matches("x", []), [])
        self.assertEqual(find_matches("x", ["", "--"]), [])
        text = "bad \ud800 budget\x00budget"
        self.assertEqual([text[match.start : match.end] for match in find_matches(text, ["budget"])], ["budget"] * 2)


class TestSnippets(unittest.TestCase):
    def test_snippet_is_at_the_word_not_inside_another_word(self):
        snippet = make_snippet(f"The start of it. {FILLER} modern art museum. {FILLER}", ["art"])
        self.assertIn("modern art museum", snippet)
        self.assertNotIn("start", snippet)

    def test_snippet_shows_the_place_with_the_most_words_side_by_side(self):
        text = f"final report {FILLER} budget {FILLER} the final budget was set {FILLER}"
        self.assertIn("the final budget was set", make_snippet(text, ["final", "budget"]))

    def test_words_far_apart_in_one_snippet_are_both_shown(self):
        snippet = make_snippet(f"{FILLER} alpha {'lorem ' * 22}omega {FILLER}", ["alpha", "omega"])
        self.assertIn("alpha", snippet)
        self.assertIn("omega", snippet)

    def test_the_searched_form_comes_first_but_other_forms_are_found(self):
        self.assertIn("running late", make_snippet(f"{FILLER} he runs fast {FILLER} running late", ["running"]))
        self.assertIn("he runs fast", make_snippet(f"{FILLER} he runs fast {FILLER}", ["running"]))

    def test_snippet_starts_with_its_page_and_never_with_half_a_marker(self):
        text = f"[Page 1] intro {FILLER}\n[Page 2] {FILLER} the budget plan {FILLER}"
        self.assertTrue(make_snippet(text, ["budget"]).startswith("[Page 2] ..."))
        text = "intro " * 40 + "[Page 4] " + "v " * 24 + "budget" + " tail" * 60
        snippet = make_snippet(text, ["budget"])
        self.assertTrue(snippet.startswith("[Page 4] ...v v"), snippet)
        self.assertEqual(snippet.count("4]"), 1)

    def test_times_in_other_files_are_not_places(self):
        snippet = make_snippet(f"rows[10:20] {FILLER} budget here", ["budget"])
        self.assertTrue(snippet.startswith("...") and snippet.endswith("budget here"), snippet)

    def test_transcript_snippet_plays_from_the_spoken_word(self):
        lines = ["Title: Talk", "[00:18] intro words"]
        lines += [f"[00:{second:02d}] {FILLER[:60]}" for second in range(20, 50)] + ["[01:00] I was 18 then"]
        snippet = make_snippet("\n".join(lines), ["18"], has_timestamps=True)
        self.assertTrue(snippet.endswith("I was 18 then"), snippet)
        self.assertEqual(find_playback_start(snippet, ["18"]), 60)

    def test_snippet_inside_a_long_line_starts_with_its_time(self):
        snippet = make_snippet(f"[00:00] hello\n[00:05] {FILLER} budget {FILLER}", ["budget"], has_timestamps=True)
        self.assertTrue(snippet.startswith("[00:05] ..."), snippet)
        self.assertEqual(find_playback_start(snippet, ["budget"]), 5)

    def test_snippet_never_starts_inside_a_note_about_the_file(self):
        recording = (
            "[Audio WAV 16000Hz 1ch [01:30]]\n[00:05] hello everyone and welcome to the call\n"
            "[00:31] the quarterly budget was approved yesterday\n[01:02] thanks, see you next week"
        )
        snippet = make_snippet(recording, ["budget"], has_timestamps=True)
        self.assertTrue(snippet.startswith("[00:31] the quarterly budget"), snippet)
        for cut in range(1, 25):
            picture = "[Image PNG 900x300] " + "word " * cut + "budget"
            snippet = make_snippet(picture, ["budget"], length=4 * cut + 12)
            self.assertNotIn("300]", snippet.replace("[Image PNG 900x300]", ""), snippet)

    def test_spaces_ellipses_and_length(self):
        snippet = make_snippet("  \n\n budget\tat   the\nstart " + FILLER, ["budget"])
        self.assertTrue(snippet.startswith("budget at the start lorem"), snippet)
        self.assertTrue(snippet.endswith("..."))
        self.assertLessEqual(len(snippet), 163)
        self.assertNotIn("  ", snippet)
        self.assertEqual(make_snippet("short budget note", ["budget"]), "short budget note")

    def test_without_matches_the_snippet_is_the_beginning(self):
        snippet = make_snippet("\n\n  " + FILLER, ["zebra"])
        self.assertTrue(snippet.startswith("lorem ipsum") and snippet.endswith("..."), snippet)
        self.assertLessEqual(len(snippet), 163)
        self.assertEqual(make_snippet("", ["x"]), "")
        self.assertEqual(make_snippet(" \n ", ["x"]), "")

    def test_a_word_longer_than_the_snippet(self):
        word = "a" * 300
        self.assertEqual(make_snippet(f"x {word} tail words", [word]), "..." + "a" * 160 + "...")


class TestSnippetsFromTheCatalog(unittest.TestCase):
    def test_recordings_and_code_files(self):
        with tempfile.TemporaryDirectory() as folder:
            engine = SmartLexEngine(os.path.join(folder, "index.slex"), os.path.join(folder, "catalog.db"))
            lines = ["[00:18] intro words"] + [f"[00:{second:02d}] {FILLER[:60]}" for second in range(20, 50)]
            engine.add_or_update_document(os.path.join(folder, "talk.mp3"), "\n".join(lines + ["[01:00] I was 18 then"]))
            engine.add_or_update_document(os.path.join(folder, "rows.py"), f"rows[10:20] {FILLER} the 18 rows")

            results = {Path(result["path"]).name: result for result in engine.search_detailed("18")}
            talk = results["talk.mp3"]
            self.assertEqual(find_playback_start(talk["snippet"], talk["matched_words"]), 60)
            self.assertTrue(results["rows.py"]["snippet"].startswith("..."), results["rows.py"]["snippet"])


class TestWordsAddedByReaders(unittest.TestCase):
    """Labels and markers that readers add to a file's text are shown, but never found by a search."""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.folder = temp_dir.name
        self.engine = SmartLexEngine(os.path.join(self.folder, "index.slex"), os.path.join(self.folder, "catalog.db"))
        texts = {
            "report.pdf": "[Page 1] the quarterly\n[Page 2] budget was approved",
            "book.xlsx": "[Sheet: Q4 Plans] revenue | 12",
            "photo.png": "[Image PNG 1280x720]\nCanon",
            "song.mp3": "Title: Harbour Song\nAlbum: Tides\nLyrics: we sail at dawn\n[00:12] the title was sung",
            "talk.wav": "[Audio WAV 16000Hz 1ch [00:01]]\n[00:00] budget talk",
            "notes.txt": "[Page 4] of the album notes",
        }
        for name, text in texts.items():
            self.engine.add_or_update_document(self.path(name), text, mtime_ns=1, file_size=1)

    def path(self, name: str) -> str:
        return os.path.join(self.folder, name)

    def found(self, query: str) -> list:
        return sorted(Path(path).name for path in self.engine.search_paths(query))

    def test_labels_and_markers_are_not_found(self):
        for query in ("2", "sheet", "image", "audio", "lyrics"):
            self.assertEqual(self.found(query), [], query)
        # A text file's own words are never left out, even if they look like a marker.
        self.assertEqual(self.found("page"), ["notes.txt"])
        self.assertEqual(self.found("album"), ["notes.txt"])
        self.assertEqual(self.found("title"), ["song.mp3"])

    def test_words_of_the_file_are_found(self):
        self.assertEqual(self.found('"quarterly budget"'), ["report.pdf"])
        self.assertEqual(self.found("plans"), ["book.xlsx"])
        self.assertEqual(self.found("1280x720"), ["photo.png"])
        self.assertEqual(self.found("dawn tides harbour"), ["song.mp3"])
        self.assertEqual(self.found("wav"), ["talk.wav"])

    def test_snippets_still_show_where_the_words_are(self):
        result = self.engine.search_detailed('"quarterly budget"')[0]
        self.assertTrue(result["snippet"].startswith("[Page 1]"), result["snippet"])


if __name__ == "__main__":
    unittest.main()
