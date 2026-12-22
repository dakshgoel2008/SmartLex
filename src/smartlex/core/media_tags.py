"""Reads titles, artists, comments and lyrics stored inside audio and video files: ID3 (MP3),
Vorbis comments (FLAC, Ogg, Opus) and MP4 atoms (M4A, MP4, MOV). Cover pictures are skipped, not read.
"""

import io
import os
import zlib
from dataclasses import dataclass, field
from typing import BinaryIO, Iterator, List, Optional, Set, Tuple

# Bigger text is damage; lyrics and comments are a few KB.
MAX_TEXT_BYTES = 4 * 1024 * 1024
# The Ogg comment packet can hold cover pictures before the lyrics.
MAX_OGG_HEADER_BYTES = 64 * 1024 * 1024
# Such old tags are read whole, pictures included.
MAX_UNSYNCHRONISED_TAG_BYTES = 64 * 1024 * 1024
# Tags have at most a few hundred frames, boxes or blocks. More means damage; this keeps reading short.
MAX_PARTS = 100_000


@dataclass
class MediaTags:
    fields: List[Tuple[str, str]] = field(default_factory=list)  # ("Title", "Harbour Song")
    lyrics: List[str] = field(default_factory=list)  # may be LRC text with "[mm:ss.xx]" marks
    timed_lyrics: List[Tuple[float, str]] = field(default_factory=list)  # (seconds, line)
    _added: Set[Tuple[str, str]] = field(default_factory=set, repr=False)

    def add_field(self, label: str, value: str) -> None:
        value = value.replace("\x00", " ").strip()
        if value and (label, value) not in self._added:
            self._added.add((label, value))
            self.fields.append((label, value))

    def add_lyrics(self, text: str) -> None:
        text = text.replace("\x00", " ").strip()
        if text and ("", text) not in self._added:
            self._added.add(("", text))
            self.lyrics.append(text)


def read_media_tags(path: str) -> MediaTags:
    """Reads the tags of an audio or video file; damaged parts are left out."""
    tags = MediaTags()
    try:
        with open(path, "rb") as f:
            tag_end = _read_id3v2(f, tags)
            _read_id3v1(f, tags)
            f.seek(tag_end)
            signature = f.read(8)
            if signature[:4] == b"fLaC":
                _read_flac(f, tag_end + 4, tags)
            elif signature[:4] == b"OggS":
                _read_ogg(f, tag_end, tags)
            elif signature[4:8] in _MP4_FIRST_BOXES:
                _read_mp4(f, tag_end, tags)
    except (OSError, ValueError, EOFError, OverflowError):
        pass
    return tags


# ID3 (MP3, and some AAC, WAV and FLAC files)

_ID3_LABELS = {
    "TIT2": "Title", "TT2": "Title",
    "TPE1": "Artist", "TP1": "Artist",
    "TPE2": "AlbumArtist", "TP2": "AlbumArtist",
    "TALB": "Album", "TAL": "Album",
    "TYER": "Year", "TYE": "Year", "TDRC": "Date",
    "TCON": "Genre", "TCO": "Genre",
    "TIT3": "Subtitle", "TT3": "Subtitle",
}
_ID3_CODECS = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}
_FRAME_ID_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_LYRICS_KEYS = {"LYRICS", "UNSYNCEDLYRICS", "UNSYNCED LYRICS"}


def _synchsafe(data: bytes) -> int:
    return (data[0] & 0x7F) << 21 | (data[1] & 0x7F) << 14 | (data[2] & 0x7F) << 7 | (data[3] & 0x7F)


def _read_id3v2(f: BinaryIO, tags: MediaTags) -> int:
    """Reads the ID3v2 tag at the start of the file. Returns where the audio starts."""
    header = f.read(10)
    if len(header) < 10 or header[:3] != b"ID3" or header[3] not in (2, 3, 4):
        return 0
    if any(byte & 0x80 for byte in header[6:10]):
        return 0  # not a synchsafe size
    version, flags = header[3], header[5]
    size = _synchsafe(header[6:10])
    audio_start = 10 + size + (10 if version == 4 and flags & 0x10 else 0)
    if version == 2 and flags & 0x40:
        return audio_start  # compressed ID3v2.2 tags were never defined

    stream: BinaryIO = f
    start, end = 10, 10 + size
    if flags & 0x80 and version < 4:
        # The whole tag was unsynchronised: every 0xFF 0x00 must become 0xFF again.
        if size > MAX_UNSYNCHRONISED_TAG_BYTES:
            return audio_start
        stream = io.BytesIO(f.read(size).replace(b"\xff\x00", b"\xff"))
        start, end = 0, stream.getbuffer().nbytes
    if flags & 0x40:
        stream.seek(start)
        extended = stream.read(4)
        if len(extended) < 4:
            return audio_start
        start += 4 + int.from_bytes(extended, "big") if version == 3 else _synchsafe(extended)

    frames, clean = _id3_frames(stream, start, end, version, synchsafe=version == 4)
    if version == 4 and not clean:
        # Old iTunes wrote ID3v2.4 frame sizes as plain numbers.
        plain_frames, plain_clean = _id3_frames(stream, start, end, version, synchsafe=False)
        if plain_clean:
            frames = plain_frames
    for frame_id, frame_flags, payload_start, payload_size in frames:
        if _is_wanted_id3_frame(frame_id) and payload_size <= MAX_TEXT_BYTES:
            stream.seek(payload_start)
            data = _id3_frame_data(stream.read(payload_size), version, frame_flags)
            if data:
                _add_id3_frame(tags, frame_id, data)
    return audio_start


