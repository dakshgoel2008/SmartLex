"""Fast speech-to-text on the CPU for European languages and Hindi."""

import importlib.util
from functools import lru_cache
from typing import Iterator, List, NamedTuple, Optional

from smartlex.core.logger import setup_logger
from smartlex.core.recording import SAMPLE_RATE
from smartlex.core.speech_models import cpu_threads, load_from_hub, load_whisper

logger = setup_logger(__name__)

# Change this when the models change, so that recordings are transcribed again.
ENGINE_ID = "fast-speech-1"

MAX_SEGMENT_SECONDS = 20
# Larger batches are no faster overall and need more memory.
SEGMENTS_PER_BATCH = 2


class SpeechModel(NamedTuple):
    kind: str
    repo: str
    revision: str


class SpeechSegment(NamedTuple):
    start: float
    end: float
    text: str


EUROPEAN_MODEL = SpeechModel(
    "nemo-parakeet-tdt-0.6b-v3",
    "istupakov/parakeet-tdt-0.6b-v3-onnx",
    "12905fe4f1766394867ef901b8ef4673a1f4fe2b",
)
HINDI_MODEL = SpeechModel(
    "nemo-conformer-ctc",
    "OpenVoiceOS-Model-Exports/ai4bharat-indicconformer-hi-onnx",
    "8960b8611af5b8c375d442d52907360176410c8b",
)
LANGUAGE_DETECTOR = "tiny"
# The repositories also hold larger versions that are not used.
MODEL_FILES = ["*.json", "*.txt", "*.int8.onnx", "nemo*.onnx"]

EUROPEAN_LANGUAGES = {
    "bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "hr", "hu", "it",
    "lt", "lv", "mt", "nl", "pl", "pt", "ro", "ru", "sk", "sl", "sv", "uk",
}
# Spoken Hindi and Urdu sound alike, and the detector sometimes calls Hindi Urdu.
HINDI_LANGUAGES = {"hi", "ur"}

_recognizer = None
_recognizer_model: Optional[SpeechModel] = None


def is_installed() -> bool:
    return all(importlib.util.find_spec(name) for name in ("onnx_asr", "faster_whisper"))


def prepare(language: str) -> None:
    """Loads the models most recordings need, downloading them once. Raises if that fails."""
    if not language:
        _load_language_detector()
    _load_recognizer(_model_for(language) or EUROPEAN_MODEL)


def unload() -> None:
    """Frees the memory held by the models."""
    global _recognizer, _recognizer_model
    _recognizer = _recognizer_model = None
    _load_language_detector.cache_clear()


def transcribe(audio, language: str) -> Iterator[SpeechSegment]:
    """Yields the spoken segments of 16 kHz mono audio. An empty `language` detects it."""
    spans = _find_speech(audio)
    if not spans:
        return
    language = language or _detect_language(audio, spans)
    model = _model_for(language)
    if model is None:
        logger.warning(f"Fast speech-to-text does not support the language '{language}'; nothing was transcribed.")
        return

    recognizer = _load_recognizer(model)
    for first in range(0, len(spans), SEGMENTS_PER_BATCH):
        batch = spans[first : first + SEGMENTS_PER_BATCH]
        clips = [audio[span["start"] : span["end"]] for span in batch]
        texts = recognizer.recognize(clips, sample_rate=SAMPLE_RATE)
        for span, text in zip(batch, texts):
            yield SpeechSegment(span["start"] / SAMPLE_RATE, span["end"] / SAMPLE_RATE, text)


def _model_for(language: str) -> Optional[SpeechModel]:
    if language in HINDI_LANGUAGES:
        return HINDI_MODEL
    if language in EUROPEAN_LANGUAGES:
        return EUROPEAN_MODEL
    return None


def _load_recognizer(model: SpeechModel):
    """Returns the recognizer, replacing the previous one: each needs about 1 GB of memory."""
    global _recognizer, _recognizer_model
    if _recognizer_model == model:
        return _recognizer
    _recognizer = _recognizer_model = None

    import onnx_asr  # type: ignore
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = cpu_threads()
    # The arena keeps memory for the longest segment so far and never gives it back.
    options.enable_cpu_mem_arena = False

    def create(folder: str):
        return onnx_asr.load_model(
            model.kind,
            folder,
            quantization="int8",
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    _recognizer = load_from_hub(model.repo, model.revision, MODEL_FILES, create)
    _recognizer_model = model
    return _recognizer


@lru_cache(maxsize=1)
def _load_language_detector():
    return load_whisper(LANGUAGE_DETECTOR)


def _find_speech(audio) -> List[dict]:
    """Returns the {"start", "end"} sample positions of speech, split at pauses."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps  # type: ignore

    options = VadOptions(
        max_speech_duration_s=MAX_SEGMENT_SECONDS, min_silence_duration_ms=500, speech_pad_ms=200
    )
    return get_speech_timestamps(audio, options)


def _detect_language(audio, spans: List[dict]) -> str:
    """Detects the language from the first 30 seconds of speech."""
    import numpy as np

    clips = []
    seconds = 0.0
    for span in spans:
        clips.append(audio[span["start"] : span["end"]])
        seconds += (span["end"] - span["start"]) / SAMPLE_RATE
        if seconds >= 30:
            break
    return _load_language_detector().detect_language(np.concatenate(clips))[0]
