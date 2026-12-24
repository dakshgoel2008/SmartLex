"""Songs: speech detection finds little of the singing, so all the sound of a song is transcribed,
in short pieces cut at quiet moments."""

import unittest
from unittest import mock

import numpy as np

from smartlex.core import loud_parts
from smartlex.core.loud_parts import find_music_pieces, opening

RATE = loud_parts.SAMPLE_RATE


def tone(seconds: float, db: float = -20.0) -> np.ndarray:
    """A steady sound at a loudness of `db`."""
    t = np.arange(int(seconds * RATE)) / RATE
    return (10 ** (db / 20) * np.sqrt(2) * np.sin(2 * np.pi * 440 * t)).astype(np.float32)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * RATE), dtype=np.float32)


def span(start: float, end: float) -> dict:
    return {"start": int(start * RATE), "end": int(end * RATE)}


# A voice found in the first second of each song.
VOICE = [{"start": RATE // 2, "end": RATE}]


def seconds(pieces):
    return [(piece["start"] / RATE, piece["end"] / RATE) for piece in pieces]


class TestWhatIsTranscribed(unittest.TestCase):
    def test_talk_is_left_to_speech_detection(self):
        talk = np.concatenate([tone(8), silence(2), tone(8)])
        self.assertIsNone(find_music_pieces(talk, [span(0, 8.2), span(9.8, 18)]))

    def test_speech_over_music_is_transcribed_like_a_song(self):
        music = tone(20)
        # Speech detection finds 80% of the sound: music fills the pauses between sentences.
        self.assertEqual(seconds(find_music_pieces(music, [span(0, 8), span(10, 18)])), [(0, 10), (10, 20)])
        # A cough in a talk leaves it to speech detection.
        self.assertIsNone(find_music_pieces(music, [span(0, 9.5), span(10.5, 20)]))

    def test_silence_and_audio_too_short_to_measure_are_left_to_speech_detection(self):
        for audio in (silence(0), silence(0.05), silence(60)):
            self.assertIsNone(find_music_pieces(audio, []))
        self.assertIsNone(find_music_pieces(tone(0.05), [span(0, 0.05)]))

    def test_sound_without_any_voice_is_not_transcribed(self):
        noise = (np.random.default_rng(0).standard_normal(60 * RATE) * 0.1).astype(np.float32)
        self.assertIsNone(find_music_pieces(noise, []))
        self.assertIsNotNone(find_music_pieces(noise, VOICE))

    def test_constant_offset_is_not_sound(self):
        self.assertIsNone(find_music_pieces(np.full(20 * RATE, 0.5, dtype=np.float32), VOICE))
        self.assertEqual(seconds(find_music_pieces(tone(12) + 0.5, VOICE)), [(0, 12)])

    def test_quiet_speech_is_not_outweighed_by_a_click(self):
        audio = silence(30)
        audio[5 * RATE : 5 * RATE + 800] = 0.5
        self.assertIsNone(find_music_pieces(audio, [span(10, 12)]))

    def test_song_is_cut_at_its_quietest_moment(self):
        song = np.concatenate([tone(12), tone(0.1, db=-30), tone(12.9)])
        self.assertEqual(seconds(find_music_pieces(song, VOICE)), [(0, 12), (12, 25)])

    def test_endless_noise_becomes_short_pieces_that_cover_all_of_it(self):
        noise = (np.random.default_rng(1).standard_normal(600 * RATE) * 0.1).astype(np.float32)
        pieces = find_music_pieces(noise, VOICE)
        self.assertEqual(pieces[0]["start"], 0)
        self.assertEqual(pieces[-1]["end"], len(noise))
        for before, after in zip(pieces, pieces[1:]):
            self.assertEqual(before["end"], after["start"])
        for start, end in seconds(pieces):
            self.assertTrue(1 <= end - start <= 15, (start, end))

    def test_short_pauses_stay_inside_a_piece(self):
        song = np.concatenate([tone(3), silence(0.5), tone(3), silence(0.6), tone(3)])
        self.assertEqual(seconds(find_music_pieces(song, VOICE)), [(0, 6.5), (7.1, 10.1)])

    def test_short_sounds_are_left_out_unless_they_are_speech(self):
        song = np.concatenate([tone(5), silence(2), tone(0.5), silence(2), tone(0.5), silence(2)])
        self.assertEqual(seconds(find_music_pieces(song, VOICE)), [(0, 5)])
        self.assertEqual(seconds(find_music_pieces(song, [span(9.5, 10)])), [(0, 5), (9.5, 10)])

    def test_rest_after_a_cut_is_never_too_short_to_keep(self):
        song = np.concatenate([tone(14.9), tone(0.1, db=-30), tone(0.5)])
        pieces = seconds(find_music_pieces(song, VOICE))
        self.assertEqual(pieces[0][0], 0)
        self.assertEqual(pieces[-1][1], 15.5)
        self.assertTrue(all(end - start >= 1 for start, end in pieces), pieces)

    def test_sound_after_the_last_full_tenth_of_a_second_is_kept(self):
        song = np.concatenate([tone(10), tone(0.003)])
        self.assertEqual(find_music_pieces(song, VOICE)[-1]["end"], len(song))

    def test_loudness_measured_in_blocks_is_the_same_as_measured_at_once(self):
        audio = (np.random.default_rng(2).standard_normal(1_234_567) * 0.2).astype(np.float32)
        expected = loud_parts._levels(audio)
        with mock.patch.object(loud_parts, "BLOCK_STEPS", 7):
            np.testing.assert_array_equal(loud_parts._levels(audio), expected)
        self.assertEqual(len(expected), len(audio) // loud_parts.STEP)


class TestLanguageSample(unittest.TestCase):
    def test_first_spans_are_joined_until_30_seconds(self):
        audio = np.arange(100 * RATE)
        joined = opening(audio, [span(10, 30), span(40, 60), span(70, 90)])
        self.assertEqual(len(joined), 40 * RATE)
        self.assertEqual(joined[0], 10 * RATE)
        self.assertEqual(joined[20 * RATE], 40 * RATE)


if __name__ == "__main__":
    unittest.main()