def _id3_frames(stream: BinaryIO, pos: int, end: int, version: int, synchsafe: bool):
    """Lists (id, flags, payload start, payload size) of the frames, and whether the list ends
    at padding or the end of the tag, as it does when the frame sizes were read right."""
    header_size = 6 if version == 2 else 10
    frames = []
    while pos + header_size <= end and len(frames) < MAX_PARTS:
        stream.seek(pos)
        header = stream.read(header_size)
        if len(header) < header_size:
            return frames, False
        if version == 2:
            frame_id, size, flags = header[:3], int.from_bytes(header[3:6], "big"), b"\x00\x00"
        else:
            frame_id, flags = header[:4], header[8:10]
            size = _synchsafe(header[4:8]) if synchsafe else int.from_bytes(header[4:8], "big")
        if not any(frame_id):
            return frames, True  # padding
        if not set(frame_id) <= _FRAME_ID_BYTES or pos + header_size + size > end:
            return frames, False
        frames.append((frame_id.decode("ascii"), flags, pos + header_size, size))
        pos += header_size + size
    return frames, True


def _is_wanted_id3_frame(frame_id: str) -> bool:
    return frame_id in _ID3_LABELS or frame_id in ("TXXX", "TXX", "COMM", "COM", "USLT", "ULT", "SYLT", "SLT")


def _id3_frame_data(data: bytes, version: int, flags: bytes) -> bytes:
    """Undoes the frame's compression and unsynchronisation; encrypted frames give b""."""
    status = flags[1]
    if version == 3:
        if status & 0x40:
            return b""
        compressed = bool(status & 0x80)
        if compressed:
            data = data[4:]  # the size after decompression
        if status & 0x20:
            data = data[1:]  # group id
    elif version == 4:
        if status & 0x04:
            return b""
        compressed = bool(status & 0x08)
        if status & 0x40:
            data = data[1:]  # group id
        if status & 0x01:
            data = data[4:]  # the size before unsynchronisation and compression
        if status & 0x02:
            data = data.replace(b"\xff\x00", b"\xff")
    else:
        compressed = False
    if compressed:
        try:
            data = zlib.decompressobj().decompress(data, MAX_TEXT_BYTES)
        except zlib.error:
            return b""
    return data


def _take_string(encoding: int, data: bytes, start: int = 0) -> Tuple[str, int]:
    """Reads the null-terminated string at `start`, and returns it and where the next one starts.
    UTF-16 nulls start an even number of bytes after `start`.
    """
    if encoding in (1, 2):
        end = data.find(b"\x00\x00", start)
        while end != -1 and (end - start) % 2:
            end = data.find(b"\x00\x00", end + 1)
        terminator = 2
    else:
        end = data.find(b"\x00", start)
        terminator = 1
    if end == -1:
        return _decode_id3(encoding, data[start:]), len(data)
    return _decode_id3(encoding, data[start:end]), end + terminator


def _decode_id3(encoding: int, data: bytes) -> str:
    """Decodes without stripping: a line break starts a new line of timed lyrics."""
    return data.decode(_ID3_CODECS.get(encoding, "utf-8"), errors="ignore").replace("\ufeff", "")


def _all_strings(encoding: int, data: bytes, start: int = 0) -> List[str]:
    strings = []
    while start < len(data):
        text, start = _take_string(encoding, data, start)
        if text.strip():
            strings.append(text.strip())
    return strings


