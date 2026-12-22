"""Tags inside audio and video files: titles, comments and lyrics, in every layout real files use."""

import os
import random
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from media_samples import (
    LYRICS,
    MPEG_AUDIO,
    described_text,
    flac,
    id3_frame,
    id3_tag,
    id3v1,
    m4a,
    opus_ogg,
    synchsafe,
    text_frame,
    timed_lyrics,
    vorbis_comments,
    vorbis_ogg,
)
from smartlex.core import media_extractors
from smartlex.core.media_extractors import extract_text_audio, find_and_parse_sidecar_subtitles, parse_lrc
from smartlex.core.media_tags import read_media_tags

# About 600 KB, like a cover picture
PICTURE = bytes(range(256)) * 2400


class TagTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def write(self, name: str, data: bytes) -> str:
        path = self.root / name
        path.write_bytes(data)
        return str(path)

    def text_of(self, name: str, data: bytes) -> str:
        return extract_text_audio(self.write(name, data), include_asr=False)

    def assert_reads_song(self, text: str, comment: bool = False) -> None:
        self.assertIn("Title: Harbour Song", text.splitlines())
        self.assertIn(f"Lyrics: {LYRICS}", text)
        if comment:
            self.assertIn("Comment: calm evening comment", text.splitlines())


class TestId3Tags(TagTestCase):
    def test_utf16_lyrics_and_comments_are_read_whole(self):
        for version in (3, 4):
            frames = (
                id3_frame(b"TIT2", text_frame("Harbour Song", 1), version)
                + id3_frame(b"COMM", described_text(" 00000A3C 00000B12", "iTunNORM", 1), version)
                + id3_frame(b"COMM", described_text("calm evening comment", "", 1), version)
                + id3_frame(b"USLT", described_text(LYRICS, "Lyrics", 1), version)
            )
            text = self.text_of(f"v2{version}.mp3", id3_tag(frames, version) + MPEG_AUDIO)
            self.assert_reads_song(text, comment=True)
            # iTunes keeps volume numbers in comments; they are not words of the song.
            self.assertNotIn("00000A3C", text)

    def test_cover_picture_before_the_tags_does_not_hide_them(self):
        frames = (
            id3_frame(b"APIC", b"\x00image/jpeg\x00\x03\x00" + PICTURE)
            + id3_frame(b"TIT2", text_frame("Harbour Song"))
            + id3_frame(b"USLT", described_text(LYRICS))
        )
        self.assert_reads_song(self.text_of("art first.mp3", id3_tag(frames) + MPEG_AUDIO))

        blocks = [(6, PICTURE), (4, vorbis_comments([("TITLE", "Harbour Song"), ("LYRICS", LYRICS)]))]
        self.assert_reads_song(self.text_of("art first.flac", flac(blocks)))

    def test_timed_lyrics_get_their_times(self):
        lines = timed_lyrics([("timed alpha", 12_000), ("timed bravo", 75_000)])
        # Karaoke taggers store syllables and start each line with a line break.
        syllables = timed_lyrics([("\nHar", 1_000), ("bour ", 1_400), ("song", 1_800), ("\nnext line", 5_000)], 1)
        path = self.write("timed.mp3", id3_tag(id3_frame(b"SYLT", lines) + id3_frame(b"SYLT", syllables)))

        self.assertEqual(
            read_media_tags(path).timed_lyrics,
            [(12.0, "timed alpha"), (75.0, "timed bravo"), (1.0, "Harbour song"), (5.0, "next line")],
        )
        text = extract_text_audio(path, include_asr=False).splitlines()
        self.assertIn("[00:12] timed alpha", text)
        self.assertIn("[01:15] timed bravo", text)
        self.assertNotIn("eng", " ".join(text))

    def test_lrc_lyrics_in_a_tag_become_timed_lines(self):
        lrc = "[ar:Lighthouse Band]\n[00:12.00][01:30.50]Chorus <00:12.40>line\n[00:05.10] first line"
        text = self.text_of("lrc.mp3", id3_tag(id3_frame(b"USLT", described_text(lrc))) + MPEG_AUDIO)
        self.assertEqual(text.splitlines(), ["[00:05] first line", "[00:12] Chorus line", "[01:30] Chorus line"])

    def test_id3v24_with_plain_frame_sizes_is_read(self):
        # Old iTunes wrote ID3v2.4 frame sizes as plain numbers, which differ above 127 bytes.
        lyrics = described_text(LYRICS)
        self.assertGreater(len(lyrics), 127)
        frames = id3_frame(b"TIT2", text_frame("Harbour Song"), 4, plain_size=True) + id3_frame(
            b"USLT", lyrics, 4, plain_size=True
        )
        self.assert_reads_song(self.text_of("itunes.mp3", id3_tag(frames, 4) + MPEG_AUDIO))

    def test_unsynchronised_tag_is_read(self):
        # A zero byte follows every 0xFF in the tag, such as in UTF-16 byte order marks.
        frames = id3_frame(b"TIT2", text_frame("Harbour Song", 1)) + id3_frame(b"USLT", described_text(LYRICS, "", 1))
        body = (frames + b"\x00" * 16).replace(b"\xff", b"\xff\x00")
        tag = b"ID3\x03\x00\x80" + synchsafe(len(body)) + body
        self.assert_reads_song(self.text_of("unsynchronised.mp3", tag + MPEG_AUDIO))

    def test_compressed_and_grouped_frames_are_read(self):
        title, lyrics = text_frame("Harbour Song"), described_text(LYRICS, "", 1)
        # ID3v2.3: the size before compression, then the group number
        v23 = id3_frame(b"TIT2", len(title).to_bytes(4, "big") + b"\x07" + zlib.compress(title), flags=b"\x00\xa0")
        v23 += id3_frame(b"USLT", lyrics)
        self.assert_reads_song(self.text_of("v23.mp3", id3_tag(v23) + MPEG_AUDIO))

        # ID3v2.4: the group number, then the size before compression or unsynchronisation
        v24 = id3_frame(b"TIT2", b"\x07" + synchsafe(len(title)) + zlib.compress(title), 4, flags=b"\x00\x49")
        v24 += id3_frame(b"USLT", synchsafe(len(lyrics)) + lyrics.replace(b"\xff", b"\xff\x00"), 4, flags=b"\x00\x03")
        self.assert_reads_song(self.text_of("v24.mp3", id3_tag(v24, 4) + MPEG_AUDIO))

    def test_extended_header_is_skipped(self):
        frames = id3_frame(b"TIT2", text_frame("Harbour Song")) + id3_frame(b"USLT", described_text(LYRICS))
        v23_extended = (6).to_bytes(4, "big") + b"\x00" * 6
        body = v23_extended + frames
        self.assert_reads_song(self.text_of("v23.mp3", b"ID3\x03\x00\x40" + synchsafe(len(body)) + body))

        frames = id3_frame(b"TIT2", text_frame("Harbour Song"), 4) + id3_frame(b"USLT", described_text(LYRICS), 4)
        body = synchsafe(6) + b"\x01\x00" + frames
        self.assert_reads_song(self.text_of("v24.mp3", b"ID3\x04\x00\x40" + synchsafe(len(body)) + body))

    def test_id3v22_and_id3v1_are_read(self):
        frames = id3_frame(b"TT2", text_frame("Harbour Song", 0), 2)
        frames += id3_frame(b"ULT", described_text(LYRICS, "", 1), 2)
        self.assert_reads_song(self.text_of("v22.mp3", id3_tag(frames, 2) + MPEG_AUDIO))

        text = self.text_of("v1.mp3", MPEG_AUDIO + id3v1("Harbour Song", "Lighthouse Band", "calm evening", 7))
        self.assertEqual(
            text.splitlines(), ["Title: Harbour Song", "Artist: Lighthouse Band", "Comment: calm evening"]
        )


