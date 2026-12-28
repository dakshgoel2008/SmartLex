"""Audio search tests: the background speech pass, its cache, and the catalog columns it uses."""

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np
from media_samples import (
    LYRICS,
    MPEG_AUDIO,
    described_text,
    flac,
    id3_frame,
    id3_tag,
    m4a,
    text_frame,
    video_with_subtitles,
    vorbis_comments,
)
from smartlex.core import config, fast_speech, media_extractors, processor
from smartlex.core.catalog import CatalogDB
from smartlex.core.files import write_path_list
from smartlex.core.media_extractors import (
    get_asr_engine_id,
    prepare_asr_model,
    register_asr_backend,
    retry_failed_asr_model,
    run_audio_asr,
)
from smartlex.core.native_engine import SmartLexEngine
from smartlex.core.processor import process_all_batches
from smartlex.core.recording import RecordingPart
from smartlex.core.watcher import RealTimeFileWatcher
from smartlex.gui.file_actions import build_play_command
from smartlex.gui.result_formatting import find_playback_start


def write_song(path: Path, title: str, lyrics: str = "") -> Path:
    frames = id3_frame(b"TIT2", text_frame(title))
    if lyrics:
        frames += id3_frame(b"USLT", described_text(lyrics))
    path.write_bytes(id3_tag(frames) + MPEG_AUDIO)
    return path


def song_samples(seconds: float):
    """Steady loud sound, as music is to the loudness measure."""
    t = np.arange(int(seconds * fast_speech.SAMPLE_RATE)) / fast_speech.SAMPLE_RATE
    return (0.1 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)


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
        write_path_list(batch_file, [str(p) for p in paths])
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

    def test_recordings_are_not_transcribed_again_for_a_patch_release_of_the_engine(self):
        meeting = self.make_wav("meeting")
        with mock.patch.object(processor, "get_asr_engine_id", return_value="faster-whisper-1.2-small"):
            self.sync([meeting])
            # As SmartLex saved it before 2.3, with the patch release in the name
            with self.engine.catalog._connect() as conn:
                conn.execute("UPDATE documents SET asr_engine = 'faster-whisper-1.2.1-small'")
                conn.execute("UPDATE transcripts SET asr_engine = 'faster-whisper-1.2.1-small'")
            copy = self.make_wav("meeting copy")
            self.sync([meeting, copy])
        self.assertEqual(self.transcribed, [str(meeting)])
        self.assertEqual(sorted(self.search_paths("quarterly budget")), sorted([str(meeting), str(copy)]))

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


requires_pyav = unittest.skipUnless(importlib.util.find_spec("av"), "PyAV writes the videos")


