"""Finds what to transcribe in songs, where speech detection misses most of the singing."""

from typing import List, Optional, Tuple

from smartlex.core.recording import SAMPLE_RATE

STEP = SAMPLE_RATE // 10  # loudness is measured per tenth of a second
# Quieter sound is silence, room noise or a fade.
LOUD_DB = -40.0
# Speech detection finds over 93% of the sound of talks, but at most 81% of speech over music.
MIN_SPEECH_SHARE = 0.9
MAX_PAUSE_STEPS = 5  # shorter pauses stay inside a piece
MIN_PIECE_STEPS = 10  # shorter sounds are drum hits and clicks, unless they are speech
# Longer parts are cut at their quietest moment between 10 and 15 seconds in.
MIN_CUT_STEPS = 100
MAX_PIECE_STEPS = 150
BLOCK_STEPS = 6000  # loudness is measured ten minutes at a time, so it needs little memory


def find_music_pieces(samples, speech: List[dict]) -> Optional[List[dict]]:
    """Returns the {"start", "end"} sample positions to transcribe in 16 kHz audio that is mostly
    music: all its sound, in pieces of at most 15 s. None if `speech` is empty or holds nearly all.
    """
    import numpy as np

    # Without any voice it is an instrumental or noise, and its language could only be guessed.
    if not speech:
        return None
    levels = _levels(samples)
    in_speech = np.zeros(len(levels), dtype=bool)
    for span in speech:
        in_speech[span["start"] // STEP : -(-span["end"] // STEP)] = True
    has_sound = (levels > LOUD_DB) | in_speech
    if not has_sound.any() or in_speech[has_sound].mean() >= MIN_SPEECH_SHARE:
        return None

    pieces = []
    for start, end in _sound_parts(has_sound):
        while end - start > MAX_PIECE_STEPS:
            # The rest after the cut is never too short to keep.
            quiet = levels[start + MIN_CUT_STEPS : min(start + MAX_PIECE_STEPS, end - MIN_PIECE_STEPS)]
            cut = start + MIN_CUT_STEPS + int(quiet.argmin())
            pieces.append((start, cut))
            start = cut
        if end - start >= MIN_PIECE_STEPS or in_speech[start:end].any():
            pieces.append((start, end))
    # The last tenth of a second may be shorter than a step.
    last = len(levels)
    return [
        {"start": start * STEP, "end": len(samples) if end == last else end * STEP} for start, end in pieces
    ]


def opening(samples, spans: List[dict], seconds: float = 30.0):
    """The sound of the first of the `spans` joined, until it is `seconds` long. Needs one span."""
    import numpy as np

    clips = []
    length = 0
    for span in spans:
        clips.append(samples[span["start"] : span["end"]])
        length += span["end"] - span["start"]
        if length >= seconds * SAMPLE_RATE:
            break
    return np.concatenate(clips)


def _levels(samples):
    """The loudness in dB of each tenth of a second, without any constant offset."""
    import numpy as np

    samples = np.asarray(samples, dtype=np.float32)
    steps = len(samples) // STEP
    deviation = np.empty(steps, dtype=np.float32)
    for first in range(0, steps, BLOCK_STEPS):
        last = min(steps, first + BLOCK_STEPS)
        deviation[first:last] = samples[first * STEP : last * STEP].reshape(-1, STEP).std(axis=1)
    return 20 * np.log10(deviation + 1e-9)


def _sound_parts(has_sound) -> List[Tuple[int, int]]:
    """The (start, end) steps of each run of sound, with short pauses inside."""
    import numpy as np

    edges = np.flatnonzero(np.diff(np.concatenate(([0], has_sound.astype(np.int8), [0]))))
    parts: List[Tuple[int, int]] = []
    for start, end in zip(edges[::2].tolist(), edges[1::2].tolist()):
        if parts and start - parts[-1][1] <= MAX_PAUSE_STEPS:
            parts[-1] = (parts[-1][0], end)
        else:
            parts.append((start, end))
    return parts
