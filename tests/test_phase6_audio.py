"""Audio search tests: the background speech pass, its cache, and the catalog columns it uses."""

import json
import sqlite3
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

from smartlex.core import config, media_extractors, processor
from smartlex.core.catalog import CatalogDB
from smartlex.core.media_extractors import (
    get_asr_engine_id,
    prepare_asr_model,
    register_asr_backend,
    retry_failed_asr_model,
    run_audio_asr,
)
from smartlex.core.native_engine import SmartLexEngine
from smartlex.core.processor import process_all_batches
from smartlex.core.watcher import RealTimeFileWatcher
from smartlex.gui.file_actions import build_play_command
from smartlex.gui.result_formatting import find_playback_start


def write_silent_wav(path: Path, seconds: int = 1) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000 * seconds)


class AudioTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.engine = SmartLexEngine(
            index_file=str(self.root / "index.slex"),
            catalog_file=str(self.root / "catalog.db"),
        )
        self.transcribed = []
        register_asr_backend(self.fake_asr)

    def tearDown(self):
        register_asr_backend(None)
        self.temp_dir.cleanup()

    def fake_asr(self, path: str) -> str:
        self.transcribed.append(path)
        return "[00:05] the quarterly budget was approved"

    def make_wav(self, name: str, seconds: int = 1) -> Path:
        path = self.root / f"{name}.wav"
        write_silent_wav(path, seconds)
        return path

    def make_wav_with_subtitles(self, name: str) -> Path:
        path = self.make_wav(name)
        (self.root / f"{name}.srt").write_text(
            "1\n00:00:02,000 --> 00:00:04,000\nwelcome to the planning meeting\n",
            encoding="utf-8",
        )
        return path

    def sync(self, paths, should_cancel=None) -> None:
        batch_file = self.root / "batch.txt"
        batch_file.write_text("".join(f"{p}\n" for p in paths), encoding="utf-8")
        process_all_batches([str(batch_file)], engine=self.engine, should_cancel=should_cancel)

    def search_paths(self, query: str):
        return [hit["path"] for hit in self.engine.search(query)]


