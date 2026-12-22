"""Prints the kSeparatorRanges table of cpp/src/tokenizer.cpp from the Unicode data of this Python."""

import sys
import unicodedata

# Punctuation, symbols, spaces and control characters.
SEPARATOR_CATEGORIES = {"Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po", "Sm", "Sc", "Sk", "So", "Zs", "Zl", "Zp", "Cc"}

# Blocks that always split words, including their invisible and not yet used characters.
SEPARATOR_BLOCKS = [(0x2000, 0x206F), (0x2500, 0x27BF), (0xFEFF, 0xFEFF), (0x1F300, 0x1FAFF)]

# Braille, SignWriting and parts of Chinese characters are symbols that stand for letters.
WORD_BLOCKS = [(0x2800, 0x28FF), (0x2E80, 0x2FFF), (0x31C0, 0x31EF), (0x1D800, 0x1DAAF)]


def in_blocks(code_point, blocks):
    return any(first <= code_point <= last for first, last in blocks)


def is_separator(code_point):
    if in_blocks(code_point, WORD_BLOCKS):
        return False
    return in_blocks(code_point, SEPARATOR_BLOCKS) or unicodedata.category(chr(code_point)) in SEPARATOR_CATEGORIES


def separator_ranges():
    """[first, last] code point ranges of separators above ASCII, which the tokenizer handles itself."""
    ranges = []
    for code_point in range(0x80, sys.maxunicode + 1):
        if not is_separator(code_point):
            continue
        if ranges and ranges[-1][1] == code_point - 1:
            ranges[-1][1] = code_point
        else:
            ranges.append([code_point, code_point])
    return ranges


if __name__ == "__main__":
    ranges = separator_ranges()
    print(f"// Made by cpp/tools/separator_ranges.py from Unicode {unicodedata.unidata_version}.")
    print("constexpr CodePointRange kSeparatorRanges[] = {")
    for start in range(0, len(ranges), 4):
        row = ", ".join(f"{{0x{first:04X}, 0x{last:04X}}}" for first, last in ranges[start:start + 4])
        print(f"    {row},")
    print("};")