class TestOtherFormats(TagTestCase):
    def test_vorbis_lyrics_keep_every_line(self):
        pairs = [("TITLE", "Harbour Song"), ("ALBUMARTIST", "Lighthouse Band"), ("UNSYNCEDLYRICS", LYRICS)]
        self.assert_reads_song(self.text_of("song.flac", flac([(4, vorbis_comments(pairs))])))
        self.assert_reads_song(self.text_of("song.opus", opus_ogg(pairs)))
        # A cover picture before the lyrics spreads the comments over many Ogg pages.
        picture = ("METADATA_BLOCK_PICTURE", "QUFB" * 200_000)
        text = self.text_of("song.ogg", vorbis_ogg([picture] + pairs))
        self.assert_reads_song(text)
        self.assertIn("AlbumArtist: Lighthouse Band", text.splitlines())
        self.assertNotIn("QUFB", text)

    def test_m4a_with_tags_after_the_audio_is_read(self):
        for quicktime_meta in (False, True):
            data = m4a([(b"\xa9nam", "Harbour Song"), (b"\xa9lyr", LYRICS)], 1_000_000, quicktime_meta)
            text = self.text_of("song.m4a", data)
            self.assert_reads_song(text)
            # A "[02:19]" in the text would be taken for a place to play from.
            self.assertNotIn("[02:19]", text)

    def test_damaged_tags_never_crash_or_hang(self):
        samples = {
            "song.mp3": id3_tag(id3_frame(b"TIT2", text_frame("Harbour Song", 1)) + id3_frame(
                b"SYLT", timed_lyrics([("alpha", 1000), ("\nbravo", 2000)], 1))) + MPEG_AUDIO + id3v1("a", "b"),
            "song24.mp3": id3_tag(id3_frame(b"USLT", described_text(LYRICS, "x", 1), 4, flags=b"\x00\x03"), 4),
            "song.flac": flac([(6, b"\x00" * 300), (4, vorbis_comments([("TITLE", "Harbour"), ("LYRICS", LYRICS)]))]),
            "song.ogg": vorbis_ogg([("TITLE", "Harbour"), ("LYRICS", LYRICS * 200)]),
            "song.opus": opus_ogg([("TITLE", "Harbour")]),
            "song.m4a": m4a([(b"\xa9nam", "Harbour"), (b"\xa9lyr", LYRICS)]),
        }
        rng = random.Random(2026)
        for name, data in samples.items():
            for _ in range(250):
                damaged = bytearray(data)
                for _ in range(rng.randint(1, 6)):
                    # Tags sit at the start and the end of these files.
                    position = rng.choice([rng.randrange(min(len(damaged), 600)), rng.randrange(len(damaged))])
                    kind = rng.random()
                    if kind < 0.5:
                        damaged[position] = rng.randrange(256)
                    elif kind < 0.8:
                        damaged[position:position + 4] = rng.choice([b"\xff\xff\xff\xff", b"\x00\x00\x00\x01"])
                    else:
                        del damaged[position:]
                        break
                path = self.write(name, bytes(damaged))
                started = time.perf_counter()
                extract_text_audio(path, include_asr=False)
                self.assertLess(time.perf_counter() - started, 2)

    def test_huge_damaged_tags_are_read_quickly(self):
        cases = {
            "many strings": id3_frame(b"TPE1", b"\x00" + b"a\x00" * 2_000_000),
            "many syllables": id3_frame(b"SYLT", timed_lyrics([("\nx", 1)] + [("y", 2)] * 500_000)),
            "many frames": b"".join(id3_frame(b"TIT2", text_frame(str(number))) for number in range(500_000)),
        }
        for name, frames in cases.items():
            path = self.write(f"{name}.mp3", b"ID3\x03\x00\x00" + synchsafe(len(frames)) + frames)
            started = time.perf_counter()
            extract_text_audio(path, include_asr=False)
            self.assertLess(time.perf_counter() - started, 10, name)