@requires_pyav
class TestSubtitlesInsideVideos(AudioTestCase):
    """Subtitles inside a video give its words, so it is not transcribed."""

    LINES = [(2000, "welcome to the planning meeting"), (65_000, "the quarterly budget")]

    def test_videos_with_subtitles_inside_are_not_transcribed(self):
        for name in ("talk.mkv", "talk.mp4"):
            with self.subTest(name=name):
                video = video_with_subtitles(self.root / name, [(self.LINES, False)], seconds=66)
                self.sync([video])
                self.assertEqual(self.transcribed, [])
                self.assertEqual(self.search_paths('"planning meeting"'), [str(video)])
                hits = self.engine.search("quarterly budget")
                self.assertTrue(hits[0]["snippet"].startswith("[01:05] the quarterly budget"), hits[0]["snippet"])
                self.assertEqual(self.engine.catalog.get_asr_engines()[str(video)], "custom")

                self.sync([video])
                self.assertEqual(self.transcribed, [])

    def test_a_forced_track_alone_does_not_give_the_words(self):
        video = video_with_subtitles(self.root / "film.mkv", [([(1000, "Bonjour")], True)])
        both = video_with_subtitles(
            self.root / "both.mkv", [([(1000, "Bonjour")], True), ([(1000, "hello everyone")], False)]
        )
        self.sync([video, both])
        self.assertEqual(self.transcribed, [str(video)])
        self.assertEqual(self.search_paths("hello"), [str(both)])
        self.assertEqual(self.search_paths("bonjour"), [])

    def test_lines_lose_their_styles(self):
        video = video_with_subtitles(
            self.root / "styled.mkv", [([(1000, "<i>quoted</i> words"), (2000, "budget<b>ary</b> talk")], False)]
        )
        self.assertEqual(
            media_extractors.read_subtitle_tracks(str(video)), "[00:01] quoted words\n[00:02] budgetary talk"
        )

    def test_a_cut_off_video_keeps_the_lines_before_the_cut(self):
        lines = [(1000 * second, f"line {second}") for second in range(1, 60)]
        video = video_with_subtitles(self.root / "long.mkv", [(lines, False)], seconds=60)
        data = video.read_bytes()
        video.write_bytes(data[: len(data) // 2])
        found = media_extractors.read_subtitle_tracks(str(video)).splitlines()
        self.assertTrue(found and found == [f"[00:{second:02d}] line {second}" for second in range(1, len(found) + 1)])

    def test_videos_without_subtitles_and_damaged_files_have_none(self):
        silent = video_with_subtitles(self.root / "silent.mkv", [])
        damaged = self.root / "damaged.mkv"
        damaged.write_bytes(b"\x1a\x45\xdf\xa3" + bytes(range(256)) * 40)
        for path in (silent, damaged, self.root / "missing.mkv"):
            with self.subTest(path=path.name):
                self.assertEqual(media_extractors.read_subtitle_tracks(str(path)), "")
        self.sync([silent, damaged])
        self.assertEqual(sorted(self.transcribed), sorted([str(silent), str(damaged)]))

    def test_reading_the_subtitles_inside_is_noted_for_crashes(self):
        video = video_with_subtitles(self.root / "talk.mkv", [(self.LINES, False)])
        with mock.patch.object(processor, "get_asr_engine_id", return_value=""):
            self.sync([video])

        class Crash(BaseException):
            """Stands in for the sudden end of the process."""

        with mock.patch.object(CatalogDB, "forget_interrupted_reads"), mock.patch.object(
            media_extractors, "read_subtitle_tracks", side_effect=Crash
        ), self.assertRaises(Crash):
            self.sync([video])
        self.assertEqual(self.engine.catalog.get_interrupted_reads(), {str(video): 1})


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
    def __init__(self, start, end, text, no_speech_prob=0.1, avg_logprob=-0.3):
        self.start, self.end, self.text = start, end, text
        self.no_speech_prob, self.avg_logprob = no_speech_prob, avg_logprob


class FakeWhisper:
    """Stands in for the speech model, with the calls it is used through."""

    def __init__(self, detected_language="en"):
        self.model = mock.Mock()
        self.model.detect_language.return_value = (detected_language, 0.9, [])

    segments = [
        FakeSegment(0.0, 50.0, " hello there "),
        FakeSegment(50.0, 60.0, "  "),
        FakeSegment(70.0, 100.0, "goodbye"),
    ]

    def transcribe(self, path, **options):
        segments = self.segments
        self.options = options
        self.chunk_length = options.get("chunk_length")
        return iter(segments), types.SimpleNamespace(duration=100.0, language=options["language"])


class TestWhisperBackend(unittest.TestCase):
    def setUp(self):
        register_asr_backend(None)
        retry_failed_asr_model()
        self.whisper = FakeWhisper()
        self.settings = {"ASR_ENABLED": True, "ASR_MODEL": "small", "ASR_LANGUAGE": ""}
        fake_package = types.ModuleType("faster_whisper")
        self.parts = [RecordingPart(0.0, [0.0])]
        for patcher in (
            mock.patch.dict(sys.modules, {"faster_whisper": fake_package}),
            mock.patch.object(media_extractors, "read_parts", side_effect=lambda path: iter(self.parts)),
            mock.patch.object(media_extractors, "get_duration", return_value=100.0),
            mock.patch.object(media_extractors, "is_damaged_file", return_value=False),
            mock.patch.object(media_extractors, "_get_whisper_pipeline", return_value=self.whisper),
            mock.patch.object(fast_speech, "find_speech", return_value=[]),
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
        self.parts = []
        self.assertEqual(run_audio_asr("silent.mp4"), "")

    def test_later_parts_of_a_long_recording_keep_their_times(self):
        self.parts = [RecordingPart(0.0, [0.0]), RecordingPart(1800.0, [0.0])]
        self.assertEqual(
            run_audio_asr("long.wav"),
            "[00:00] hello there\n[01:10] goodbye\n[30:00] hello there\n[31:10] goodbye",
        )

    def test_damaged_file_is_not_tried_again_at_every_start(self):
        with mock.patch.object(media_extractors, "read_parts", side_effect=ValueError("invalid data")):
            self.assertIsNone(run_audio_asr("a.wav"))
            media_extractors.is_damaged_file.return_value = True
            self.assertEqual(run_audio_asr("a.wav"), "")

    def test_forced_language_skips_detection(self):
        self.settings["ASR_LANGUAGE"] = "hi"
        run_audio_asr("a.wav")
        self.whisper.model.detect_language.assert_not_called()
        self.assertEqual(self.whisper.chunk_length, media_extractors.SHORT_CHUNK_SECONDS)

    def sing(self):
        """A 37-second song in which speech detection finds one second of voice."""
        self.parts = [RecordingPart(0.0, song_samples(37))]
        voice = [{"start": 12 * fast_speech.SAMPLE_RATE, "end": 13 * fast_speech.SAMPLE_RATE}]
        fast_speech.find_speech.return_value = voice
        self.whisper.segments = [
            FakeSegment(0.0, 10.0, "sung words"),
            FakeSegment(10.0, 20.0, "Thank you.", no_speech_prob=0.9, avg_logprob=-1.2),
            FakeSegment(20.0, 30.0, "quiet line", no_speech_prob=0.9, avg_logprob=-0.5),
            FakeSegment(30.0, 37.0, "unsure line", no_speech_prob=0.3, avg_logprob=-1.5),
        ]

    def test_song_is_transcribed_in_pieces_without_what_whisper_made_up(self):
        self.sing()
        self.assertEqual(run_audio_asr("song.mp3"), "[00:00] sung words\n[00:20] quiet line\n[00:30] unsure line")
        self.assertEqual(
            self.whisper.options["clip_timestamps"],
            [{"start": 0.0, "end": 10.0}, {"start": 10.0, "end": 20.0}, {"start": 20.0, "end": 30.0},
             {"start": 30.0, "end": 37.0}],
        )
        # The language is told from the voice alone, not from the music.
        (sample,), options = self.whisper.model.detect_language.call_args
        self.assertEqual((len(sample), options), (fast_speech.SAMPLE_RATE, {}))

    def test_song_in_a_chosen_language_skips_detection(self):
        self.sing()
        self.settings["ASR_LANGUAGE"] = "hi"
        run_audio_asr("song.mp3")
        self.whisper.model.detect_language.assert_not_called()
        self.assertEqual(self.whisper.options["language"], "hi")

    def test_no_pieces_are_never_handed_to_whisper(self):
        # Whisper would transcribe the whole recording if it got no pieces.
        pipeline = mock.Mock()
        self.assertEqual(list(media_extractors._transcribe_music(pipeline, song_samples(5), [], [], "")), [])
        pipeline.transcribe.assert_not_called()


class TestFastSpeech(unittest.TestCase):
    """The choice of model and the transcript, with the models themselves replaced."""

    def setUp(self):
        register_asr_backend(None)
        retry_failed_asr_model()
        self.settings = {"ASR_ENABLED": True, "ASR_MODEL": config.FAST_SPEECH, "ASR_LANGUAGE": ""}
        self.detected_language = "en"
        self.loaded = []
        # Five one-second segments, ten seconds apart: more than one batch.
        self.spans = [
            {"start": s * fast_speech.SAMPLE_RATE, "end": (s + 1) * fast_speech.SAMPLE_RATE}
            for s in range(0, 50, 10)
        ]
        fake_package = types.ModuleType("faster_whisper")
        self.samples = [0.0] * 50 * fast_speech.SAMPLE_RATE
        for patcher in (
            mock.patch.dict(sys.modules, {"faster_whisper": fake_package}),
            mock.patch.object(
                media_extractors, "read_parts", side_effect=lambda path: iter([RecordingPart(0.0, self.samples)])
            ),
            mock.patch.object(media_extractors, "get_duration", return_value=50.0),
            mock.patch.object(fast_speech, "is_installed", return_value=True),
            mock.patch.object(fast_speech, "find_speech", side_effect=lambda audio: self.spans),
            mock.patch.object(
                fast_speech, "_detect_language", side_effect=lambda audio, spans: self.detected_language
            ),
            mock.patch.object(fast_speech, "_load_recognizer", side_effect=self.load_recognizer),
            mock.patch.object(fast_speech, "_load_language_detector"),
            mock.patch.object(media_extractors, "load_config", return_value=self.settings),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def load_recognizer(self, model):
        self.loaded.append(model)
        recognizer = mock.Mock()
        recognizer.recognize.side_effect = self.recognize
        return recognizer

    def recognize(self, clips, sample_rate):
        self.clip_seconds = getattr(self, "clip_seconds", []) + [len(clip) / sample_rate for clip in clips]
        return ["hello"] * len(clips)

    def test_every_segment_gets_its_own_timestamp(self):
        self.assertEqual(
            run_audio_asr("a.wav"),
            "[00:00] hello\n[00:10] hello\n[00:20] hello\n[00:30] hello\n[00:40] hello",
        )

    def test_song_is_transcribed_in_pieces_of_all_its_sound(self):
        self.samples = song_samples(37)
        self.spans = [{"start": 12 * fast_speech.SAMPLE_RATE, "end": 13 * fast_speech.SAMPLE_RATE}]
        self.assertEqual(run_audio_asr("song.mp3"), "[00:00] hello\n[00:10] hello\n[00:20] hello\n[00:30] hello")
        self.assertEqual(self.clip_seconds, [10, 10, 10, 7])
        # The language is told from the voice, not from the music before it.
        self.assertEqual(fast_speech._detect_language.call_args.args[1], self.spans)

    def test_talk_over_quiet_pauses_keeps_what_speech_detection_found(self):
        self.samples = song_samples(50)
        self.spans = [{"start": 0, "end": 50 * fast_speech.SAMPLE_RATE}]
        self.assertEqual(run_audio_asr("talk.mp3"), "[00:00] hello")
        self.assertEqual(self.clip_seconds, [50])

    def test_music_without_any_voice_loads_no_model(self):
        self.samples = song_samples(37)
        self.spans = []
        self.assertEqual(run_audio_asr("instrumental.mp3"), "")
        self.assertEqual(self.loaded, [])

    def test_detected_language_picks_the_model(self):
        for language, model in (
            ("en", fast_speech.EUROPEAN_MODEL),
            ("hi", fast_speech.HINDI_MODEL),
            ("ur", fast_speech.HINDI_MODEL),
        ):
            self.loaded.clear()
            self.detected_language = language
            run_audio_asr("a.wav")
            self.assertEqual(self.loaded, [model])

    def test_chosen_language_skips_detection(self):
        self.settings["ASR_LANGUAGE"] = "hi"
        run_audio_asr("a.wav")
        self.assertEqual(self.loaded, [fast_speech.HINDI_MODEL])
        fast_speech._detect_language.assert_not_called()

    def test_unsupported_language_is_skipped_instead_of_misheard(self):
        self.detected_language = "ja"
        self.assertEqual(run_audio_asr("a.wav"), "")
        self.assertEqual(self.loaded, [])

    def test_recording_without_speech_loads_no_model(self):
        self.spans = []
        self.assertEqual(run_audio_asr("a.wav"), "")
        self.assertEqual(self.loaded, [])
        fast_speech._detect_language.assert_not_called()

    def test_cancel_returns_none_instead_of_a_partial_transcript(self):
        answers = iter([False, False, True])
        self.assertIsNone(run_audio_asr("a.wav", should_cancel=lambda: next(answers)))

    def test_engine_id_changes_with_the_language(self):
        self.assertEqual(get_asr_engine_id(), fast_speech.ENGINE_ID)
        self.settings["ASR_LANGUAGE"] = "hi"
        self.assertEqual(get_asr_engine_id(), f"{fast_speech.ENGINE_ID}-hi")

    def test_failed_download_stops_the_engine_until_retried(self):
        with mock.patch.object(fast_speech, "prepare", side_effect=OSError("no network")):
            self.assertFalse(prepare_asr_model())
        self.assertEqual(get_asr_engine_id(), "")
        retry_failed_asr_model()
        self.assertTrue(prepare_asr_model())
        self.assertEqual(get_asr_engine_id(), fast_speech.ENGINE_ID)

    def test_missing_package_means_no_engine(self):
        fast_speech.is_installed.return_value = False
        self.assertEqual(get_asr_engine_id(), "")


@unittest.skipUnless(sys.platform == "linux", "thread priorities are set on Linux only")
class TestSpeechPriority(AudioTestCase):
    def test_only_the_transcribing_thread_gets_a_low_priority(self):
        before = os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
        priorities = []
        register_asr_backend(
            lambda path: priorities.append(os.getpriority(os.PRIO_PROCESS, threading.get_native_id())) or "hi"
        )
        sync = threading.Thread(target=self.sync, args=([self.make_wav("meeting")],))
        sync.start()
        sync.join()
        self.assertEqual(priorities, [10])
        self.assertEqual(os.getpriority(os.PRIO_PROCESS, threading.get_native_id()), before)


class TestTimestampsInTheIndex(AudioTestCase):
    def test_phrase_spoken_across_two_lines_is_found(self):
        transcript = "[Audio WAV 16000Hz]\n[00:05] the quarterly\n[01:02:08] budget was approved"
        self.engine.add_documents_batch([("/a.wav", 1, 10, "hash-a", transcript)])

        hits = self.engine.search('"quarterly budget"')
        self.assertEqual([hit["path"] for hit in hits], ["/a.wav"])
        self.assertIn("[00:05]", hits[0]["snippet"])
        self.assertEqual(self.engine.catalog.get_document_text("/a.wav"), transcript)

    def test_times_in_other_files_stay_searchable(self):
        self.engine.add_documents_batch([("/chat.txt", 1, 10, "hash-b", "[09:47] see you there")])
        self.assertEqual(self.search_paths("47"), ["/chat.txt"])

    def test_phrases_still_match_after_a_rebuild_from_the_catalog(self):
        wav = self.make_wav("meeting")
        self.engine.add_documents_batch(
            [(str(wav), 1, 10, "hash-a", "[00:05] the quarterly\n[00:08] budget")]
        )
        rebuilt = SmartLexEngine(self.engine.index_file, self.engine.catalog.db_path)
        rebuilt.restore_missing_documents()
        self.assertEqual([hit["path"] for hit in rebuilt.search('"quarterly budget"')], [str(wav)])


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

    def test_starts_at_the_word_not_inside_another_word(self):
        self.assertEqual(find_playback_start("[00:05] a person spoke [00:09] so we start", ["so"]), 9)

    def test_numbers_in_timestamps_are_not_spoken_words(self):
        self.assertEqual(find_playback_start("[00:18] intro [01:00] I was 18 then", ["18"]), 60)

    def test_player_commands(self):
        # A second early, as times are rounded; mpv shows a window, so a song can be stopped.
        self.assertEqual(
            build_play_command("/usr/bin/mpv", "a.mp3", 42),
            ["/usr/bin/mpv", "--player-operation-mode=pseudo-gui", "--start=41", "a.mp3"],
        )
        self.assertEqual(build_play_command("/usr/bin/vlc", "a.mp3", 42), ["/usr/bin/vlc", "--start-time=41", "a.mp3"])
        self.assertEqual(build_play_command("/usr/bin/vlc", "a.mp3", 0), ["/usr/bin/vlc", "--start-time=0", "a.mp3"])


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


class TestSongsWithLyrics(AudioTestCase):
    def test_song_with_lyrics_is_not_transcribed_and_needs_no_speech_model(self):
        song = write_song(self.root / "harbour.mp3", "Harbour Song", LYRICS)

        with mock.patch.object(processor, "prepare_asr_model", wraps=prepare_asr_model) as prepare:
            self.sync([song])

        prepare.assert_not_called()
        self.assertEqual(self.transcribed, [])
        self.assertEqual(self.search_paths("very last line zebra"), [str(song)])
        self.assertEqual(self.engine.catalog.get_asr_engines(), {str(song): "custom"})

    def test_speech_model_is_loaded_once_for_the_files_that_need_it(self):
        song = write_song(self.root / "harbour.mp3", "Harbour Song", LYRICS)
        first, second = self.make_wav("first"), self.make_wav("second", seconds=2)

        with mock.patch.object(processor, "prepare_asr_model", wraps=prepare_asr_model) as prepare:
            self.sync([song, first, second])

        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(self.transcribed, [str(first), str(second)])


class TestRecordingsReadAgain(AudioTestCase):
    def test_recording_read_again_keeps_its_transcript(self):
        wav = self.make_wav("meeting")
        self.sync([wav])
        os.utime(wav, (2_000_000_000, 2_000_000_000))  # saved again without changes

        # Speech is turned off now, so the transcript could not be made again.
        with mock.patch.object(processor, "get_asr_engine_id", return_value=""):
            self.sync([wav])

        self.assertEqual(self.search_paths("quarterly budget"), [str(wav)])
        self.assertEqual(self.transcribed, [str(wav)])
        self.assertEqual(self.engine.catalog.get_asr_engines(), {str(wav): "custom"})

    def test_failed_model_load_is_not_blamed_on_the_recording(self):
        wav = self.make_wav("meeting")
        with mock.patch.object(processor, "get_asr_engine_id", return_value=""):
            self.sync([wav])

        class Crash(BaseException):
            """Stands in for the sudden end of the process, such as when memory runs out."""

        # After a real crash nothing would remove the notes about files being read.
        with mock.patch.object(CatalogDB, "forget_interrupted_reads"):
            with mock.patch.object(processor, "prepare_asr_model", side_effect=Crash), self.assertRaises(Crash):
                self.sync([wav])
            self.assertEqual(self.engine.catalog.get_interrupted_reads(), {})

            with mock.patch.object(processor, "run_audio_asr", side_effect=Crash), self.assertRaises(Crash):
                self.sync([wav])
            self.assertEqual(self.engine.catalog.get_interrupted_reads(), {str(wav): 1})


class TestUpdateFromOlderVersions(AudioTestCase):
    """Versions before 2.3 misread many tags. After the update, those recordings are read once more."""

    transcript = "[00:05] the quarterly budget was approved"

    def save_as_before(self, path: Path, old_text: str) -> None:
        """Saves the text an older version read, with the transcript it made."""
        mtime_ns, file_size = CatalogDB.stat_file(str(path))
        content_hash = CatalogDB.compute_file_hash(str(path))
        self.engine.catalog.save_transcript(content_hash, "custom", self.transcript)
        record = (str(path), mtime_ns, file_size, content_hash, f"{old_text}\n{self.transcript}")
        self.engine.add_documents_batch([record], asr_engine="custom")

    def test_recordings_with_misread_tags_are_read_again_without_transcribing(self):
        song = self.root / "harbour.flac"
        song.write_bytes(flac([(4, vorbis_comments([("TITLE", "Harbour Song"), ("LYRICS", LYRICS)]))]))
        talk = self.root / "talk.m4a"
        talk.write_bytes(m4a([(b"\xa9nam", "Board Talk")]))
        clean = write_song(self.root / "clean.mp3", "Clean Song")
        # Lyrics were cut at the first line, and a duration was taken for a place to play from.
        self.save_as_before(song, "Title: Harbour Song\nLyrics: first line about the harbour")
        self.save_as_before(talk, "Duration: [02:19]\nTitle: Board Talk")
        self.save_as_before(clean, "Title: Clean Song")
        conn = sqlite3.connect(self.engine.catalog.db_path)
        conn.execute("PRAGMA user_version = 3")
        conn.close()

        with mock.patch.object(processor, "_extract_contents", wraps=processor._extract_contents) as extract:
            self.sync([song, talk, clean])

        self.assertEqual(sorted(call.args[0] for call in extract.call_args_list), [str(song), str(talk)])
        self.assertEqual(self.transcribed, [])
        self.assertEqual(self.search_paths("very last line zebra"), [str(song)])
        self.assertEqual(self.search_paths("duration"), [])
        # Lyrics are more accurate than a transcript of a song; the talk keeps its transcript.
        self.assertEqual(sorted(self.search_paths("quarterly budget")), [str(clean), str(talk)])
        self.assertEqual(set(self.engine.catalog.get_asr_engines().values()), {"custom"})

        with mock.patch.object(processor, "_extract_contents", wraps=processor._extract_contents) as extract:
            self.sync([song, talk, clean])
        extract.assert_not_called()

    @requires_pyav
    def test_videos_transcribed_before_2_3_1_are_read_for_their_subtitles_once(self):
        video = video_with_subtitles(self.root / "talk.mkv", [([(2000, "welcome to the planning meeting")], False)])
        plain = video_with_subtitles(self.root / "plain.mkv", [])
        self.save_as_before(video, "[Video MKV]")
        self.save_as_before(plain, "[Video MKV]")
        conn = sqlite3.connect(self.engine.catalog.db_path)
        conn.execute("PRAGMA user_version = 6")
        conn.close()

        with mock.patch.object(processor, "_extract_contents", wraps=processor._extract_contents) as extract:
            # Without speech-to-text, the video keeps its transcript.
            with mock.patch.object(processor, "get_asr_engine_id", return_value=""):
                self.sync([video, plain])
            self.assertEqual(sorted(self.search_paths("approved")), sorted([str(video), str(plain)]))

            self.sync([video, plain])
            self.assertEqual(self.transcribed, [])
            self.assertEqual(self.search_paths('"planning meeting"'), [str(video)])
            self.assertEqual(self.search_paths("approved"), [str(plain)])
            self.assertEqual(self.engine.catalog.get_asr_engines(), {str(video): "custom", str(plain): "custom"})

            self.sync([video, plain])
            self.assertEqual(self.transcribed, [])
        extract.assert_not_called()

    @requires_pyav
    def test_a_video_whose_old_transcript_comes_back_is_read_for_its_subtitles(self):
        video = video_with_subtitles(self.root / "talk.mkv", [([(2000, "welcome to the planning meeting")], False)])
        self.save_as_before(video, "[Video MKV]")
        self.sync([video])
        os.utime(video, ns=(1, 1))  # touched, not changed: its old transcript still fits it
        self.sync([video])
        self.assertEqual(self.transcribed, [])
        self.assertEqual(self.search_paths('"planning meeting"'), [str(video)])
        self.assertEqual(self.search_paths("approved"), [])


# The length of a recording is read with PyAV.
needs_audio_extra = unittest.skipUnless(importlib.util.find_spec("av"), "needs the [audio] extra")


class TestSongsTranscribedAgain(AudioTestCase):
    """Before 2.3, most singing was not transcribed. Recordings with few words are transcribed once more."""

    def save_transcript_from_2_2(self, path: Path, transcript: str) -> None:
        mtime_ns, file_size = CatalogDB.stat_file(str(path))
        content_hash = CatalogDB.compute_file_hash(str(path))
        self.engine.catalog.save_transcript(content_hash, "custom", transcript)
        record = (str(path), mtime_ns, file_size, content_hash, transcript)
        self.engine.add_documents_batch([record], asr_engine="custom")

    def set_reader_version(self, version: int) -> None:
        conn = sqlite3.connect(self.engine.catalog.db_path)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.close()

    @needs_audio_extra
    def test_recordings_with_few_words_a_minute_are_transcribed_again_once(self):
        song = self.make_wav("song", seconds=120)
        instrumental = self.make_wav("instrumental", seconds=30)
        talk = self.make_wav("talk", seconds=2)
        self.save_transcript_from_2_2(song, "[01:10] faded")
        self.save_transcript_from_2_2(instrumental, "")
        self.save_transcript_from_2_2(talk, "[00:00] we approved the plan for the new harbour")
        self.set_reader_version(4)

        self.sync([song, instrumental, talk])
        self.assertEqual(self.transcribed, [str(instrumental), str(song)])
        self.assertEqual(sorted(self.search_paths("quarterly budget")), [str(instrumental), str(song)])
        self.assertEqual(self.search_paths("faded"), [])
        self.assertEqual(self.search_paths("harbour"), [str(talk)])
        self.assertEqual(set(self.engine.catalog.get_asr_engines().values()), {"custom"})

        self.sync([song, instrumental, talk])
        self.assertEqual(len(self.transcribed), 2)

    @needs_audio_extra
    def test_line_timestamps_are_not_counted_as_words(self):
        song = self.make_wav("song", seconds=60)
        # 40 words in a minute, or 80 if each timestamp counted as a word.
        self.save_transcript_from_2_2(song, "\n".join(f"[00:{second:02}] oh" for second in range(40)))
        self.set_reader_version(4)
        self.sync([song])
        self.assertEqual(self.transcribed, [str(song)])

    @needs_audio_extra
    def test_copies_are_transcribed_again_once(self):
        song = self.make_wav("song", seconds=60)
        copy = self.root / "copy.wav"
        copy.write_bytes(song.read_bytes())
        self.save_transcript_from_2_2(song, "")
        self.save_transcript_from_2_2(copy, "")
        self.set_reader_version(4)
        self.sync([song, copy])
        self.assertEqual(len(self.transcribed), 1)
        self.assertEqual(sorted(self.search_paths("quarterly budget")), [str(copy), str(song)])

    @needs_audio_extra
    def test_copy_is_transcribed_again_when_the_other_copy_is_gone(self):
        gone = self.make_wav("gone", seconds=60)
        song = self.root / "song.wav"
        song.write_bytes(gone.read_bytes())
        self.save_transcript_from_2_2(gone, "")
        self.save_transcript_from_2_2(song, "")
        gone.unlink()
        self.set_reader_version(4)
        self.sync([song])
        self.assertEqual(self.transcribed, [str(song)])

    def test_transcripts_of_files_no_longer_indexed_are_dropped(self):
        talk = self.make_wav("talk", seconds=2)
        self.save_transcript_from_2_2(talk, "[00:00] we approved the plan for the new harbour")
        self.engine.catalog.save_transcript("gone-song", "custom", "[00:30] faded")
        self.set_reader_version(4)
        self.sync([talk])
        self.assertIsNone(self.engine.catalog.get_transcript("gone-song", "custom"))
        self.assertEqual(self.transcribed, [])

    def test_recordings_that_cannot_be_opened_keep_their_transcript(self):
        cloud = self.make_wav("cloud", seconds=60)
        damaged = self.root / "damaged.wav"
        damaged.write_bytes(b"RIFF" + os.urandom(4000))
        deleted = self.make_wav("deleted", seconds=60)
        for path in (cloud, damaged, deleted):
            self.save_transcript_from_2_2(path, "")
        deleted.unlink()
        self.set_reader_version(4)

        is_cloud = lambda path: path == str(cloud)
        with mock.patch.object(processor, "is_online_only", side_effect=is_cloud), mock.patch.object(
            processor, "get_duration", wraps=processor.get_duration
        ) as get_duration:
            self.sync([cloud, damaged])

        self.assertNotIn(mock.call(str(cloud)), get_duration.call_args_list)
        self.assertEqual(self.transcribed, [])
        self.assertEqual(self.engine.catalog.get_asr_engines(), {str(cloud): "custom", str(damaged): "custom"})

    def test_recording_that_crashes_the_check_is_not_opened_at_every_start(self):
        song = self.make_wav("song", seconds=60)
        self.save_transcript_from_2_2(song, "")
        self.set_reader_version(4)

        class Crash(BaseException):
            """Stands in for the decoder ending the process."""

        with mock.patch.object(processor, "get_duration", side_effect=Crash), self.assertRaises(Crash):
            self.sync([song])
        with mock.patch.object(processor, "get_duration") as get_duration:
            self.sync([song])
        get_duration.assert_not_called()

    def test_nothing_is_transcribed_again_once_the_catalog_is_up_to_date(self):
        song = self.make_wav("song", seconds=60)
        self.save_transcript_from_2_2(song, "")
        self.set_reader_version(5)
        self.sync([song])
        self.assertEqual(self.transcribed, [])


if __name__ == "__main__":
    unittest.main()