def _add_id3_frame(tags: MediaTags, frame_id: str, data: bytes) -> None:
    encoding, body = data[0], data[1:]
    if frame_id in _ID3_LABELS:
        tags.add_field(_ID3_LABELS[frame_id], " / ".join(_all_strings(encoding, body)))
    elif frame_id in ("TXXX", "TXX"):
        description, value_start = _take_string(encoding, body)
        value = " / ".join(_all_strings(encoding, body, value_start))
        if description.strip().upper() in _LYRICS_KEYS:
            tags.add_lyrics(value)
        else:
            tags.add_field("Info", value)
    elif frame_id in ("COMM", "COM", "USLT", "ULT"):
        description, text_start = _take_string(encoding, body, 3)  # after the language code
        text = _decode_id3(encoding, body[text_start:])
        if frame_id in ("USLT", "ULT"):
            tags.add_lyrics(text)
        elif not description.strip().startswith("iTun"):  # iTunes keeps volume and gap numbers here
            tags.add_field("Comment", text)
    else:
        _add_id3_timed_lyrics(tags, encoding, body)


def _add_id3_timed_lyrics(tags: MediaTags, encoding: int, body: bytes) -> None:
    """SYLT: language, time format, content type and description, then text with 4-byte times."""
    if len(body) < 5:
        return
    in_milliseconds = body[3] == 2  # the other format counts MPEG frames
    _description, pos = _take_string(encoding, body, 5)
    entries = []
    while pos < len(body):
        text, pos = _take_string(encoding, body, pos)
        if pos + 4 > len(body):
            break
        entries.append((int.from_bytes(body[pos:pos + 4], "big") / 1000, text))
        pos += 4

    # Some taggers store syllables and start each line with a line break; others store whole lines.
    parts_by_line: List[Tuple[float, List[str]]] = []
    by_syllable = any(text.startswith(("\n", "\r")) for _seconds, text in entries)
    for seconds, text in entries:
        if not parts_by_line or not by_syllable or text.startswith(("\n", "\r")):
            parts_by_line.append((seconds, [text]))
        else:
            parts_by_line[-1][1].append(text)
    lines = [(seconds, "".join(parts).strip()) for seconds, parts in parts_by_line]
    lines = [(seconds, text) for seconds, text in lines if text]
    if in_milliseconds:
        tags.timed_lyrics.extend(lines)
    else:
        tags.add_lyrics("\n".join(text for _seconds, text in lines))


def _read_id3v1(f: BinaryIO, tags: MediaTags) -> None:
    """Reads the 128-byte ID3v1 tag at the end of the file."""
    f.seek(0, os.SEEK_END)
    if f.tell() < 128:
        return
    f.seek(-128, os.SEEK_END)
    data = f.read(128)
    if data[:3] != b"TAG":
        return
    # In ID3v1.1 the last two bytes of the comment hold the track number.
    comment_end = 125 if data[125] == 0 and data[126] else 127
    for label, start, end in (("Title", 3, 33), ("Artist", 33, 63), ("Album", 63, 93), ("Year", 93, 97),
                              ("Comment", 97, comment_end)):
        tags.add_field(label, data[start:end].split(b"\x00")[0].decode("latin-1").strip())


# Vorbis comments (FLAC, Ogg Vorbis and Opus)

_VORBIS_LABELS = {
    "TITLE": "Title", "ARTIST": "Artist", "ALBUMARTIST": "AlbumArtist", "ALBUM": "Album",
    "DATE": "Date", "GENRE": "Genre", "COMMENT": "Comment", "DESCRIPTION": "Description",
}


def _read_flac(f: BinaryIO, pos: int, tags: MediaTags) -> None:
    """Walks the FLAC metadata blocks, skipping pictures, to the comment block."""
    for _ in range(MAX_PARTS):
        f.seek(pos)
        header = f.read(4)
        if len(header) < 4:
            return
        kind, size = header[0] & 0x7F, int.from_bytes(header[1:4], "big")
        if kind == 4:
            _add_vorbis_comments(tags, f.read(size))
            return
        if header[0] & 0x80:
            return  # that was the last block
        pos += 4 + size


def _read_ogg(f: BinaryIO, pos: int, tags: MediaTags) -> None:
    """The second packet of an Ogg stream holds the comments, after a 7 or 8 byte marker."""
    packets = _first_ogg_packets(f, pos, 2)
    if len(packets) < 2:
        return
    comments = packets[1]
    if comments.startswith(b"\x03vorbis"):
        _add_vorbis_comments(tags, comments[7:])
    elif comments.startswith(b"OpusTags"):
        _add_vorbis_comments(tags, comments[8:])


