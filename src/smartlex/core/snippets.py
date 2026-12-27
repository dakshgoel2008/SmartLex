"""Finds the searched words in a file's text, and cuts the snippet shown on its result card."""

import re
from re import Match as Match_
from typing import Dict, List, NamedTuple, Optional, Pattern, Sequence, Tuple

from smartlex.core.cpp_core import core
from smartlex.core.text_extraction import FILE_NOTE_PATTERN, LINE_TIMESTAMP_PATTERN

# Enough to choose the best place; more would only slow down very long files.
MAX_MATCHES_PER_WORD = 5_000
SNIPPET_LENGTH = 160

# Where a passage is in a file, such as "[Page 3]"; snippets start with the one they are in.
_PLACE = re.compile(r"\[(?:Page\s+\d+|Slide\s+\d+|Sheet:\s*[^\]\n]{1,100}|Chapter\s+\d+|OCR)\]")
# A line timestamp, once a snippet's lines are joined.
_TIME = re.compile(r"\[(?:\d{1,2}:)?\d{1,2}:\d{2}\]")
_NOT_SPACE = re.compile(r"\S")


class Match(NamedTuple):
    start: int     # character offsets in the text
    end: int
    word: int      # index of the searched word
    position: int  # word number in the text, to tell words side by side
    exact: bool    # False for another form, such as "runs" for "running"


def find_matches(text: str, words: Sequence[str], max_per_word: int = MAX_MATCHES_PER_WORD) -> List[Match]:
    """Finds the words of the text that are searched words or other forms of them,
    splitting words exactly as the search index does."""
    words = [word for word in words if word]
    if not text or not words:
        return []
    try:
        found = core.find_words(text, words, max_per_word)
    except UnicodeEncodeError:
        # Lone surrogates; "surrogatepass" still gives one code point per character.
        found = core.find_words(
            text.encode("utf-8", "surrogatepass"),
            [word.encode("utf-8", "surrogatepass") for word in words],
            max_per_word,
        )
    return list(map(Match._make, found))


def best_group(matches: Sequence[Match], length: int) -> Tuple[int, int]:
    """Returns the slice of matches, within `length` characters, with the most different words,
    then the most of them side by side, then the most exact forms, then the different words
    closest together. The first one wins ties."""
    # side_by_side[i] counts neighbouring pairs of different words among matches[:i + 1]
    side_by_side = [0]
    for before, after in zip(matches, matches[1:]):
        pair = after.position == before.position + 1 and after.word != before.word
        side_by_side.append(side_by_side[-1] + pair)

    words: Dict[int, int] = {}
    exact_words: Dict[int, int] = {}
    best, best_score = (0, 0), None
    last = 0
    for first, match in enumerate(matches):
        while last <= first or (last < len(matches) and matches[last].end <= match.start + length):
            _count(words, matches[last].word, 1)
            if matches[last].exact:
                _count(exact_words, matches[last].word, 1)
            last += 1
        score = (
            len(words),
            side_by_side[last - 1] - side_by_side[first],
            len(exact_words),
            -_span_of_all_words(matches, first, last, len(words)),
        )
        if best_score is None or score > best_score:
            best, best_score = (first, last), score
        _count(words, match.word, -1)
        if match.exact:
            _count(exact_words, match.word, -1)
    return best


def _span_of_all_words(matches: Sequence[Match], first: int, last: int, word_count: int) -> int:
    """Characters from matches[first] until each different word of matches[first:last] was seen,
    so that "Harbour Song ... the harbour lights" loses to "the harbour lights"."""
    seen = set()
    for index in range(first, last):
        seen.add(matches[index].word)
        if len(seen) == word_count:
            return matches[index].end - matches[first].start
    return matches[last - 1].end - matches[first].start


def _count(counts: Dict[int, int], word: int, change: int) -> None:
    counts[word] = counts.get(word, 0) + change
    if not counts[word]:
        del counts[word]


def best_matches(text: str, words: Sequence[str], has_timestamps: bool = False, length: int = SNIPPET_LENGTH) -> List[Match]:
    """The matches at the place with the most searched words: the place a snippet shows and a
    recording plays from."""
    matches = find_matches(hide_line_timestamps(text) if has_timestamps else text, words)
    if not matches:
        return []
    first, last = best_group(matches, length)
    return matches[first:last]


