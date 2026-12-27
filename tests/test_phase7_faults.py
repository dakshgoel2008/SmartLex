"""Fault tests: damaged files, crashes, odd inputs and missing folders must never stop SmartLex."""

import importlib.util
import json
import os
import random
import sys
import tempfile
import threading
import time
import types
import unittest
import wave
import zipfile
from pathlib import Path
from unittest import mock

from smartlex import cli
from smartlex.core import config, files, processor, recording, removal, scanner, speech_models
from smartlex.core import watcher as watcher_module
from smartlex.core.catalog import CatalogDB
from smartlex.core.files import write_path_list
from smartlex.core.native_engine import NativeIndex, SmartLexEngine
from smartlex.core.text_extraction import (
    AUDIO_EXTENSIONS,
    IMAGE_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    extract_text_from_file,
)
from smartlex.core.watcher import RealTimeFileWatcher


class FaultTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.docs = self.root / "docs"
        self.docs.mkdir()
        self.engine = self.open_engine()

    def open_engine(self) -> SmartLexEngine:
        return SmartLexEngine(str(self.root / "index.slex"), str(self.root / "catalog.db"))

    def write(self, name: str, text: str) -> str:
        path = self.docs / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def sync(self, engine: SmartLexEngine) -> None:
        batch_file = self.root / "batch.txt"
        write_path_list(batch_file, [str(path) for path in self.docs.iterdir()])
        processor.process_all_batches([str(batch_file)], engine=engine)