class TestAsrPass(AudioTestCase):
    def test_sync_transcribes_audio_after_other_contents(self):
        notes = self.root / "notes.txt"
        notes.write_text("minutes of the harbour committee", encoding="utf-8")
        wav = self.make_wav("meeting")
        notes_found_during_transcription = []
        register_asr_backend(
            lambda path: notes_found_during_transcription.append(self.search_paths("harbour"))
            or self.fake_asr(path)
        )

        self.sync([notes, wav])

        self.assertEqual(notes_found_during_transcription, [[str(notes)]])
        hits = self.engine.search("quarterly budget")
        self.assertEqual([h["path"] for h in hits], [str(wav)])
        self.assertIn("[00:05]", hits[0]["snippet"])
        self.assertEqual(self.engine.catalog.get_asr_engines()[str(wav)], "custom")

    def test_unchanged_files_are_not_transcribed_again(self):
        wav = self.make_wav("meeting")
        self.sync([wav])
        self.sync([wav])
        self.assertEqual(self.transcribed, [str(wav)])

    def test_identical_copies_are_transcribed_once(self):
        first = self.make_wav("meeting")
        second = self.make_wav("meeting copy")

        self.sync([first, second])

        self.assertEqual(len(self.transcribed), 1)
        self.assertEqual(set(self.search_paths("quarterly budget")), {str(first), str(second)})

    def test_files_with_subtitles_are_not_transcribed(self):
        wav = self.make_wav_with_subtitles("meeting")

        self.sync([wav])

        self.assertEqual(self.transcribed, [])
        self.assertEqual(self.search_paths("planning meeting"), [str(wav)])
        self.assertEqual(self.engine.catalog.get_asr_engines(), {str(wav): "custom"})

    def test_smallest_files_are_transcribed_first(self):
        long_wav = self.make_wav("long", seconds=3)
        short_wav = self.make_wav("short", seconds=1)
        medium_wav = self.make_wav("medium", seconds=2)

        self.sync([long_wav, short_wav, medium_wav])

        self.assertEqual(self.transcribed, [str(short_wav), str(medium_wav), str(long_wav)])

    def test_cancelled_sync_leaves_remaining_files_for_the_next_one(self):
        first = self.make_wav("first", seconds=1)
        second = self.make_wav("second", seconds=2)

        self.sync([first, second], should_cancel=lambda: len(self.transcribed) >= 1)
        self.assertEqual(
            self.engine.catalog.get_asr_engines(), {str(first): "custom", str(second): ""}
        )

        self.sync([first, second])
        self.assertEqual(self.transcribed, [str(first), str(second)])

    def test_failed_transcription_is_retried_on_the_next_sync(self):
        wav = self.make_wav("meeting")

        def broken_asr(path):
            raise RuntimeError("decoder crashed")

        register_asr_backend(broken_asr)
        self.sync([wav])
        self.assertEqual(self.engine.catalog.get_asr_engines(), {str(wav): ""})

        register_asr_backend(self.fake_asr)
        self.sync([wav])
        self.assertEqual(self.transcribed, [str(wav)])
        self.assertEqual(self.search_paths("quarterly budget"), [str(wav)])

    def test_files_are_transcribed_once_a_speech_engine_is_installed(self):
        wav = self.make_wav("meeting")
        with mock.patch.object(processor, "get_asr_engine_id", return_value=""):
            self.sync([wav])
        self.assertEqual(self.transcribed, [])

        self.sync([wav])
        self.assertEqual(self.transcribed, [str(wav)])
        self.assertEqual(self.search_paths("quarterly budget"), [str(wav)])

    def test_watcher_indexes_audio_without_transcribing(self):
        wav = self.make_wav_with_subtitles("standup")
        watcher = RealTimeFileWatcher(self.engine, [str(self.root)], [".wav"])

        self.assertTrue(watcher._index_file(str(wav)))

        self.assertEqual(self.transcribed, [])
        self.assertEqual(self.search_paths("planning meeting"), [str(wav)])


class TestWatcherSpeechPass(AudioTestCase):
    def test_saved_recording_is_transcribed_in_the_background(self):
        wav = self.make_wav("voice note")
        watcher = RealTimeFileWatcher(self.engine, [str(self.root)], [".wav"])

        watcher.notify_created_or_modified(str(wav))
        watcher.flush_ready_events(force=True)
        watcher._speech_thread.join(timeout=10)

        self.assertEqual(self.transcribed, [str(wav)])
        self.assertEqual(self.search_paths("quarterly budget"), [str(wav)])

    def test_saved_recording_waits_when_speech_is_off(self):
        wav = self.make_wav("voice note")
        watcher = RealTimeFileWatcher(self.engine, [str(self.root)], [".wav"])

        with mock.patch("smartlex.core.watcher.get_asr_engine_id", return_value=""):
            watcher.notify_created_or_modified(str(wav))
            watcher.flush_ready_events(force=True)

        self.assertIsNone(watcher._speech_thread)
        self.assertEqual(self.engine.catalog.get_asr_engines(), {str(wav): ""})


class FakeSegment:
    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text


class FakeWhisper:
    """Stands in for the speech model, with the calls it is used through."""

    def __init__(self, detected_language="en"):
        self.model = mock.Mock()
        self.model.detect_language.return_value = (detected_language, 0.9, [])

    def transcribe(self, path, **options):
        segments = [
            FakeSegment(0.0, 50.0, " hello there "),
            FakeSegment(50.0, 60.0, "  "),
            FakeSegment(70.0, 100.0, "goodbye"),
        ]
        self.chunk_length = options["chunk_length"]
        return iter(segments), types.SimpleNamespace(duration=100.0, language=options["language"])


