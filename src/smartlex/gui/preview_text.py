"""Picks the parts of a file's text worth showing in the preview panel. Qt-free."""

import re
from bisect import bisect_left, bisect_right
from typing import List, NamedTuple, Optional, Sequence

from smartlex.core.snippets import best_matches, find_matches
from smartlex.gui.result_formatting import clean_snippet, format_clock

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
    is_start: bool = False  # the line a recording plays from


def transcript_passages(text: str, matched_words: Sequence[str]) -> List[Passage]:
    """Returns the line to play from, where the searched words were said as the snippet shows them,
    with the lines around it, then other lines with as many of the words."""
    text = text[:MAX_TEXT_LENGTH]
    lines, starts, ends = [], [], []
    for line in _TIMED_LINE.finditer(text):
        hours, minutes, seconds, words = line.groups()
        start = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
        lines.append(Passage(words.strip(), format_clock(start), start))
        starts.append(line.start())
        ends.append(line.end())

    scores = [_count_matched_words(line.text, matched_words) for line in lines]
    best_score = max(scores, default=0)
    if best_score == 0:
        return [_shorten(line, []) for line in lines[:8]]

    # Words found only in the tags, such as the title, have no line to play from.
    group = best_matches(text, matched_words, has_timestamps=True)
    index = bisect_right(starts, group[0].start) - 1 if group else -1
    start_line = index if index >= 0 and group[0].start < ends[index] else None

    center = start_line if start_line is not None else scores.index(best_score)
    shown = set(range(max(0, center - 2), min(len(lines), center + 4)))
    shown.update([i for i, score in enumerate(scores) if score == best_score][:MAX_PASSAGES])
    return [
        _shorten(lines[i], matched_words)._replace(
            is_match=scores[i] == best_score or i == start_line, is_start=i == start_line
        )
        for i in sorted(shown)
    ]


def document_passages(text: str, matched_words: Sequence[str], with_places: bool = True) -> List[Passage]:
    """Returns the passages holding the most matched words, in document order.
    `with_places` adds the page, slide or sheet each one is on."""
    text = text[:MAX_TEXT_LENGTH]
    matches = find_matches(text, matched_words)
    match_starts = [match.start for match in matches]
    candidates = []
    covered_until = -1
    for match in matches:
        if match.start < covered_until:
            continue
        start = max(0, match.start - PASSAGE_LENGTH // 3)
        covered_until = start + PASSAGE_LENGTH
        inside = matches[bisect_left(match_starts, start) : bisect_left(match_starts, covered_until)]
        candidates.append((len({m.word for m in inside if m.end <= covered_until}), start))

    if not candidates:
        beginning = _passage_at(text, 0, 3 * PASSAGE_LENGTH, with_places)
        return [beginning] if beginning.text else []

    best = sorted(candidates, key=lambda candidate: (-candidate[0], candidate[1]))[:MAX_PASSAGES]
    return [_passage_at(text, start, PASSAGE_LENGTH, with_places) for _score, start in sorted(best, key=lambda c: c[1])]


def _shorten(line: Passage, matched_words: Sequence[str]) -> Passage:
    """Cuts a long spoken line down to the part around its first matched word."""
    if len(line.text) <= PASSAGE_LENGTH:
        return line
    matches = find_matches(line.text, matched_words, max_per_word=1)
    start = max(0, matches[0].start - PASSAGE_LENGTH // 3) if matches else 0
    return line._replace(text=_cut(line.text, start, PASSAGE_LENGTH))


def _count_matched_words(text: str, matched_words: Sequence[str]) -> int:
    return len({match.word for match in find_matches(text, matched_words, max_per_word=1)})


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