class TestDamagedFiles(FaultTestCase):
    def setUp(self):
        super().setUp()
        self.note = self.write("note.txt", "apple banana")
        self.sync(self.engine)
        self.assertTrue(self.engine.save())
        self.index_file = self.root / "index.slex"

    def test_any_damage_to_the_index_is_noticed_and_repaired(self):
        healthy = self.index_file.read_bytes()
        rng = random.Random(1)
        damaged_versions = [b"", healthy[: len(healthy) // 2]]
        for _ in range(60):
            damaged = bytearray(healthy)
            damaged[rng.randrange(len(damaged))] ^= rng.randrange(1, 256)
            damaged_versions.append(bytes(damaged))

        for damaged in damaged_versions:
            self.index_file.write_bytes(damaged)
            self.assertFalse(NativeIndex().load_binary(str(self.index_file)))

        engine = self.open_engine()
        self.assertFalse(engine.load())
        self.sync(engine)
        self.assertEqual(engine.search_paths("apple"), [self.note])

    def index_in_the_old_format(self) -> bytearray:
        """An index as SmartLex 2.1 saved it: format 2, without a checksum to notice damage."""
        words = ["plan", "budget", "café", "नमस्ते", "harbour"]
        for i in range(40):
            rng = random.Random(i)
            self.write(f"n{i}.txt", " ".join(rng.choice(words) for _ in range(30)))
        self.sync(self.engine)
        self.assertTrue(self.engine.save())
        old = bytearray(self.index_file.read_bytes()[:-8])
        old[4:8] = (2).to_bytes(4, "little")
        return old

    def test_damaged_old_index_is_rejected_or_searched_without_errors(self):
        healthy = self.index_in_the_old_format()
        self.index_file.write_bytes(healthy)
        self.assertTrue(NativeIndex().load_binary(str(self.index_file)))

        rng = random.Random(2)
        for _ in range(400):
            damaged = bytearray(healthy)
            for _ in range(rng.randint(1, 4)):
                damaged[rng.randrange(8, len(damaged))] = rng.randrange(256)
            self.index_file.write_bytes(damaged)
            index = NativeIndex()
            if index.load_binary(str(self.index_file)):
                for query in ("plan", "budget café", '"plan budget"', "नमस्ते", "-plan budget", "ext:txt"):
                    index.search(query, 10)
                    index.search_paths(query, 10)
                index.suggest_autocomplete("pl", 5)
                for path in index.get_all_paths()[:3]:
                    index.get_document_keywords(path, 5)

    @unittest.skipIf(sys.platform == "win32", "peak memory is read with the resource module")
    def test_damaged_sizes_in_an_index_never_take_much_memory(self):
        import resource

        healthy = self.index_in_the_old_format()
        # The number of documents, then the length of the first path, each claiming 2 GB.
        for at in (24, 32):
            damaged = bytearray(healthy)
            damaged[at:at + 4] = (0x7FFFFFF0).to_bytes(4, "little")
            self.index_file.write_bytes(damaged)
            before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            self.assertFalse(NativeIndex().load_binary(str(self.index_file)))
            grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
            # Linux counts kilobytes, macOS bytes; 200 MB in either unit is far below 2 GB.
            self.assertLess(grown * (1 if sys.platform == "darwin" else 1024), 200 * 1024 * 1024)

    def test_damaged_catalog_is_replaced(self):
        catalog_file = self.root / "catalog.db"
        healthy = catalog_file.read_bytes()
        for damaged in (os.urandom(20000), healthy[:4096] + os.urandom(len(healthy) - 4096)):
            catalog_file.write_bytes(damaged)
            engine = self.open_engine()
            engine.load()
            self.sync(engine)
            self.assertEqual(engine.search_paths("apple"), [self.note])

    def test_file_missing_from_the_index_is_restored_from_the_catalog(self):
        self.engine.native_index.remove_document(self.note)
        with mock.patch.object(processor, "extract_text_from_file") as extract:
            self.sync(self.engine)
        extract.assert_not_called()
        self.assertEqual(self.engine.search_paths("apple"), [self.note])

    def test_change_made_while_saving_is_not_lost(self):
        late_note = self.write("late.txt", "cherry")
        real_index = self.engine.native_index

        class SlowIndex:
            """Adds a document after the index was written, but before saving ends."""

            def __getattr__(self, name):
                return getattr(real_index, name)

            def save_binary(_self, target):
                saved = real_index.save_binary(target)
                self.engine.add_or_update_document(late_note, "cherry")
                later = os.path.getmtime(target) + 5
                os.utime(target, (later, later))
                return saved

        self.engine.native_index = SlowIndex()
        self.assertTrue(self.engine.save())

        reloaded = self.open_engine()
        reloaded.load()
        self.assertEqual(reloaded.search_paths("cherry"), [late_note])

    def test_change_made_in_the_same_clock_step_as_saving_is_not_lost(self):
        # The Windows clock can stand still for 16 ms.
        with mock.patch.object(time, "time", return_value=float(int(time.time()))):
            self.assertTrue(self.engine.save())
            late_note = self.write("late.txt", "cherry")
            self.engine.add_or_update_document(late_note, "cherry")

        reloaded = self.open_engine()
        reloaded.load()
        self.assertEqual(reloaded.search_paths("cherry"), [late_note])

    def test_unwritable_index_is_reported_and_not_raised(self):
        self.assertFalse(self.engine.save(str(self.note) + "/index.slex"))


class TestIndexCleanup(FaultTestCase):
    def test_old_versions_of_a_file_do_not_pile_up(self):
        kept = " ".join(f"kept{i}" for i in range(50))
        self.engine.native_index.add_document("/kept.txt", kept, 1, 1)
        for version in range(1, 400):
            text = " ".join(f"v{version}word{i}" if i < 5 else f"word{i}" for i in range(5000))
            self.engine.native_index.add_document("/changing.txt", text, version, 1)

        self.assertTrue(self.engine.save())
        self.assertLess((self.root / "index.slex").stat().st_size, 10_000_000)
        self.assertEqual(self.engine.search_paths('"kept7 kept8"'), ["/kept.txt"])
        self.assertEqual(self.engine.search_paths('"word77 word78" v399word1'), ["/changing.txt"])
        self.assertEqual(self.engine.suggest_autocomplete("v1word1", 5), [])


class TestFilesThatCrashTheApp(FaultTestCase):
    class Crash(BaseException):
        """Stands in for the sudden end of the process."""

    def start_and_crash_on(self, bad_path: str) -> None:
        def extract(path, **_options):
            if path == bad_path:
                raise self.Crash()
            return extract_text_from_file(path)

        # After a real crash nothing would remove the notes about files being read.
        with mock.patch.object(processor, "extract_text_from_file", side_effect=extract), mock.patch.object(
            CatalogDB, "forget_interrupted_reads"
        ):
            with self.assertRaises(self.Crash):
                self.sync(self.engine)

    def test_file_is_indexed_by_name_after_two_crashes(self):
        bad = self.write("crasher.txt", "unreachable")
        good = self.write("good.txt", "apple")
        self.start_and_crash_on(bad)
        self.start_and_crash_on(bad)

        with mock.patch.object(processor, "extract_text_from_file", side_effect=extract_text_from_file) as extract:
            self.sync(self.engine)
        self.assertNotIn(bad, [call.args[0] for call in extract.call_args_list])
        self.assertEqual(self.engine.search_paths("crasher"), [bad])
        self.assertEqual(self.engine.search_paths("apple"), [good])

        # Once the file changes, it gets a new chance.
        os.utime(self.write("crasher.txt", "repaired contents"), (2_000_000_000, 2_000_000_000))
        self.sync(self.engine)
        self.assertEqual(self.engine.search_paths("repaired"), [bad])

    def test_notes_are_removed_after_a_normal_sync(self):
        self.write("good.txt", "apple")
        self.sync(self.engine)
        self.assertEqual(self.engine.catalog.get_interrupted_reads(), {})


class TestFilesThatCannotBeReadNow(FaultTestCase):
    def test_locked_file_is_tried_again(self):
        path = self.write("locked.txt", "mango")
        real_open = open

        def locked_open(file, *args, **kwargs):
            if file == path:
                raise PermissionError("in use by another program")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=locked_open):
            self.sync(self.engine)
        self.assertEqual(self.engine.search_paths("locked"), [path])

        self.sync(self.engine)
        self.assertEqual(self.engine.search_paths("mango"), [path])

    def test_files_kept_in_the_cloud_are_not_downloaded(self):
        path = self.write("online.txt", "mango")
        with mock.patch("smartlex.core.catalog.is_online_only", return_value=True), mock.patch.object(
            processor, "extract_text_from_file"
        ) as extract:
            self.sync(self.engine)
        extract.assert_not_called()
        self.assertEqual(self.engine.search_paths("online"), [path])

        self.sync(self.engine)
        self.assertEqual(self.engine.search_paths("mango"), [path])

    def test_cloud_flags_of_windows_and_macos(self):
        for info, expected in (
            (types.SimpleNamespace(st_file_attributes=0x400000), True),
            (types.SimpleNamespace(st_flags=0x40000000), True),
            (types.SimpleNamespace(st_file_attributes=0x20, st_flags=0), False),
        ):
            with mock.patch.object(files.os, "stat", return_value=info):
                self.assertEqual(files.is_online_only("a.txt"), expected)

    def test_files_on_a_disconnected_drive_are_hidden_but_not_forgotten(self):
        path = self.write("trip.txt", "mango")
        self.sync(self.engine)
        with mock.patch.object(processor.os.path, "exists", return_value=False):
            processor._remove_deleted_files(self.engine, [path])
        self.assertEqual(self.engine.search_paths("mango"), [])
        self.assertIn(path, self.engine.catalog.get_all_metadata())

        self.sync(self.engine)
        self.assertEqual(self.engine.search_paths("mango"), [path])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_named_pipe_is_skipped_instead_of_waited_for(self):
        pipe = self.docs / "pipe.txt"
        os.mkfifo(pipe)
        reading = threading.Thread(target=self.sync, args=(self.engine,), daemon=True)
        reading.start()
        reading.join(5)
        self.assertFalse(reading.is_alive())


class TestOddContents(FaultTestCase):
    def test_text_encodings_used_on_windows(self):
        for raw in ("résumé".encode("utf-8"), "résumé".encode("utf-16"), "résumé".encode("cp1252")):
            self.assertEqual(files.decode_text(raw), "résumé")
        # One broken byte must not turn a whole Hindi text into nonsense.
        self.assertEqual(files.decode_text("नमस्ते".encode("utf-8") + b"\xff"), "नमस्ते")

    def test_unclosed_html_tags_are_read_quickly(self):
        page = self.write("page.html", "<script " * 100_000 + "<" * 200_000 + "<p>apple</p>")
        done = threading.Thread(target=extract_text_from_file, args=(page,), daemon=True)
        done.start()
        done.join(10)
        self.assertFalse(done.is_alive())

    def test_html_shows_visible_text_only(self):
        page = self.write("page.html", "<style>p {}</style><p>fish &amp; chips</p><SCRIPT>var x</SCRIPT> done")
        self.assertEqual(extract_text_from_file(page), "fish & chips done")

    def test_office_part_that_unpacks_to_a_huge_size_is_skipped(self):
        path = self.docs / "bomb.xlsx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("xl/worksheets/sheet1.xml", "<worksheet/>")
        with mock.patch("smartlex.core.media_extractors.MAX_PART_BYTES", 5):
            self.assertEqual(extract_text_from_file(str(path)), "")

    def test_open_document_text_keeps_words_whole(self):
        path = self.docs / "letter.odt"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("content.xml", "<doc><p>AT&amp;T offer</p><p>one<b>two</b>three</p></doc>")
        self.assertEqual(extract_text_from_file(str(path)), "AT&T offer one two three")

    def test_error_inside_the_core_becomes_a_python_error(self):
        with self.assertRaises((RuntimeError, ValueError)):
            self.engine.native_index.save_binary("/nonexistent\x00/index.slex")
        self.assertFalse(NativeIndex().load_binary(str(self.docs)))


class TestOddNames(FaultTestCase):
    @unittest.skipIf(sys.platform == "win32", "Windows file names cannot hold line breaks")
    def test_names_with_line_breaks_are_indexed_and_stay_indexed(self):
        names = ["line\nbreak.txt", "carriage\rreturn.txt"]
        for name in names:
            self.write(name, "lighthouse keeper")
        with mock.patch.object(scanner, "get_available_drives", return_value=[str(self.docs)]):
            for _ in range(2):
                batch_files = scanner.scan_all_drives([".txt"], 2, str(self.root / "batches"))
                processor.process_all_batches(batch_files, engine=self.engine)
                self.assertCountEqual(self.engine.search_paths("keeper"), [str(self.docs / name) for name in names])


class TestLargeFileHash(FaultTestCase):
    def test_large_files_are_recognised_by_samples(self):
        path = self.docs / "movie.mp4"
        with mock.patch("smartlex.core.catalog.LARGE_FILE_BYTES", 1000), mock.patch(
            "smartlex.core.catalog.HASH_SAMPLE_BYTES", 100
        ):
            path.write_bytes(bytes(5000))
            original = CatalogDB.compute_file_hash(str(path))
            self.assertEqual(original, CatalogDB.compute_file_hash(str(path)))
            for changed in (bytes(4999) + b"x", b"x" + bytes(4999), bytes(5001)):
                path.write_bytes(changed)
                self.assertNotEqual(original, CatalogDB.compute_file_hash(str(path)))


class TestPrivacy(unittest.TestCase):
    def test_libraries_do_not_report_usage(self):
        import smartlex

        with mock.patch.dict(os.environ, {"ORT_DISABLE_TELEMETRY": "0"}):
            importlib.reload(smartlex)
            self.assertEqual(os.environ["ORT_DISABLE_TELEMETRY"], "1")
            self.assertEqual(os.environ["HF_HUB_DISABLE_TELEMETRY"], "1")


class TestFormats(unittest.TestCase):
    def test_every_kind_of_image_recording_and_subtitle_that_can_be_read_is_looked_for(self):
        formats = set(config.DEFAULT_CONFIG["SUPPORTED_FORMATS"])
        readable = IMAGE_EXTENSIONS | AUDIO_EXTENSIONS | VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS
        self.assertEqual(readable - formats, set())
        self.assertIn(".htm", formats)


class TestUpdateFromOlderVersion(FaultTestCase):
    def test_misread_files_are_read_again_once(self):
        path = self.write("note.txt", "apple")
        self.sync(self.engine)
        with self.engine.catalog._connect() as conn:
            conn.execute("UPDATE documents SET compressed_text = ''")
            conn.execute("PRAGMA user_version = 0")

        with mock.patch.object(processor, "extract_text_from_file", side_effect=extract_text_from_file) as extract:
            self.sync(self.engine)
            self.sync(self.engine)
        self.assertEqual([call.args[0] for call in extract.call_args_list], [path])
        self.assertEqual(self.engine.catalog.get_document_text(path), "apple")

    def sync_with_pdf_reader(self, texts):
        """Syncs with a PDF reader that finds `texts`, a {path: text} dict, and returns the files it read."""
        def read(path, **options):
            return texts[path] if path in texts else extract_text_from_file(path, **options)

        with mock.patch.object(processor, "extract_text_from_file", side_effect=read) as extract:
            self.sync(self.engine)
        return [call.args[0] for call in extract.call_args_list]

    def turn_into_2_2_catalog(self, old_texts):
        """Makes the catalog and index look as if SmartLex 2.2 had read these files."""
        with self.engine.catalog._connect() as conn:
            for path, text in old_texts.items():
                conn.execute(
                    "UPDATE documents SET compressed_text = ? WHERE path = ?", (CatalogDB._compress(text), path)
                )
            conn.execute("PRAGMA user_version = 1")
        for path, text in old_texts.items():
            self.engine.index_text(path, text, *CatalogDB.stat_file(path))

    def test_pdfs_with_joined_letters_are_read_again_once(self):
        joined = self.write("joined.pdf", "pdf")
        plain = self.write("plain.pdf", "pdf")
        note = self.write("note.txt", "apple")
        new_texts = {joined: "[Page 1] profile settings", plain: "[Page 1] other words"}
        self.sync_with_pdf_reader(new_texts)
        self.turn_into_2_2_catalog({joined: "[Page 1] pro\ufb01le settings", plain: "[Page 1] other words"})
        self.assertEqual(self.engine.search_paths("profile"), [])

        self.assertEqual(self.sync_with_pdf_reader(new_texts), [joined])
        self.assertEqual(self.sync_with_pdf_reader(new_texts), [])
        self.assertEqual(self.engine.search_paths("profile"), [joined])
        self.assertEqual(self.engine.search_paths("apple"), [note])

    def test_documents_split_into_other_words_before_2_3_are_read_again_once(self):
        paths = {name: self.write(name, "words") for name in ("letter.docx", "deck.pptx", "page.htm", "note.txt", "a.pdf")}
        self.sync_with_pdf_reader({})
        with self.engine.catalog._connect() as conn:
            conn.execute("PRAGMA user_version = 5")

        read_again = sorted(paths[name] for name in ("letter.docx", "deck.pptx", "page.htm"))
        self.assertEqual(sorted(self.sync_with_pdf_reader({})), read_again)
        self.assertEqual(self.sync_with_pdf_reader({}), [])
        self.assertEqual(sorted(self.engine.search_paths("words")), sorted([paths["note.txt"], paths["page.htm"]]))

    def test_page_markers_indexed_before_2_3_leave_the_index_without_reading_files(self):
        report = self.write("report.pdf", "pdf")
        text = "[Page 1] the quarterly\n[Page 2] budget"
        self.sync_with_pdf_reader({report: text})
        with self.engine.catalog._connect() as conn:
            conn.execute("PRAGMA user_version = 5")
        self.engine.native_index.add_document(report, text, *CatalogDB.stat_file(report))
        self.assertEqual(self.engine.search_paths("page"), [report])

        self.assertEqual(self.sync_with_pdf_reader({report: text}), [])
        self.assertEqual(self.engine.search_paths("page"), [])
        self.assertEqual(self.engine.search_paths('"quarterly budget"'), [report])

    def test_only_files_with_labels_in_their_old_index_are_indexed_again(self):
        def split_differently(name, text, version=5):
            return processor._was_split_differently_by_old_version(f"/files/{name}", version, lambda: text)

        self.assertTrue(split_differently("song.mp3", "Title: Harbour Song\n[00:01] words"))
        self.assertTrue(split_differently("photo.jpg", "[Image JPEG 640x480]"))
        self.assertTrue(split_differently("deck.pdf", "[Page 1] words"))
        self.assertFalse(split_differently("talk.mp3", "[00:01] words"))
        self.assertFalse(split_differently("notes.txt", "[Page 1] Title: words"))
        self.assertFalse(split_differently("deck.pdf", "[Page 1] words", version=6))

    def test_a_file_read_again_keeps_its_text_if_none_is_found(self):
        joined = self.write("joined.pdf", "pdf")
        self.sync_with_pdf_reader({joined: "[Page 1] profile settings"})
        self.turn_into_2_2_catalog({joined: "[Page 1] pro\ufb01le settings"})

        self.assertEqual(self.sync_with_pdf_reader({joined: ""}), [joined])
        self.assertEqual(self.sync_with_pdf_reader({joined: ""}), [])
        self.assertEqual(self.engine.search_paths("settings"), [joined])
        self.assertEqual(self.engine.catalog.get_document_text(joined), "[Page 1] pro\ufb01le settings")

    def test_new_files_are_read_before_files_read_again(self):
        joined = self.write("joined.pdf", "pdf")
        self.sync_with_pdf_reader({joined: "[Page 1] profile"})
        self.turn_into_2_2_catalog({joined: "[Page 1] pro\ufb01le"})
        self.redo_after_update()
        new = self.write("new.txt", "kiwi")

        to_index, *_ = self.engine.catalog.detect_moves_and_plan_sync([joined, new])
        self.assertEqual(to_index, [new, joined])

    def test_nothing_is_read_again_once_the_catalog_is_up_to_date(self):
        joined = self.write("joined.pdf", "pdf")
        self.sync_with_pdf_reader({joined: "[Page 1] pro\ufb01le"})
        self.assertEqual(self.sync_with_pdf_reader({joined: "[Page 1] profile"}), [])

    def redo_after_update(self):
        return self.engine.catalog.redo_after_update(
            processor._was_misread_by_old_version,
            processor._was_split_differently_by_old_version,
            processor._was_transcribed_badly_by_old_version,
        )

    def index_stale_texts(self, stale_texts):
        """Makes the index differ from the saved texts, as if an older version had split them."""
        with self.engine.catalog._connect() as conn:
            conn.execute("PRAGMA user_version = 2")
        for path, text in stale_texts.items():
            self.engine.index_text(path, text, *CatalogDB.stat_file(path))

    def test_files_with_symbols_are_indexed_again_from_their_saved_text_once(self):
        maths = self.write("maths.txt", "x−y price ₹500")
        named = self.write("price€list.txt", "fresh words")
        plain = self.write("plain.txt", "fresh words")
        self.sync(self.engine)
        self.index_stale_texts({maths: "stale", named: "stale", plain: "stale"})

        with mock.patch.object(processor, "extract_text_from_file") as extract:
            self.sync(self.engine)
            extract.assert_not_called()
            self.assertEqual(self.engine.search_paths("500"), [maths])
            self.assertEqual(self.engine.search_paths("x−y"), [maths])
            self.assertEqual(self.engine.search_paths("fresh"), [named])
            self.assertEqual(self.engine.search_paths("stale"), [plain])

            self.engine.index_text(maths, "stale", *CatalogDB.stat_file(maths))
            self.sync(self.engine)
            extract.assert_not_called()
        self.assertCountEqual(self.engine.search_paths("stale"), [maths, plain])

    def test_files_indexed_again_stay_so_if_the_app_stops_before_saving(self):
        maths = self.write("maths.txt", "price ₹500")
        self.sync(self.engine)
        self.index_stale_texts({maths: "stale"})
        self.assertTrue(self.engine.save())

        # The update is saved in the catalog, then the app stops before it saves the index.
        self.assertEqual(self.redo_after_update(), [maths])
        engine = self.open_engine()
        self.assertTrue(engine.load())
        self.assertEqual(engine.search_paths("500"), [maths])
        self.assertEqual(engine.search_paths("stale"), [])


class TestWatcherFaults(FaultTestCase):
    def setUp(self):
        super().setUp()
        self.watcher = RealTimeFileWatcher(self.engine, [str(self.docs)], [".txt"])

    def test_file_edited_and_then_renamed_shows_its_new_text(self):
        old = self.write("old.txt", "before")
        self.sync(self.engine)
        self.write("old.txt", "kiwi fruit")
        new = str(self.docs / "new.txt")
        os.rename(old, new)

        # The event about the edit may come before the rename, or get lost in a crash.
        self.watcher.notify_moved(old, new)
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("kiwi"), [new])
        self.assertEqual(self.engine.search_paths("before"), [])

    def test_saving_by_replacing_the_file_is_noticed(self):
        note = self.write("note.txt", "before")
        self.sync(self.engine)
        temp = self.write("temp.txt", "lychee")
        os.replace(temp, note)
        self.watcher.notify_moved(temp, note)
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("lychee"), [note])

    def make_folder(self, name: str) -> Path:
        folder = self.docs / name / "inner"
        folder.mkdir(parents=True)
        note = folder / "note.txt"
        note.write_text(f"kiwi {name}", encoding="utf-8")
        self.watcher.notify_created_or_modified(str(note))
        self.watcher.flush_ready_events(force=True)
        return note

    def test_folder_moved_away_and_back_again(self):
        note = self.make_folder("trip")
        neighbour = self.make_folder("trip2")
        away = self.root / "trash"
        (self.docs / "trip").rename(away)
        self.watcher.notify_folder_vanished(str(self.docs / "trip"))
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("kiwi"), [str(neighbour)])

        away.rename(self.docs / "trip")
        with mock.patch("smartlex.core.watcher.extract_text_from_file") as extract:
            self.watcher.notify_created_or_modified(str(note))
            self.watcher.flush_ready_events(force=True)
        extract.assert_not_called()
        self.assertCountEqual(self.engine.search_paths("kiwi"), [str(note), str(neighbour)])

    def test_file_moved_to_the_trash_is_not_read_again_when_restored(self):
        note = self.write("note.txt", "kiwi")
        self.watcher.notify_created_or_modified(note)
        self.watcher.flush_ready_events(force=True)
        trashed = self.docs / ".trash" / "note.txt"
        trashed.parent.mkdir()
        os.rename(note, trashed)
        self.watcher.notify_moved(note, str(trashed))
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("kiwi"), [])

        os.rename(trashed, note)
        with mock.patch("smartlex.core.watcher.extract_text_from_file") as extract:
            self.watcher.notify_moved(str(trashed), note)
            self.watcher.flush_ready_events(force=True)
        extract.assert_not_called()
        self.assertEqual(self.engine.search_paths("kiwi"), [note])

    def test_files_that_still_exist_are_never_hidden(self):
        note = self.make_folder("trip")
        self.watcher.notify_folder_vanished(str(self.docs / "trip"))
        self.watcher.notify_missing([str(note)])
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("kiwi"), [str(note)])

    def test_unplugged_drive_hides_nothing_from_the_index(self):
        note = self.make_folder("trip")
        self.docs.rename(self.root / "unplugged")
        self.watcher.notify_folder_vanished(str(self.docs))
        self.watcher.notify_folder_vanished(str(self.docs / "trip"))
        self.watcher.notify_missing([str(note)])
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("kiwi"), [str(note)])

    def test_system_reports_a_folder_that_was_moved_away(self):
        self.make_folder("trip")
        self.watcher.start()
        self.addCleanup(self.watcher.stop)
        self.wait_until(lambda: self.watcher._observer is not None)
        time.sleep(0.5)
        (self.docs / "trip").rename(self.root / "trash")
        self.assertTrue(self.wait_until(lambda: not self.engine.search_paths("kiwi")))

    def test_watching_goes_on_after_a_crash_inside_the_library(self):
        self.watcher._restart_pause = 0
        with mock.patch.object(watcher_module, "FIRST_COMPARE_SECONDS", 600):
            self.watcher.start()
            self.addCleanup(self.watcher.stop)
            self.wait_until(lambda: self.watcher._observer is not None)
            crashed = threading.Thread(target=lambda: None)
            crashed.start()
            crashed.join()
            first_observer = self.watcher._observer
            self.watcher._observer_threads.append(crashed)
            missed = self.write("missed.txt", "lychee")
            self.assertTrue(self.wait_until(lambda: self.watcher._observer not in (None, first_observer)))
            self.assertTrue(self.wait_until(lambda: self.engine.search_paths("lychee") == [missed]))

    def test_file_time_slightly_behind_the_clock_is_caught_up(self):
        note = self.write("note.txt", "kiwi")
        self.watcher._catch_up(os.stat(note).st_mtime_ns + 20_000_000)
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(self.engine.search_paths("kiwi"), [note])

    @unittest.skipUnless(watcher_module.HAS_WATCHDOG, "needs watchdog")
    def test_real_paths_below_a_watched_link_are_not_indexed_twice(self):
        from watchdog.events import FileDeletedEvent, FileModifiedEvent, FileMovedEvent

        link = self.root / "link"
        try:
            link.symlink_to(self.docs, target_is_directory=True)
        except OSError:
            self.skipTest("links are not allowed here")
        watcher = RealTimeFileWatcher(self.engine, [str(link)], [".txt"])
        with mock.patch.object(watcher_module, "Observer") as observer:
            watcher._start_observer()
        handler = observer.return_value.schedule.call_args.args[0]
        real_docs = Path(os.path.realpath(self.docs))

        def report(event):
            handler.dispatch(event)
            watcher.flush_ready_events(force=True)

        self.write("old.txt", "kiwi")
        report(FileModifiedEvent(str(real_docs / "old.txt")))
        report(FileModifiedEvent(str(link / "old.txt")))
        self.assertEqual(self.engine.search_paths("kiwi"), [str(link / "old.txt")])

        (self.docs / "old.txt").rename(self.docs / "new.txt")
        report(FileMovedEvent(str(real_docs / "old.txt"), str(real_docs / "new.txt")))
        self.assertEqual(self.engine.search_paths("kiwi"), [str(link / "new.txt")])

        (self.docs / "new.txt").unlink()
        report(FileDeletedEvent(str(real_docs / "new.txt")))
        self.assertEqual(self.engine.search_paths("kiwi"), [])

    def wait_until(self, condition, seconds: float = 15) -> bool:
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)
        return True

    def test_comparison_finds_what_was_not_reported(self):
        note = self.make_folder("trip")
        self.engine.hide_documents([str(note)])
        new = self.write("new.txt", "lychee")
        gone = self.write("gone.txt", "papaya")
        self.watcher.notify_created_or_modified(gone)
        self.watcher.flush_ready_events(force=True)
        os.remove(gone)

        self.watcher.scan_for_delta_events()
        self.assertEqual(self.engine.search_paths("kiwi"), [str(note)])
        self.assertEqual(self.engine.search_paths("lychee"), [new])
        self.assertEqual(self.engine.search_paths("papaya"), [])

    def test_folder_change_asks_for_a_comparison_but_not_too_often(self):
        now = time.monotonic()
        self.watcher._next_compare = now + 600
        self.watcher.notify_folder_changed(str(self.docs / ".cache"))
        self.assertEqual(self.watcher._next_compare, now + 600)
        self.watcher._earliest_compare = now + 100
        self.watcher.notify_folder_changed(str(self.docs / "trip"))
        self.assertEqual(self.watcher._next_compare, now + 100)

    def test_many_new_files_do_not_hold_up_a_deletion(self):
        gone = self.write("gone.txt", "papaya")
        self.watcher.notify_created_or_modified(gone)
        self.watcher.flush_ready_events(force=True)
        for i in range(20):
            self.watcher.notify_created_or_modified(self.write(f"new{i}.txt", "lychee"))
        self.watcher.debounce_seconds = 0
        read_file = self.watcher._index_file

        def read_slowly(path):
            time.sleep(0.02)  # Longer than one step of the Windows clock
            return read_file(path)

        with mock.patch.object(watcher_module, "MAX_READ_SECONDS", 0), mock.patch.object(
            self.watcher, "_index_file", side_effect=read_slowly
        ):
            self.assertLess(self.watcher.flush_ready_events(), 20)
            self.watcher.notify_deleted(gone)
            self.watcher.flush_ready_events()
        self.assertEqual(self.engine.search_paths("papaya"), [])
        self.watcher.flush_ready_events(force=True)
        self.assertEqual(len(self.engine.search_paths("lychee")), 20)

    def test_other_files_do_not_wait_for_images(self):
        self.watcher.supported_extensions = (".txt", ".png")
        self.watcher.debounce_seconds = 0
        for name in ("photo.png", "note.txt"):
            self.watcher.notify_created_or_modified(self.write(name, "kiwi"))
        read = []
        with mock.patch.object(self.watcher, "_index_file", side_effect=lambda path: not read.append(Path(path).name)):
            self.watcher.flush_ready_events()
            self.assertEqual(read, ["note.txt"])
            self.watcher.flush_ready_events()
        self.assertEqual(read, ["note.txt", "photo.png"])

    def test_unreadable_file_is_tried_only_once(self):
        path = self.write("broken.txt", "kiwi")
        with mock.patch("smartlex.core.watcher.extract_text_from_file", side_effect=ValueError("broken")) as extract:
            self.watcher.scan_for_delta_events()
            self.watcher.scan_for_delta_events()
        extract.assert_called_once()
        self.assertEqual(self.engine.search_paths("broken"), [path])

    def test_folder_with_the_name_all_is_watched(self):
        note = self.make_folder("all")
        self.assertEqual(self.engine.search_paths("kiwi"), [str(note)])

    def test_unreadable_file_does_not_count_as_missing(self):
        for error, expected in ((FileNotFoundError(), True), (PermissionError(), False), (TimeoutError(), False)):
            with mock.patch.object(files.os, "stat", side_effect=error):
                self.assertEqual(files.is_missing("a.txt"), expected)

    def test_vanished_folder_does_not_delete_the_index(self):
        path = self.write("note.txt", "apple")
        self.sync(self.engine)
        self.docs.rename(self.root / "elsewhere")
        self.watcher.scan_for_delta_events()
        self.assertIn(path, self.engine.catalog.get_all_metadata())

    def test_name_that_is_not_text_is_ignored(self):
        self.watcher.notify_created_or_modified(str(self.docs / "bad\udcff.txt"))
        self.assertEqual(self.watcher._pending_upserts, {})