class TestWhisperBackend(unittest.TestCase):
    def setUp(self):
        register_asr_backend(None)
        retry_failed_asr_model()
        self.whisper = FakeWhisper()
        self.settings = {"ASR_ENABLED": True, "ASR_MODEL": "small", "ASR_LANGUAGE": ""}
        fake_package = types.ModuleType("faster_whisper")
        fake_package.decode_audio = mock.Mock(return_value=[0.0])
        self.fake_av = mock.MagicMock()
        self.fake_av.open.return_value.__enter__.return_value.streams.audio = ["track"]
        for patcher in (
            mock.patch.dict(sys.modules, {"faster_whisper": fake_package, "av": self.fake_av}),
            mock.patch.object(media_extractors, "_get_whisper_pipeline", return_value=self.whisper),
            mock.patch.object(media_extractors, "_installed_faster_whisper_version", return_value="1.0"),
            mock.patch.object(media_extractors, "load_config", return_value=self.settings),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_transcript_has_timestamps_and_skips_empty_segments(self):
        self.assertEqual(run_audio_asr("a.wav"), "[00:00] hello there\n[01:10] goodbye")

    def test_cancel_returns_none_instead_of_a_partial_transcript(self):
        self.assertIsNone(run_audio_asr("a.wav", should_cancel=lambda: True))

    def test_progress_is_reported_within_a_file(self):
        reported = []
        run_audio_asr("a.wav", on_progress=reported.append)
        self.assertEqual(reported[0], 0.5)
        self.assertEqual(reported[-1], 1.0)

    def test_decoder_failure_is_not_reported_as_no_speech(self):
        with mock.patch.object(FakeWhisper, "transcribe", side_effect=RuntimeError("bad file")):
            self.assertIsNone(run_audio_asr("a.wav"))

    def test_engine_id_names_the_model_and_a_forced_language(self):
        self.assertEqual(get_asr_engine_id(), "faster-whisper-1.0-small")
        self.settings["ASR_LANGUAGE"] = "hi"
        self.assertEqual(get_asr_engine_id(), "faster-whisper-1.0-small-hi")

    def test_detected_hindi_uses_short_chunks_and_english_does_not(self):
        run_audio_asr("a.wav")
        self.assertIsNone(self.whisper.chunk_length)

        self.whisper.model.detect_language.return_value = ("hi", 0.9, [])
        run_audio_asr("a.wav")
        self.assertEqual(self.whisper.chunk_length, media_extractors.SHORT_CHUNK_SECONDS)

    def test_video_without_sound_counts_as_no_speech(self):
        self.fake_av.open.return_value.__enter__.return_value.streams.audio = []
        self.assertEqual(run_audio_asr("silent.mp4"), "")
        sys.modules["faster_whisper"].decode_audio.assert_not_called()

    def test_forced_language_skips_detection(self):
        self.settings["ASR_LANGUAGE"] = "hi"
        run_audio_asr("a.wav")
        self.whisper.model.detect_language.assert_not_called()
        self.assertEqual(self.whisper.chunk_length, media_extractors.SHORT_CHUNK_SECONDS)


class TestSpeechIsOptIn(unittest.TestCase):
    def setUp(self):
        register_asr_backend(None)
        retry_failed_asr_model()

    def test_no_engine_and_no_transcript_until_enabled(self):
        with mock.patch.object(media_extractors, "_installed_faster_whisper_version", return_value="1.0"), \
                mock.patch.object(media_extractors, "load_config", return_value=dict(config.DEFAULT_CONFIG)), \
                mock.patch.object(media_extractors, "_transcribe_with_whisper") as transcribe:
            self.assertEqual(get_asr_engine_id(), "")
            self.assertIsNone(run_audio_asr("a.wav"))
        transcribe.assert_not_called()

    def test_failed_model_load_stops_the_engine_until_retried(self):
        broken = types.ModuleType("faster_whisper")
        broken.WhisperModel = mock.Mock(side_effect=OSError("no network"))
        broken.BatchedInferencePipeline = mock.Mock()
        settings = dict(config.DEFAULT_CONFIG, ASR_ENABLED=True, ASR_MODEL="broken-model")
        with mock.patch.dict(sys.modules, {"faster_whisper": broken}), \
                mock.patch.object(media_extractors, "_installed_faster_whisper_version", return_value="1.0"), \
                mock.patch.object(media_extractors, "load_config", return_value=settings):
            self.assertFalse(prepare_asr_model())
            self.assertEqual(get_asr_engine_id(), "")
            retry_failed_asr_model()
            self.assertEqual(get_asr_engine_id(), "faster-whisper-1.0-broken-model")

    def test_saved_setting_keeps_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "config.json"
            config_file.write_text(json.dumps({"NUM_PROCESSES": 3}), encoding="utf-8")
            with mock.patch.object(config, "CONFIG_FILE", config_file):
                config.save_user_setting("ASR_ENABLED", True)
                loaded = config.load_config()
        self.assertTrue(loaded["ASR_ENABLED"])
        self.assertEqual(loaded["NUM_PROCESSES"], 3)


class TestPlayFromTimestamp(unittest.TestCase):
    def test_uses_last_timestamp_before_the_matched_word(self):
        snippet = "[00:10] first line [01:02:03] the budget was approved [01:02:30] next"
        self.assertEqual(find_playback_start(snippet, ["budget"]), 3723)

    def test_ignores_the_duration_in_a_metadata_tag(self):
        snippet = "[Audio WAV 16000Hz 1ch [03:30]] [00:05] the budget"
        self.assertEqual(find_playback_start(snippet, ["budget"]), 5)
        self.assertIsNone(find_playback_start("[Audio WAV 1ch [03:30]] budget", ["budget"]))

    def test_player_commands(self):
        self.assertEqual(build_play_command("/usr/bin/mpv", "a.mp3", 42), ["/usr/bin/mpv", "--start=42", "a.mp3"])
        self.assertEqual(build_play_command("/usr/bin/vlc", "a.mp3", 42), ["/usr/bin/vlc", "--start-time=42", "a.mp3"])


class TestAsrCatalogStorage(AudioTestCase):
    def test_asr_engine_is_saved_per_document(self):
        self.engine.add_documents_batch(
            [("/a.wav", 1, 10, "hash-a", "hello")], asr_engine="whisper-small"
        )
        self.engine.add_or_update_document("/b.wav", "", 1, 10, content_hash="hash-b")

        self.assertEqual(
            self.engine.catalog.get_asr_engines(), {"/a.wav": "whisper-small", "/b.wav": ""}
        )

    def test_transcripts_are_cached_by_content_and_engine(self):
        catalog = self.engine.catalog
        self.assertIsNone(catalog.get_transcript("hash-a", "whisper-small"))

        catalog.save_transcript("hash-a", "whisper-small", "[00:05] hello there")
        catalog.save_transcript("hash-silent", "whisper-small", "")

        self.assertEqual(catalog.get_transcript("hash-a", "whisper-small"), "[00:05] hello there")
        self.assertEqual(catalog.get_transcript("hash-silent", "whisper-small"), "")
        self.assertIsNone(catalog.get_transcript("hash-a", "whisper-turbo"))

    def test_catalog_created_before_asr_tracking_is_upgraded(self):
        db_path = self.root / "legacy.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE documents (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, "
            "file_size INTEGER NOT NULL, content_hash TEXT NOT NULL, compressed_text BLOB, "
            "updated_at REAL NOT NULL, ocr_engine TEXT NOT NULL DEFAULT '')"
        )
        conn.execute("INSERT INTO documents VALUES ('/x.mp3', 1, 1, 'h', NULL, 0, '')")
        conn.commit()
        conn.close()

        catalog = CatalogDB(str(db_path))
        self.assertEqual(catalog.get_asr_engines(), {"/x.mp3": ""})
        self.assertIsNone(catalog.get_transcript("h", "whisper-small"))


if __name__ == "__main__":
    unittest.main()
