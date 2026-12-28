"""Builds small audio and video files with tags, for the tests of the readers."""

from typing import List, Sequence, Tuple

LYRICS = (
    "first line about the harbour\n"
    "दूसरी पंक्ति मेरा गाना\n"
    "naïve café line, sung twice\n"
    "the lighthouse keeps its light on through the night\n"
    "very last line zebra"
)
# One silent MPEG audio frame
MPEG_AUDIO = b"\xff\xfb\x90\x64" + b"\x00" * 413
_CODECS = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}


def synchsafe(number: int) -> bytes:
    return bytes([(number >> 21) & 0x7F, (number >> 14) & 0x7F, (number >> 7) & 0x7F, number & 0x7F])


def _encode(text: str, encoding: int) -> bytes:
    return text.encode(_CODECS[encoding])


def _null(encoding: int) -> bytes:
    return b"\x00\x00" if encoding in (1, 2) else b"\x00"


def text_frame(text: str, encoding: int = 3) -> bytes:
    """The content of a text frame such as TIT2."""
    return bytes([encoding]) + _encode(text, encoding)


def described_text(text: str, description: str = "", encoding: int = 3) -> bytes:
    """The content of a comment (COMM) or lyrics (USLT) frame."""
    return bytes([encoding]) + b"eng" + _encode(description, encoding) + _null(encoding) + _encode(text, encoding)


def timed_lyrics(entries: Sequence[Tuple[str, int]], encoding: int = 3) -> bytes:
    """The content of a SYLT frame; times are in milliseconds."""
    header = bytes([encoding]) + b"eng" + b"\x02\x01" + _null(encoding)
    return header + b"".join(
        _encode(text, encoding) + _null(encoding) + milliseconds.to_bytes(4, "big") for text, milliseconds in entries
    )


def id3_frame(frame_id: bytes, content: bytes, version: int = 3, flags: bytes = b"\x00\x00",
              plain_size: bool = False) -> bytes:
    if version == 2:
        return frame_id + len(content).to_bytes(3, "big") + content
    size = synchsafe(len(content)) if version == 4 and not plain_size else len(content).to_bytes(4, "big")
    return frame_id + size + flags + content


def id3_tag(frames: bytes, version: int = 3) -> bytes:
    body = frames + b"\x00" * 32  # padding
    return b"ID3" + bytes([version, 0, 0]) + synchsafe(len(body)) + body


def id3v1(title: str, artist: str, comment: str = "", track: int = 0) -> bytes:
    def field(text: str, size: int) -> bytes:
        return text.encode("latin-1").ljust(size, b"\x00")

    comment_field = field(comment, 28) + b"\x00" + bytes([track]) if track else field(comment, 30)
    return b"TAG" + field(title, 30) + field(artist, 30) + field("", 30) + field("", 4) + comment_field + b"\xff"


def vorbis_comments(pairs: Sequence[Tuple[str, str]]) -> bytes:
    vendor = b"SmartLex tests"
    content = len(vendor).to_bytes(4, "little") + vendor + len(pairs).to_bytes(4, "little")
    for key, value in pairs:
        entry = f"{key}={value}".encode("utf-8")
        content += len(entry).to_bytes(4, "little") + entry
    return content


def flac(blocks: Sequence[Tuple[int, bytes]]) -> bytes:
    """A FLAC file with the given (type, content) metadata blocks; type 4 holds the comments."""
    data = b"fLaC" + b"\x00" + (34).to_bytes(3, "big") + b"\x00" * 34  # stream info
    for number, (kind, content) in enumerate(blocks):
        last = 0x80 if number == len(blocks) - 1 else 0
        data += bytes([kind | last]) + len(content).to_bytes(3, "big") + content
    return data + b"\xff\xf8" + b"\x00" * 64