class TestLyricsFiles(TagTestCase):
    def test_lrc_lines_with_several_times_are_put_in_order(self):
        lrc = (
            "\ufeff[ti:Harbour Song]\n"
            "[00:12.00][01:30.50] Chorus <00:12.40>line\n"
            "[00:05.10]first line\n"
            "[00:20.00]\n"
            "[100:00.00] very late line\n"
        )
        self.assertEqual(
            parse_lrc(lrc),
            "[00:05] first line\n[00:12] Chorus line\n[01:30] Chorus line\n[01:40:00] very late line",
        )
        self.assertEqual(parse_lrc("plain lyrics\nwithout times"), "")

    def make_folder(self, count: int) -> Path:
        folder = self.root / "music"
        folder.mkdir()
        for number in range(count):
            (folder / f"song {number}.mp3").write_bytes(MPEG_AUDIO)
        return folder

    def test_folder_is_listed_once_for_all_recordings_in_it(self):
        folder = self.make_folder(50)
        (folder / "song 3.en.lrc").write_text("[00:07.00] harbour lights", encoding="utf-8")
        an_hour_ago = time.time() - 3600
        os.utime(folder, (an_hour_ago, an_hour_ago))
        songs = list(folder.glob("*.mp3"))

        with mock.patch.object(media_extractors.os, "scandir", wraps=os.scandir) as scandir:
            found = {path.name: find_and_parse_sidecar_subtitles(str(path)) for path in songs}

        self.assertEqual(scandir.call_count, 1)
        found = {name: text for name, text in found.items() if text}
        self.assertEqual(found, {"song 3.mp3": "[00:07] harbour lights"})

    def test_new_lyrics_file_is_found(self):
        folder = self.make_folder(1)
        song = str(folder / "song 0.mp3")
        an_hour_ago = time.time() - 3600
        os.utime(folder, (an_hour_ago, an_hour_ago))
        self.assertEqual(find_and_parse_sidecar_subtitles(song), "")

        (folder / "song 0.en.lrc").write_text("[00:07.00] harbour lights", encoding="utf-8")
        self.assertEqual(find_and_parse_sidecar_subtitles(song), "[00:07] harbour lights")

        # Some drives do not update the time of the folder; its listing is still renewed after a while.
        (folder / "song 0.fr.lrc").write_text("[00:09.00] second track", encoding="utf-8")
        os.utime(folder, (an_hour_ago, an_hour_ago))
        later = time.monotonic() + media_extractors._FOLDER_LISTING_SECONDS
        with mock.patch.object(media_extractors.time, "monotonic", return_value=later):
            self.assertIn("second track", find_and_parse_sidecar_subtitles(song))


if __name__ == "__main__":
    unittest.main()
