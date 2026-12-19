"""Decodes audio and video files in parts, so that a day-long recording fits in memory."""

from typing import Iterator, List, NamedTuple

SAMPLE_RATE = 16000
PART_SECONDS = 30 * 60
# The end of a part is moved back by up to this much to a quiet moment, so no word is cut.
CUT_SEARCH_SECONDS = 20


class RecordingPart(NamedTuple):
    start_seconds: float
    samples: "numpy.ndarray"  # noqa: F821  (16 kHz mono, between -1 and 1)


def get_duration(file_path: str) -> float:
    """Returns the length in seconds, or 0 if the file does not say."""
    import av  # type: ignore

    with av.open(file_path, metadata_errors="ignore") as container:
        return (container.duration or 0) / av.time_base


def is_damaged_file(error: Exception) -> bool:
    """True if the file is not a playable recording, so trying again would not help."""
    import av  # type: ignore

    return isinstance(error, av.error.FFmpegError) and not isinstance(error, FileNotFoundError)


def read_parts(file_path: str) -> Iterator[RecordingPart]:
    """Yields the sound of a file. A video without a sound track yields nothing."""
    import av  # type: ignore
    import numpy as np

    part_samples = PART_SECONDS * SAMPLE_RATE
    chunks: List["np.ndarray"] = []
    buffered = 0
    finished = 0  # samples in the parts already yielded
    with av.open(file_path, metadata_errors="ignore") as container:
        if not container.streams.audio:
            return
        for chunk in _decode(container):
            chunks.append(chunk)
            buffered += len(chunk)
            if buffered >= part_samples:
                samples = np.concatenate(chunks)
                cut = _find_quiet_moment(samples)
                yield RecordingPart(finished / SAMPLE_RATE, _to_float(samples[:cut]))
                finished += cut
                chunks = [samples[cut:]]
                buffered = len(samples) - cut
    if buffered:
        yield RecordingPart(finished / SAMPLE_RATE, _to_float(np.concatenate(chunks)))


def _decode(container) -> Iterator["numpy.ndarray"]:  # noqa: F821
    import av  # type: ignore

    resampler = None
    sound_format = None
    for frame in _read_frames(container):
        frame.pts = None  # Gaps in the time stamps would stop the resampler
        frame_format = (frame.format.name, frame.layout.name, frame.sample_rate)
        if frame_format != sound_format:
            # The first frame, or a recording joined from different sources
            yield from _resample(resampler, None)
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            sound_format = frame_format
        yield from _resample(resampler, frame)
    yield from _resample(resampler, None)


def _read_frames(container) -> Iterator["av.AudioFrame"]:  # noqa: F821
    """Yields every frame that can be decoded, skipping damaged spots."""
    import av  # type: ignore

    packets = container.demux(audio=0)
    while True:
        try:
            packet = next(packets, None)
        except av.error.FFmpegError:
            return  # The file was cut off
        if packet is None:
            return
        try:
            yield from packet.decode()
        except av.error.InvalidDataError:
            continue


def _resample(resampler, frame) -> Iterator["numpy.ndarray"]:  # noqa: F821
    """Yields 16 kHz samples; without a frame, the last ones the resampler holds back."""
    if resampler is not None:
        for resampled in resampler.resample(frame):
            yield resampled.to_ndarray().reshape(-1)


def _find_quiet_moment(samples) -> int:
    """Returns the middle of the quietest tenth of a second near the end."""
    import numpy as np

    step = SAMPLE_RATE // 10
    steps = min(CUT_SEARCH_SECONDS * 10, len(samples) // step)
    tail_start = len(samples) - steps * step
    loudness = np.abs(samples[tail_start:].astype(np.float32)).reshape(steps, step).mean(axis=1)
    return tail_start + int(loudness.argmin()) * step + step // 2


def _to_float(samples):
    return samples.astype("float32") / 32768.0
