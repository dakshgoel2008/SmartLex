"""Picks the parts of a file's text worth showing in the preview panel. Qt-free."""

import re
from typing import List, NamedTuple, Optional, Sequence

from smartlex.gui.result_formatting import clean_snippet, format_clock, matched_words_pattern

# Very long files are previewed from their beginning only, to keep the panel instant.
MAX_TEXT_LENGTH = 1_000_000
PASSAGE_LENGTH = 220
MAX_PASSAGES = 5

_TIMED_LINE = re.compile(r"^\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\] ?(.*)$", re.MULTILINE)
_PLACE = re.compile(r"\[(Page \d+|Slide \d+|Chapter \d+|Sheet: [^\]]+)\]")


class Passage(NamedTuple):
    text: str
    place: str = ""  # "12:41", "Page 3" or ""
    start_seconds: Optional[int] = None
    is_match: bool = False


def transcript_passages(text: str, matched_words: Sequence[str]) -> List[Passage]:
    """Returns the best matching spoken line with the lines around it, then other matches."""
    lines = []
    for hours, minutes, seconds, words in _TIMED_LINE.findall(text[:MAX_TEXT_LENGTH]):
        start = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
        lines.append(Passage(words.strip(), format_clock(start), start))

    scores = [_count_matched_words(line.text, matched_words) for line in lines]
    best_score = max(scores, default=0)
    if best_score == 0:
        return [_shorten(line, []) for line in lines[:8]]

    best = scores.index(best_score)
    shown = set(range(max(0, best - 2), min(len(lines), best + 4)))
    shown.update([i for i, score in enumerate(scores) if score == best_score][:MAX_PASSAGES])
    return [_shorten(lines[i], matched_words)._replace(is_match=scores[i] == best_score) for i in sorted(shown)]


def document_passages(text: str, matched_words: Sequence[str], with_places: bool = True) -> List[Passage]:
    """Returns the passages holding the most matched words, in document order.
    `with_places` adds the page, slide or sheet each one is on."""
    text = text[:MAX_TEXT_LENGTH]
    pattern = matched_words_pattern(matched_words)
    candidates = []
    covered_until = -1
    if pattern is not None:
        for match in pattern.finditer(text):
            if match.start() < covered_until:
                continue
            start = max(0, match.start() - PASSAGE_LENGTH // 3)
            covered_until = start + PASSAGE_LENGTH
            candidates.append((_count_matched_words(text[start:covered_until], matched_words), start))

    if not candidates:
        beginning = _passage_at(text, 0, 3 * PASSAGE_LENGTH, with_places)
        return [beginning] if beginning.text else []

    best = sorted(candidates, key=lambda candidate: (-candidate[0], candidate[1]))[:MAX_PASSAGES]
    return [_passage_at(text, start, PASSAGE_LENGTH, with_places) for _score, start in sorted(best, key=lambda c: c[1])]


def _shorten(line: Passage, matched_words: Sequence[str]) -> Passage:
    """Cuts a long spoken line down to the part around its first matched word."""
    if len(line.text) <= PASSAGE_LENGTH:
        return line
    match = None
    pattern = matched_words_pattern(matched_words)
    if pattern is not None:
        match = pattern.search(line.text)
    start = max(0, match.start() - PASSAGE_LENGTH // 3) if match else 0
    return line._replace(text=_cut(line.text, start, PASSAGE_LENGTH))


def _count_matched_words(text: str, matched_words: Sequence[str]) -> int:
    lower_text = text.lower()
    return sum(1 for word in matched_words if word.lower() in lower_text)


def _passage_at(text: str, start: int, length: int, with_places: bool) -> Passage:
    if not with_places:
        return Passage(clean_snippet(_cut(text, start, length)))
    places = _PLACE.findall(text[: start + length // 3])
    return Passage(clean_snippet(_PLACE.sub(" ", _cut(text, start, length))), places[-1] if places else "")


def _cut(text: str, start: int, length: int) -> str:
    """Returns about `length` characters from `start`, without half words at the ends."""
    end = min(len(text), start + length)
    excerpt = text[start:end]
    if start > 0 and " " in excerpt:
        excerpt = "…" + excerpt.split(" ", 1)[1]
    if end < len(text) and " " in excerpt:
        excerpt = excerpt.rsplit(" ", 1)[0] + "…"
    return excerpt