def _ogg_pages(packets: Sequence[bytes]) -> bytes:
    """Ogg pages of one stream; each packet starts a new page and may go on over many."""
    data, sequence = b"", 0
    for packet in packets:
        segments = [255] * (len(packet) // 255) + [len(packet) % 255]
        position = 0
        while segments:
            page_segments, segments = segments[:255], segments[255:]
            body = packet[position:position + sum(page_segments)]
            continued = 1 if position else 0
            position += len(body)
            header = (b"OggS\x00" + bytes([continued]) + b"\x00" * 8 + b"\x01\x00\x00\x00"
                      + sequence.to_bytes(4, "little") + b"\x00" * 4 + bytes([len(page_segments)]))
            data += header + bytes(page_segments) + body
            sequence += 1
    return data


def vorbis_ogg(pairs: Sequence[Tuple[str, str]]) -> bytes:
    return _ogg_pages([b"\x01vorbis" + b"\x00" * 23, b"\x03vorbis" + vorbis_comments(pairs) + b"\x01",
                       b"\x05vorbis" + b"\x00" * 40])


def opus_ogg(pairs: Sequence[Tuple[str, str]]) -> bytes:
    return _ogg_pages([b"OpusHead" + b"\x01\x02" + b"\x00" * 9, b"OpusTags" + vorbis_comments(pairs)])


def mp4_box(kind: bytes, content: bytes) -> bytes:
    return (8 + len(content)).to_bytes(4, "big") + kind + content


def m4a(items: List[Tuple[bytes, str]], audio_bytes: int = 1000, quicktime_meta: bool = False) -> bytes:
    """An M4A file with its tags after the audio, as many programs write it. The audio box has a
    64-bit size, as in large files. QuickTime files leave out the version and flags of `meta`.
    """
    ilst = b"".join(
        mp4_box(kind, mp4_box(b"data", b"\x00\x00\x00\x01" + b"\x00" * 4 + text.encode("utf-8")))
        for kind, text in items
    )
    ilst += mp4_box(b"covr", mp4_box(b"data", b"\x00\x00\x00\x0d" + b"\x00" * 4 + b"\xff\xd8" * 500))
    handler = mp4_box(b"hdlr", b"\x00" * 8 + b"mdirappl" + b"\x00" * 9)
    meta = mp4_box(b"meta", (b"" if quicktime_meta else b"\x00" * 4) + handler + mp4_box(b"ilst", ilst))
    mvhd = mp4_box(b"mvhd", b"\x00" * 12 + (1000).to_bytes(4, "big") + (139_000).to_bytes(4, "big") + b"\x00" * 80)
    moov = mp4_box(b"moov", mvhd + mp4_box(b"udta", meta))
    mdat = b"\x00\x00\x00\x01mdat" + (16 + audio_bytes).to_bytes(8, "big") + b"\x00" * audio_bytes
    return mp4_box(b"ftyp", b"M4A \x00\x00\x00\x00M4A isom") + mdat + moov


# The encoders of SRT and MP4 subtitles take their styles from this.
_SUBTITLE_STYLES = (
    b"[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize\n"
    b"Style: Default,Arial,16\n\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
)


def video_with_subtitles(path, tracks: Sequence[Tuple[Sequence[Tuple[int, str]], bool]], seconds: int = 4):
    """Writes a video file of silence with subtitle tracks inside, each given as a list of
    (milliseconds, text) lines and whether it is forced. MP4 files get MP4 subtitles, others SRT.
    """
    import fractions

    import av
    import numpy as np

    mp4 = str(path).endswith((".mp4", ".m4v", ".mov"))
    with av.open(str(path), "w") as container:
        sound = container.add_stream("aac" if mp4 else "flac", rate=16000)
        sound.layout = "mono"
        streams = []
        for _lines, forced in tracks:
            stream = container.add_stream("mov_text" if mp4 else "subrip")
            stream.time_base = fractions.Fraction(1, 1000)
            stream.codec_context.subtitle_header = _SUBTITLE_STYLES
            if forced:
                stream.disposition = av.stream.Disposition.forced
            streams.append(stream)
        # Second by second, sound and subtitles mixed as in real files.
        lines = sorted((milliseconds, index, text) for index, (cues, _) in enumerate(tracks) for milliseconds, text in cues)
        for second in range(seconds + 1):
            frame = None
            if second < seconds:
                frame = av.AudioFrame.from_ndarray(np.zeros((1, 16000), dtype=np.int16), format="s16", layout="mono")
                frame.sample_rate = 16000
                frame.pts = second * 16000
            for packet in sound.encode(frame):
                container.mux(packet)
            while lines and (lines[0][0] < (second + 1) * 1000 or frame is None):
                milliseconds, index, text = lines.pop(0)
                data = text.encode("utf-8")
                packet = av.Packet(len(data).to_bytes(2, "big") + data if mp4 else data)
                packet.stream = streams[index]
                packet.pts = packet.dts = milliseconds
                packet.duration = 900
                packet.time_base = streams[index].time_base
                container.mux(packet)
    return path