def _first_ogg_packets(f: BinaryIO, pos: int, count: int) -> List[bytes]:
    """Joins the first `count` packets of the first stream from the pages they are spread over."""
    f.seek(pos)
    packets: List[bytes] = []
    packet = bytearray()
    serial = None
    read = pages = 0
    while len(packets) < count and read < MAX_OGG_HEADER_BYTES and pages < MAX_PARTS:
        pages += 1
        header = f.read(27)
        if len(header) < 27 or header[:4] != b"OggS":
            break
        lacing = f.read(header[26])
        body = f.read(sum(lacing))
        read += 27 + len(lacing) + len(body)
        if serial is None:
            serial = header[14:18]
        if header[14:18] != serial:
            continue  # a page of another stream, such as video
        offset = 0
        for size in lacing:
            packet += body[offset:offset + size]
            offset += size
            if size < 255:  # a packet ends with a segment shorter than 255 bytes
                packets.append(bytes(packet))
                packet = bytearray()
                if len(packets) == count:
                    break
    return packets


def _add_vorbis_comments(tags: MediaTags, block: bytes) -> None:
    """A vendor string, then a count of "KEY=value" comments, each after its 4-byte length."""
    if len(block) < 8:
        return
    pos = 4 + int.from_bytes(block[:4], "little")
    count = int.from_bytes(block[pos:pos + 4], "little")
    pos += 4
    for _ in range(min(count, MAX_PARTS)):
        if pos + 4 > len(block):
            return
        size = int.from_bytes(block[pos:pos + 4], "little")
        entry = block[pos + 4:pos + 4 + size]
        pos += 4 + size
        key, separator, value = entry.partition(b"=")
        if not separator:
            continue
        key_text = key.decode("ascii", errors="ignore").upper()
        if key_text in _LYRICS_KEYS:
            tags.add_lyrics(value.decode("utf-8", errors="ignore"))
        elif key_text in _VORBIS_LABELS:
            tags.add_field(_VORBIS_LABELS[key_text], value.decode("utf-8", errors="ignore"))


# MP4 atoms (M4A, MP4, MOV)

_MP4_FIRST_BOXES = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot"}
_MP4_LABELS = {
    b"\xa9nam": "Title", b"\xa9ART": "Artist", b"aART": "AlbumArtist", b"\xa9alb": "Album",
    b"\xa9day": "Year", b"\xa9gen": "Genre", b"\xa9cmt": "Comment", b"desc": "Description",
}


def _mp4_boxes(f: BinaryIO, pos: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    """Yields (type, content start, content end) of the boxes between pos and end."""
    for _ in range(MAX_PARTS):
        if pos + 8 > end:
            return
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            return
        size, kind, header_size = int.from_bytes(header[:4], "big"), header[4:], 8
        if size == 1:
            large = f.read(8)
            if len(large) < 8:
                return
            size, header_size = int.from_bytes(large, "big"), 16
        elif size == 0:
            size = end - pos  # the box runs to the end of the file
        if size < header_size or pos + size > end:
            return
        yield kind, pos + header_size, pos + size
        pos += size


def _child(f: BinaryIO, start: int, end: int, kind: bytes) -> Optional[Tuple[int, int]]:
    for child_kind, child_start, child_end in _mp4_boxes(f, start, end):
        if child_kind == kind:
            return child_start, child_end
    return None


def _read_mp4(f: BinaryIO, pos: int, tags: MediaTags) -> None:
    """Reads the tags from moov/udta/meta/ilst."""
    end = os.fstat(f.fileno()).st_size
    moov = _child(f, pos, end, b"moov")
    if moov is None:
        return
    udta = _child(f, *moov, b"udta")
    meta = _child(f, *udta, b"meta") if udta else None
    if meta is None:
        return
    # In MP4 files meta starts with 4 bytes of version and flags; in QuickTime files it does not.
    f.seek(meta[0] + 4)
    children_start = meta[0] if f.read(4) == b"hdlr" else meta[0] + 4
    ilst = _child(f, children_start, meta[1], b"ilst")
    if ilst is None:
        return
    for kind, item_start, item_end in list(_mp4_boxes(f, *ilst)):
        if kind not in _MP4_LABELS and kind != b"\xa9lyr":
            continue
        data = _child(f, item_start, item_end, b"data")
        if data is None or data[1] - data[0] > MAX_TEXT_BYTES:
            continue
        f.seek(data[0])
        content = f.read(data[1] - data[0])
        value_type = int.from_bytes(content[1:4], "big")  # after the version byte
        if value_type not in (1, 2):
            continue  # numbers and pictures
        text = content[8:].decode("utf-8" if value_type == 1 else "utf-16-be", errors="ignore")
        if kind == b"\xa9lyr":
            tags.add_lyrics(text)
        else:
            tags.add_field(_MP4_LABELS[kind], text)