def hide_line_timestamps(text: str) -> str:
    """Blanks out line timestamps, which the index leaves out, keeping every offset."""
    return LINE_TIMESTAMP_PATTERN.sub(lambda stamp: " " * len(stamp.group()), text)


def make_snippet(text: str, words: Sequence[str], has_timestamps: bool = False, length: int = SNIPPET_LENGTH) -> str:
    """Cuts about `length` characters around the place with the most searched words, after
    the page or time it is on, like "[Page 3] ...the final budget...". Spaces become single."""
    group = best_matches(text, words, has_timestamps, length)
    if not group:
        return _beginning(text, length)

    group_start, group_end = group[0].start, group[-1].end
    before_start = max(0, group_start - 4 * length)
    line = _last_marker(text, group_start, LINE_TIMESTAMP_PATTERN) if has_timestamps else None
    if line is not None:
        # The snippet of a recording starts in the line its words were said in, so its time is theirs.
        before_start = max(before_start, line.end())
    starts_line = line is not None and before_start == line.end()
    after_end = group_end + 4 * length
    before = " ".join(text[before_start:group_start].split())
    whole_group = " ".join(text[group_start:group_end].split())
    after = " ".join(text[group_end:after_end].split())

    # Only a word longer than the snippet makes a group too long.
    group = _head(whole_group, length)
    if len(group) < len(whole_group):
        after = ""
    room = length - len(group)
    after_part = _head(after, room - min(len(before), room // 3))
    before_part = _tail(before, room - len(after_part))
    before_part = _without_cut_marker(before, before_part, _TIME if has_timestamps else _PLACE)
    before_part = _without_cut_marker(before, before_part, FILE_NOTE_PATTERN)

    snippet = group
    if before_part:
        snippet = before_part + (" " if text[group_start - 1].isspace() else "") + snippet
    if after_part:
        snippet += (" " if text[group_end].isspace() else "") + after_part
    # A note about the file is left out without a mark, as cards never show it.
    skipped = FILE_NOTE_PATTERN.sub("", before[: len(before) - len(before_part)])
    if _NOT_SPACE.search(skipped) or (not starts_line and _NOT_SPACE.search(text, 0, before_start)):
        snippet = "..." + snippet
    if len(group) < len(whole_group) or len(after_part) < len(after) or _NOT_SPACE.search(text, after_end):
        snippet += "..."

    marker = _last_marker(text, group_start, LINE_TIMESTAMP_PATTERN if has_timestamps else _PLACE)
    if marker is not None and marker.group() not in snippet:
        snippet = f"{marker.group()} {snippet}"
    return snippet


def _beginning(text: str, length: int) -> str:
    first_letter = _NOT_SPACE.search(text)
    if first_letter is None:
        return ""
    end = first_letter.start() + 4 * length
    beginning = " ".join(text[first_letter.start() : end].split())
    snippet = _head(beginning, length)
    if len(snippet) < len(beginning) or _NOT_SPACE.search(text, end):
        snippet += "..."
    return snippet


def _head(text: str, length: int) -> str:
    """The text's first `length` characters at most, without a half word at the end."""
    if len(text) <= length:
        return text
    cut = text.rfind(" ", 0, length + 1)
    return text[:cut] if cut > 0 else text[:length]


def _tail(text: str, length: int) -> str:
    """The text's last `length` characters at most, without a half word at the start."""
    if len(text) <= length:
        return text
    cut = text.find(" ", len(text) - length - 1)
    return text[cut + 1 :] if cut != -1 else text[len(text) - length :]


def _without_cut_marker(before: str, before_part: str, marker_pattern: Pattern[str]) -> str:
    """Drops the end of a marker, like "4] text" of "[Page 4] text", from a snippet's start."""
    cut = len(before) - len(before_part)
    for marker in marker_pattern.finditer(before):
        if marker.start() < cut < marker.end():
            return before[marker.end() :].lstrip()
    return before_part


def _last_marker(text: str, end: int, marker_pattern: Pattern[str]) -> Optional[Match_]:
    """Returns the last marker, such as "[Page 3]", that ends before `end`, or None."""
    start, reach = end, 2_000
    while start > 0:
        start = max(0, start - reach)
        markers = list(marker_pattern.finditer(text, start, end))
        if markers:
            return markers[-1]
        reach *= 8
    return None