class TestSettingsFaults(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.data_dir = self.root / "data"
        for patcher in (
            mock.patch.object(config, "CONFIG_FILE", self.root / "config.json"),
            mock.patch.object(config, "USER_DATA_DIR", self.data_dir),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_config_of_another_project_is_left_alone(self):
        other = self.root / "config.json"
        other.write_text('{"port": 80}', encoding="utf-8")
        config.save_user_setting("APPEARANCE", "dark")
        self.assertEqual(other.read_text(encoding="utf-8"), '{"port": 80}')
        self.assertEqual(config.load_config()["APPEARANCE"], "dark")
        self.assertEqual(Path(config.load_config()["INDEX_FILE"]), self.data_dir / "index.slex")

    def test_damaged_or_wrong_settings_fall_back_to_the_defaults(self):
        self.data_dir.mkdir()
        wrong = {"NUM_PROCESSES": 0, "SUPPORTED_FORMATS": None, "APPEARANCE": 5, "ASR_ENABLED": "yes", "INDEX_FILE": 3}
        for text in ('{"ASR_ENA', "[1]", "", json.dumps(wrong)):
            (self.data_dir / "config.json").write_text(text, encoding="utf-8")
            loaded = config.load_config()
            for key in ("NUM_PROCESSES", "SUPPORTED_FORMATS", "APPEARANCE", "ASR_ENABLED"):
                self.assertEqual(loaded[key], config.DEFAULT_CONFIG[key])

    def test_failed_write_keeps_the_old_file(self):
        path = self.root / "settings.json"
        files.write_text_atomically(path, "old")
        with mock.patch.object(files.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                files.write_text_atomically(path, "new")
        self.assertEqual(path.read_text(encoding="utf-8"), "old")
        self.assertEqual([p.name for p in self.root.iterdir()], ["settings.json"])

    def test_terminal_search_does_not_touch_the_index_of_the_app(self):
        folder = self.root / "folder"
        folder.mkdir()
        with mock.patch.object(cli, "get_app_data_dir", return_value=self.data_dir):
            engine = cli.open_folder_index(str(folder))
        app_index = Path(config.load_config()["INDEX_FILE"])
        self.assertNotEqual(Path(engine.index_file), app_index)
        self.assertNotEqual(Path(engine.index_file).parent, app_index.parent)


class TestRemoval(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.data_dir = self.root / ".smartlex"
        self.hub = self.root / "hub"
        constants = types.ModuleType("huggingface_hub.constants")
        constants.HF_HUB_CACHE = str(self.hub)
        package = types.ModuleType("huggingface_hub")
        package.constants = constants
        modules = {"huggingface_hub": package, "huggingface_hub.constants": constants}
        for patcher in (
            mock.patch.object(config, "CONFIG_FILE", self.root / "config.json"),
            mock.patch.object(config, "USER_DATA_DIR", self.data_dir),
            mock.patch.object(removal, "RETRY_SECONDS", 0),
            mock.patch.dict(sys.modules, modules),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def put(self, path: Path, size: int = 10) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(size))
        return path

    def test_only_data_of_smartlex_is_deleted(self):
        self.put(self.data_dir / "index.slex", 100)
        self.put(self.data_dir / "folders" / "abc" / "index.slex", 20)
        own_model = self.put(self.hub / "models--Systran--faster-whisper-small" / "blobs" / "a", 1000)
        other_model = self.put(self.hub / "models--someone--other-model" / "blobs" / "b")
        document = self.put(self.root / "letter.txt")

        self.assertEqual(removal.total_size(removal.find_app_data()), 120)
        self.assertEqual(removal.total_size(removal.find_speech_models()), 1000)
        self.assertEqual(removal.delete_all(removal.find_app_data()), [])
        self.assertFalse(self.data_dir.exists())
        self.assertTrue(own_model.exists())

        self.assertEqual(removal.delete_all(removal.find_speech_models()), [])
        self.assertFalse(own_model.exists())
        self.assertTrue(other_model.exists())
        self.assertTrue(document.exists())

    def test_other_files_in_the_data_folder_are_kept(self):
        own = [self.put(self.data_dir / name) for name in ("index.slex", "smartlex_catalog.db-wal", "recent_searches.json.tmp")]
        own.append(self.put(self.data_dir / "logs" / "search_engine.log"))
        note = self.put(self.data_dir / "my_notes.txt")
        photo = self.put(self.data_dir / "photos" / "beach.jpg")

        self.assertEqual(removal.delete_all(removal.find_app_data()), [])
        self.assertEqual([path for path in own if path.exists()], [])
        self.assertTrue(note.exists() and photo.exists())

    def test_paths_set_by_mistake_never_delete_files_of_the_user(self):
        documents = self.root / "Documents"
        letter = self.put(documents / "letter.docx")
        settings = documents / "settings.json"
        settings.write_text('{"theme": "dark"}', encoding="utf-8")
        mistakes = {"INDEX_FILE": str(letter), "CATALOG_FILE": str(documents), "AUTOCOMPLETE_FILE": str(settings)}
        config.CONFIG_FILE.write_text(json.dumps(mistakes), encoding="utf-8")
        self.assertEqual(removal.delete_all(removal.find_app_data()), [])
        self.assertTrue(letter.exists() and settings.exists())

        # The files SmartLex really keeps somewhere else are deleted.
        elsewhere = self.root / "elsewhere"
        index = elsewhere / "my.slex"
        NativeIndex().save_binary(str(self.put(index)))
        CatalogDB(str(elsewhere / "my.db"))
        sides = [self.put(elsewhere / "my.db-wal"), self.put(elsewhere / "my.db-shm")]
        words = elsewhere / "words.json"
        words.write_text('["budget", "forecast"]', encoding="utf-8")
        kept = self.put(elsewhere / "notes.txt")
        paths = {"INDEX_FILE": str(index), "CATALOG_FILE": str(elsewhere / "my.db"), "AUTOCOMPLETE_FILE": str(words)}
        config.CONFIG_FILE.write_text(json.dumps(paths), encoding="utf-8")
        self.assertEqual(removal.delete_all(removal.find_app_data()), [])
        self.assertEqual([path.name for path in elsewhere.iterdir()], [kept.name])
        self.assertFalse(any(side.exists() for side in sides))

    @unittest.skipIf(sys.platform == "win32", "making links needs extra rights on Windows")
    def test_links_are_removed_without_touching_what_they_point_to(self):
        pictures = self.root / "Pictures"
        photo = self.put(pictures / "beach.jpg")
        for other_file in (False, True):
            self.put(self.data_dir / "index.slex")
            if other_file:
                self.put(self.data_dir / "my_notes.txt")
            (self.data_dir / "logs").symlink_to(pictures, target_is_directory=True)
            self.assertEqual(removal.delete_all(removal.find_app_data()), [])
            self.assertTrue(photo.exists())
            self.assertFalse((self.data_dir / "logs").is_symlink())

    @unittest.skipIf(sys.platform == "win32", "making links needs extra rights on Windows")
    def test_a_linked_data_folder_loses_only_the_files_of_smartlex(self):
        real_folder = self.root / "data_elsewhere"
        index = self.put(real_folder / "index.slex")
        note = self.put(real_folder / "my_notes.txt")
        self.data_dir.symlink_to(real_folder, target_is_directory=True)
        self.assertEqual(removal.delete_all(removal.find_app_data()), [])
        self.assertFalse(index.exists())
        self.assertTrue(note.exists() and self.data_dir.is_symlink())

    def test_file_that_cannot_be_deleted_is_reported(self):
        stuck = self.put(self.root / "stuck.db")
        gone = self.put(self.root / "gone.db")
        real_unlink = Path.unlink

        def unlink(path, **options):
            if path == stuck:
                raise PermissionError("in use")
            real_unlink(path, **options)

        with mock.patch.object(Path, "unlink", unlink):
            self.assertEqual(removal.delete_all([stuck, gone]), [stuck])
        self.assertFalse(gone.exists())

    def test_every_speech_quality_can_be_removed(self):
        for quality in config.SPEECH_QUALITIES:
            if quality.model != config.FAST_SPEECH:
                names = [repo for repo in removal.SPEECH_MODEL_REPOS if repo.endswith(f"-{quality.model}")]
                self.assertEqual(len(names), 1, quality.model)


def write_wav(path: Path, seconds: int, rate: int = 16000, channels: int = 1) -> None:
    """Writes a recording with one second of noise and one second of silence in turn."""
    noise = bytes(random.Random(1).randbytes(rate * channels * 2))
    with wave.open(str(path), "wb") as f:
        f.setnchannels(channels)
        f.setsampwidth(2)
        f.setframerate(rate)
        for second in range(seconds):
            f.writeframes(noise if second % 2 == 0 else bytes(len(noise)))


@unittest.skipUnless(importlib.util.find_spec("av"), "needs the [audio] extra")
class TestRecordings(FaultTestCase):
    def test_long_recording_is_split_at_quiet_moments_without_losing_sound(self):
        path = self.docs / "long.wav"
        write_wav(path, seconds=25)
        with mock.patch.object(recording, "PART_SECONDS", 10), mock.patch.object(recording, "CUT_SEARCH_SECONDS", 3):
            parts = list(recording.read_parts(str(path)))
        self.assertGreater(len(parts), 1)
        self.assertEqual(sum(len(part.samples) for part in parts), 25 * recording.SAMPLE_RATE)
        for previous, part in zip(parts, parts[1:]):
            self.assertAlmostEqual(
                part.start_seconds, previous.start_seconds + len(previous.samples) / recording.SAMPLE_RATE
            )
            self.assertEqual(abs(part.samples[:100]).max(), 0.0)

    def test_sample_rate_that_changes_midway_does_not_end_the_recording(self):
        import av

        path = self.docs / "joined.mp3"
        with open(path, "wb") as joined:
            for rate in (44100, 48000):
                part = self.docs / f"{rate}.mp3"
                with av.open(str(part), "w") as container:
                    stream = container.add_stream("libmp3lame", rate=rate, layout="mono")
                    for _ in range(80):
                        frame = av.AudioFrame(format="s16p", layout="mono", samples=1152)
                        frame.sample_rate = rate
                        frame.planes[0].update(bytes(frame.planes[0].buffer_size))
                        container.mux(stream.encode(frame))
                    container.mux(stream.encode(None))
                joined.write(part.read_bytes())
        seconds = sum(len(part.samples) for part in recording.read_parts(str(path))) / recording.SAMPLE_RATE
        self.assertGreater(seconds, 3.7)

    def test_file_that_is_no_recording_counts_as_damaged(self):
        path = self.write("fake.mp3", "this is not music")
        with self.assertRaises(Exception) as caught:
            list(recording.read_parts(path))
        self.assertTrue(recording.is_damaged_file(caught.exception))


class TestSpeechModelFaults(FaultTestCase):
    def setUp(self):
        super().setUp()
        self.model_file = self.root / "model.onnx"
        self.downloads = []
        hub = types.ModuleType("huggingface_hub")
        hub.snapshot_download = self.snapshot_download
        hub.HfApi = mock.Mock()
        hub.HfApi.return_value.model_info.return_value.siblings = [
            types.SimpleNamespace(rfilename="model.onnx", size=7)
        ]
        patcher = mock.patch.dict(sys.modules, {"huggingface_hub": hub})
        patcher.start()
        self.addCleanup(patcher.stop)

    def snapshot_download(self, local_files_only=False, **_options):
        if not self.model_file.exists():
            if local_files_only:
                raise FileNotFoundError("not downloaded yet")
            self.downloads.append("model.onnx")
            self.model_file.write_bytes(b"healthy")
        return str(self.root)

    def load(self):
        def create(_folder):
            if self.model_file.read_bytes() != b"healthy":
                raise RuntimeError("cannot parse the model")
            return "model"

        return speech_models.load_from_hub("repo", "revision", [], create)

    def test_model_is_downloaded_once(self):
        self.assertEqual([self.load(), self.load()], ["model", "model"])
        self.assertEqual(self.downloads, ["model.onnx"])

    def test_damaged_model_is_downloaded_again(self):
        self.model_file.write_bytes(b"hea")
        self.assertEqual(self.load(), "model")
        self.assertEqual(self.downloads, ["model.onnx"])


if __name__ == "__main__":
    unittest.main()
