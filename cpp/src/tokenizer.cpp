#include "smartlex/tokenizer.hpp"

#include <algorithm>
#include <bitset>
#include <cmath>
#include <cstdlib>
#include <iterator>
#include <unordered_map>

namespace smartlex {

namespace {

inline bool is_ascii_vowel(char c) {
    return c == 'a' || c == 'e' || c == 'i' || c == 'o' || c == 'u' || c == 'y';
}

inline bool contains_vowel(const std::string& s, size_t end_pos) {
    for (size_t i = 0; i < end_pos; ++i) {
        if (is_ascii_vowel(s[i])) {
            return true;
        }
    }
    return false;
}

inline bool contains_digit(const std::string& s) {
    for (unsigned char c : s) {
        if (c >= '0' && c <= '9') {
            return true;
        }
    }
    return false;
}

inline bool is_word_byte(unsigned char c) {
    return (c >= 'a' && c <= 'z') ||
           (c >= 'A' && c <= 'Z') ||
           (c >= '0' && c <= '9') ||
           (c >= 0x80);  // Preserve UTF-8 multi-byte characters
}

inline bool ends_with(const std::string& word, const std::string& suffix) {
    if (word.size() < suffix.size()) {
        return false;
    }
    return word.compare(word.size() - suffix.size(), suffix.size(), suffix) == 0;
}

enum class CharKind { Word, Separator, Ignorable };

struct CodePointRange {
    uint32_t first;
    uint32_t last;
};

// Made by cpp/tools/separator_ranges.py from Unicode 16.0.0.
constexpr CodePointRange kSeparatorRanges[] = {
    {0x0080, 0x00A9}, {0x00AB, 0x00AC}, {0x00AE, 0x00B1}, {0x00B4, 0x00B4},
    {0x00B6, 0x00B8}, {0x00BB, 0x00BB}, {0x00BF, 0x00BF}, {0x00D7, 0x00D7},
    {0x00F7, 0x00F7}, {0x02C2, 0x02C5}, {0x02D2, 0x02DF}, {0x02E5, 0x02EB},
    {0x02ED, 0x02ED}, {0x02EF, 0x02FF}, {0x0375, 0x0375}, {0x037E, 0x037E},
    {0x0384, 0x0385}, {0x0387, 0x0387}, {0x03F6, 0x03F6}, {0x0482, 0x0482},
    {0x055A, 0x055F}, {0x0589, 0x058A}, {0x058D, 0x058F}, {0x05BE, 0x05BE},
    {0x05C0, 0x05C0}, {0x05C3, 0x05C3}, {0x05C6, 0x05C6}, {0x05F3, 0x05F4},
    {0x0606, 0x060F}, {0x061B, 0x061B}, {0x061D, 0x061F}, {0x066A, 0x066D},
    {0x06D4, 0x06D4}, {0x06DE, 0x06DE}, {0x06E9, 0x06E9}, {0x06FD, 0x06FE},
    {0x0700, 0x070D}, {0x07F6, 0x07F9}, {0x07FE, 0x07FF}, {0x0830, 0x083E},
    {0x085E, 0x085E}, {0x0888, 0x0888}, {0x0964, 0x0965}, {0x0970, 0x0970},
    {0x09F2, 0x09F3}, {0x09FA, 0x09FB}, {0x09FD, 0x09FD}, {0x0A76, 0x0A76},
    {0x0AF0, 0x0AF1}, {0x0B70, 0x0B70}, {0x0BF3, 0x0BFA}, {0x0C77, 0x0C77},
    {0x0C7F, 0x0C7F}, {0x0C84, 0x0C84}, {0x0D4F, 0x0D4F}, {0x0D79, 0x0D79},
    {0x0DF4, 0x0DF4}, {0x0E3F, 0x0E3F}, {0x0E4F, 0x0E4F}, {0x0E5A, 0x0E5B},
    {0x0F01, 0x0F17}, {0x0F1A, 0x0F1F}, {0x0F34, 0x0F34}, {0x0F36, 0x0F36},
    {0x0F38, 0x0F38}, {0x0F3A, 0x0F3D}, {0x0F85, 0x0F85}, {0x0FBE, 0x0FC5},
    {0x0FC7, 0x0FCC}, {0x0FCE, 0x0FDA}, {0x104A, 0x104F}, {0x109E, 0x109F},
    {0x10FB, 0x10FB}, {0x1360, 0x1368}, {0x1390, 0x1399}, {0x1400, 0x1400},
    {0x166D, 0x166E}, {0x1680, 0x1680}, {0x169B, 0x169C}, {0x16EB, 0x16ED},
    {0x1735, 0x1736}, {0x17D4, 0x17D6}, {0x17D8, 0x17DB}, {0x1800, 0x180A},
    {0x1940, 0x1940}, {0x1944, 0x1945}, {0x19DE, 0x19FF}, {0x1A1E, 0x1A1F},
    {0x1AA0, 0x1AA6}, {0x1AA8, 0x1AAD}, {0x1B4E, 0x1B4F}, {0x1B5A, 0x1B6A},
    {0x1B74, 0x1B7F}, {0x1BFC, 0x1BFF}, {0x1C3B, 0x1C3F}, {0x1C7E, 0x1C7F},
    {0x1CC0, 0x1CC7}, {0x1CD3, 0x1CD3}, {0x1FBD, 0x1FBD}, {0x1FBF, 0x1FC1},
    {0x1FCD, 0x1FCF}, {0x1FDD, 0x1FDF}, {0x1FED, 0x1FEF}, {0x1FFD, 0x1FFE},
    {0x2000, 0x206F}, {0x207A, 0x207E}, {0x208A, 0x208E}, {0x20A0, 0x20C0},
    {0x2100, 0x2101}, {0x2103, 0x2106}, {0x2108, 0x2109}, {0x2114, 0x2114},
    {0x2116, 0x2118}, {0x211E, 0x2123}, {0x2125, 0x2125}, {0x2127, 0x2127},
    {0x2129, 0x2129}, {0x212E, 0x212E}, {0x213A, 0x213B}, {0x2140, 0x2144},
    {0x214A, 0x214D}, {0x214F, 0x214F}, {0x218A, 0x218B}, {0x2190, 0x2429},
    {0x2440, 0x244A}, {0x249C, 0x24E9}, {0x2500, 0x27FF}, {0x2900, 0x2B73},
    {0x2B76, 0x2B95}, {0x2B97, 0x2BFF}, {0x2CE5, 0x2CEA}, {0x2CF9, 0x2CFC},
    {0x2CFE, 0x2CFF}, {0x2D70, 0x2D70}, {0x2E00, 0x2E2E}, {0x2E30, 0x2E5D},
    {0x3000, 0x3004}, {0x3008, 0x3020}, {0x3030, 0x3030}, {0x3036, 0x3037},
    {0x303D, 0x303F}, {0x309B, 0x309C}, {0x30A0, 0x30A0}, {0x30FB, 0x30FB},
    {0x3190, 0x3191}, {0x3196, 0x319F}, {0x3200, 0x321E}, {0x322A, 0x3247},
    {0x3250, 0x3250}, {0x3260, 0x327F}, {0x328A, 0x32B0}, {0x32C0, 0x33FF},
    {0x4DC0, 0x4DFF}, {0xA490, 0xA4C6}, {0xA4FE, 0xA4FF}, {0xA60D, 0xA60F},
    {0xA673, 0xA673}, {0xA67E, 0xA67E}, {0xA6F2, 0xA6F7}, {0xA700, 0xA716},
    {0xA720, 0xA721}, {0xA789, 0xA78A}, {0xA828, 0xA82B}, {0xA836, 0xA839},
    {0xA874, 0xA877}, {0xA8CE, 0xA8CF}, {0xA8F8, 0xA8FA}, {0xA8FC, 0xA8FC},
    {0xA92E, 0xA92F}, {0xA95F, 0xA95F}, {0xA9C1, 0xA9CD}, {0xA9DE, 0xA9DF},
    {0xAA5C, 0xAA5F}, {0xAA77, 0xAA79}, {0xAADE, 0xAADF}, {0xAAF0, 0xAAF1},
    {0xAB5B, 0xAB5B}, {0xAB6A, 0xAB6B}, {0xABEB, 0xABEB}, {0xFB29, 0xFB29},
    {0xFBB2, 0xFBC2}, {0xFD3E, 0xFD4F}, {0xFDCF, 0xFDCF}, {0xFDFC, 0xFDFF},
    {0xFE10, 0xFE19}, {0xFE30, 0xFE52}, {0xFE54, 0xFE66}, {0xFE68, 0xFE6B},
    {0xFEFF, 0xFEFF}, {0xFF01, 0xFF0F}, {0xFF1A, 0xFF20}, {0xFF3B, 0xFF40},
    {0xFF5B, 0xFF65}, {0xFFE0, 0xFFE6}, {0xFFE8, 0xFFEE}, {0xFFFC, 0xFFFD},
    {0x10100, 0x10102}, {0x10137, 0x1013F}, {0x10179, 0x10189}, {0x1018C, 0x1018E},
    {0x10190, 0x1019C}, {0x101A0, 0x101A0}, {0x101D0, 0x101FC}, {0x1039F, 0x1039F},
    {0x103D0, 0x103D0}, {0x1056F, 0x1056F}, {0x10857, 0x10857}, {0x10877, 0x10878},
    {0x1091F, 0x1091F}, {0x1093F, 0x1093F}, {0x10A50, 0x10A58}, {0x10A7F, 0x10A7F},
    {0x10AC8, 0x10AC8}, {0x10AF0, 0x10AF6}, {0x10B39, 0x10B3F}, {0x10B99, 0x10B9C},
    {0x10D6E, 0x10D6E}, {0x10D8E, 0x10D8F}, {0x10EAD, 0x10EAD}, {0x10F55, 0x10F59},
    {0x10F86, 0x10F89}, {0x11047, 0x1104D}, {0x110BB, 0x110BC}, {0x110BE, 0x110C1},
    {0x11140, 0x11143}, {0x11174, 0x11175}, {0x111C5, 0x111C8}, {0x111CD, 0x111CD},
    {0x111DB, 0x111DB}, {0x111DD, 0x111DF}, {0x11238, 0x1123D}, {0x112A9, 0x112A9},
    {0x113D4, 0x113D5}, {0x113D7, 0x113D8}, {0x1144B, 0x1144F}, {0x1145A, 0x1145B},
    {0x1145D, 0x1145D}, {0x114C6, 0x114C6}, {0x115C1, 0x115D7}, {0x11641, 0x11643},
    {0x11660, 0x1166C}, {0x116B9, 0x116B9}, {0x1173C, 0x1173F}, {0x1183B, 0x1183B},
    {0x11944, 0x11946}, {0x119E2, 0x119E2}, {0x11A3F, 0x11A46}, {0x11A9A, 0x11A9C},
    {0x11A9E, 0x11AA2}, {0x11B00, 0x11B09}, {0x11BE1, 0x11BE1}, {0x11C41, 0x11C45},
    {0x11C70, 0x11C71}, {0x11EF7, 0x11EF8}, {0x11F43, 0x11F4F}, {0x11FD5, 0x11FF1},
    {0x11FFF, 0x11FFF}, {0x12470, 0x12474}, {0x12FF1, 0x12FF2}, {0x16A6E, 0x16A6F},
    {0x16AF5, 0x16AF5}, {0x16B37, 0x16B3F}, {0x16B44, 0x16B45}, {0x16D6D, 0x16D6F},
    {0x16E97, 0x16E9A}, {0x16FE2, 0x16FE2}, {0x1BC9C, 0x1BC9C}, {0x1BC9F, 0x1BC9F},
    {0x1CC00, 0x1CCEF}, {0x1CD00, 0x1CEB3}, {0x1CF50, 0x1CFC3}, {0x1D000, 0x1D0F5},
    {0x1D100, 0x1D126}, {0x1D129, 0x1D164}, {0x1D16A, 0x1D16C}, {0x1D183, 0x1D184},
    {0x1D18C, 0x1D1A9}, {0x1D1AE, 0x1D1EA}, {0x1D200, 0x1D241}, {0x1D245, 0x1D245},
    {0x1D300, 0x1D356}, {0x1D6C1, 0x1D6C1}, {0x1D6DB, 0x1D6DB}, {0x1D6FB, 0x1D6FB},
    {0x1D715, 0x1D715}, {0x1D735, 0x1D735}, {0x1D74F, 0x1D74F}, {0x1D76F, 0x1D76F},
    {0x1D789, 0x1D789}, {0x1D7A9, 0x1D7A9}, {0x1D7C3, 0x1D7C3}, {0x1E14F, 0x1E14F},
    {0x1E2FF, 0x1E2FF}, {0x1E5FF, 0x1E5FF}, {0x1E95E, 0x1E95F}, {0x1ECAC, 0x1ECAC},
    {0x1ECB0, 0x1ECB0}, {0x1ED2E, 0x1ED2E}, {0x1EEF0, 0x1EEF1}, {0x1F000, 0x1F02B},
    {0x1F030, 0x1F093}, {0x1F0A0, 0x1F0AE}, {0x1F0B1, 0x1F0BF}, {0x1F0C1, 0x1F0CF},
    {0x1F0D1, 0x1F0F5}, {0x1F10D, 0x1F1AD}, {0x1F1E6, 0x1F202}, {0x1F210, 0x1F23B},
    {0x1F240, 0x1F248}, {0x1F250, 0x1F251}, {0x1F260, 0x1F265}, {0x1F300, 0x1FB92},
    {0x1FB94, 0x1FBEF},
};

// Characters written inside words that do not change them.
bool is_ignorable(uint32_t cp) {
    return cp == 0x00AD || cp == 0x1806 ||                     // soft hyphens
           cp == 0x200C || cp == 0x200D ||                     // zero-width (non-)joiners
           (cp >= 0x055B && cp <= 0x055F && cp != 0x055D) ||   // Armenian stress and question marks
           (cp >= 0x20D0 && cp <= 0x20FF) ||                   // marks drawn over symbols, such as vector arrows
           (cp >= 0xFE00 && cp <= 0xFE0F) ||                   // variation selectors, as in emoji
           (cp >= 0xE0000 && cp <= 0xE007F) ||                 // tags, as in some flag emoji
           (cp >= 0xE0100 && cp <= 0xE01EF);                   // variation selectors of Chinese characters
}

// One bit per character below U+10000, filled once from kSeparatorRanges.
const std::bitset<0x10000>& bmp_separators() {
    static const std::bitset<0x10000> bits = [] {
        std::bitset<0x10000> b;
        for (const CodePointRange& r : kSeparatorRanges) {
            for (uint32_t cp = r.first; cp <= r.last && cp < 0x10000; ++cp) {
                b.set(cp);
            }
        }
        return b;
    }();
    return bits;
}

// Punctuation, symbols and spaces of every script separate words; letters, digits and
// combining marks of every script are part of words.
CharKind classify_code_point(uint32_t cp) {
    if (is_ignorable(cp)) {
        return CharKind::Ignorable;
    }
    if (cp < 0x10000) {
        return bmp_separators()[cp] ? CharKind::Separator : CharKind::Word;
    }
    // The first range that ends at or after cp is the only one that can hold it.
    const CodePointRange* range = std::lower_bound(
        std::begin(kSeparatorRanges), std::end(kSeparatorRanges), cp,
        [](const CodePointRange& r, uint32_t value) { return r.last < value; });
    if (range != std::end(kSeparatorRanges) && range->first <= cp) {
        return CharKind::Separator;
    }
    return CharKind::Word;
}

constexpr uint32_t kInvalidCodePoint = 0xFFFFFFFF;

// Reads the UTF-8 character at text[pos] and advances pos past it. Invalid bytes are
// returned one at a time as word bytes with code_point = kInvalidCodePoint.
CharKind read_char(const std::string& text, size_t& pos, uint32_t& code_point) {
    code_point = kInvalidCodePoint;
    unsigned char lead = static_cast<unsigned char>(text[pos]);
    if (lead < 0x80) {
        pos += 1;
        code_point = lead;
        return is_word_byte(lead) ? CharKind::Word : CharKind::Separator;
    }

    size_t length = 0;
    if ((lead & 0xE0) == 0xC0) {
        length = 2;
    } else if ((lead & 0xF0) == 0xE0) {
        length = 3;
    } else if ((lead & 0xF8) == 0xF0) {
        length = 4;
    }
    if (length == 0 || pos + length > text.size()) {
        pos += 1;
        return CharKind::Word;
    }

    uint32_t cp = lead & (0x7F >> length);
    for (size_t k = 1; k < length; ++k) {
        unsigned char next = static_cast<unsigned char>(text[pos + k]);
        if ((next & 0xC0) != 0x80) {
            pos += 1;
            return CharKind::Word;
        }
        cp = (cp << 6) | (next & 0x3F);
    }
    pos += length;
    code_point = cp;
    return classify_code_point(cp);
}

// Lowercases ASCII, Latin-1, Latin Extended-A, Greek and Cyrillic capital letters.
uint32_t to_lower_code_point(uint32_t cp) {
    if (cp >= 'A' && cp <= 'Z') return cp + 0x20;
    if (cp >= 0x00C0 && cp <= 0x00DE && cp != 0x00D7) return cp + 0x20;
    if (cp == 0x0130) return 'i';  // capital I with dot above
    if (cp >= 0x0100 && cp <= 0x0137 && cp % 2 == 0) return cp + 1;
    if (cp >= 0x0139 && cp <= 0x0148 && cp % 2 == 1) return cp + 1;
    if (cp >= 0x014A && cp <= 0x0177 && cp % 2 == 0) return cp + 1;
    if (cp == 0x0178) return 0x00FF;
    if (cp >= 0x0179 && cp <= 0x017E && cp % 2 == 1) return cp + 1;
    if (cp >= 0x0391 && cp <= 0x03A9 && cp != 0x03A2) return cp + 0x20;
    if (cp >= 0x0410 && cp <= 0x042F) return cp + 0x20;
    if (cp >= 0x0400 && cp <= 0x040F) return cp + 0x50;
    return cp;
}

void append_utf8(std::string& out, uint32_t cp) {
    if (cp < 0x80) {
        out.push_back(static_cast<char>(cp));
    } else if (cp < 0x800) {
        out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    } else if (cp < 0x10000) {
        out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
        out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    } else {
        out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
        out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    }
}

// Appends the lowercase form of the character text[start, end) to `out`.
void append_lowercase_char(std::string& out, const std::string& text,
                           size_t start, size_t end, uint32_t code_point) {
    if (code_point == kInvalidCodePoint) {
        out.append(text, start, end - start);
        return;
    }
    append_utf8(out, to_lower_code_point(code_point));
}

}  // namespace

std::string Tokenizer::normalize_word(const std::string& word) {
    std::string out;
    out.reserve(word.size());
    size_t pos = 0;
    uint32_t code_point = 0;
    while (pos < word.size()) {
        size_t start = pos;
        if (read_char(word, pos, code_point) == CharKind::Word) {
            append_lowercase_char(out, word, start, pos, code_point);
        }
    }
    return out;
}

std::string Tokenizer::stem_word(const std::string& word) {
    // Never stem short words (<= 3 chars) or tokens with numbers (e.g., "2024", "mp4").
    if (word.size() <= 3 || contains_digit(word)) {
        return word;
    }

    std::string w = word;

    // Step 1: Handle plural suffixes (-sses, -ies, -es, -s)
    if (ends_with(w, "sses")) {
        w.resize(w.size() - 2);  // "classes" -> "class"
    } else if (ends_with(w, "ies") && w.size() > 4) {
        w.resize(w.size() - 3);
        w.push_back('i');        // "studies" -> "studi"
    } else if (ends_with(w, "ss") || ends_with(w, "us") || ends_with(w, "is")) {
        // Keep words like "class", "status", "analysis" unchanged
    } else if ((ends_with(w, "ches") || ends_with(w, "shes") ||
                ends_with(w, "xes") || ends_with(w, "zes")) && w.size() > 4) {
        w.resize(w.size() - 2);  // "searches" -> "search", "boxes" -> "box"
    } else if (ends_with(w, "s") && w.size() > 3) {
        w.resize(w.size() - 1);  // "algorithms" -> "algorithm"
    }

    // Step 2: Handle common derivational suffixes (-ization, -ation, -ment, -ness)
    if (ends_with(w, "ization") && w.size() >= 10) {
        w.resize(w.size() - 7);
        w += "ize";              // "optimization" -> "optimize"
    } else if (ends_with(w, "ation") && w.size() >= 8) {
        w.resize(w.size() - 5);  // "creation" -> "cre" / "generation" -> "gener"
    } else if ((ends_with(w, "ment") || ends_with(w, "ness")) && w.size() >= 8) {
        w.resize(w.size() - 4);  // "management" -> "manage"
    }

    // Step 3: Handle verbal suffixes (-ing, -ed)
    bool stripped_verb_suffix = false;
    if (ends_with(w, "ing") && w.size() >= 6 && contains_vowel(w, w.size() - 3)) {
        w.resize(w.size() - 3);
        stripped_verb_suffix = true;
    } else if (ends_with(w, "ed") && w.size() >= 5 && contains_vowel(w, w.size() - 2)) {
        w.resize(w.size() - 2);
        stripped_verb_suffix = true;
    }

    if (stripped_verb_suffix && w.size() >= 3) {
        // Collapse doubled trailing consonants after stripping -ing/-ed:
        // "running" -> "runn" -> "run", "stopped" -> "stopp" -> "stop"
        char last = w[w.size() - 1];
        char prev = w[w.size() - 2];
        if (last == prev &&
            (last == 'b' || last == 'd' || last == 'g' || last == 'm' ||
             last == 'n' || last == 'p' || last == 'r' || last == 't')) {
            w.pop_back();
        }
    }

    // Step 4: Strip silent trailing 'e' on words >= 5 chars so "optimize" -> "optimiz"
    // matches "optimizing" -> "optimiz" and "optimization" -> "optimiz"
    if (w.size() >= 5 && w.back() == 'e' && contains_vowel(w, w.size() - 1)) {
        w.pop_back();
    }

    // Step 5: Normalize trailing 'y' to 'i' on words > 4 chars so "study" matches "studies"
    if (w.size() > 4 && w.back() == 'y' && !is_ascii_vowel(w[w.size() - 2])) {
        w.back() = 'i';
    }

    return w;
}

std::vector<Token> Tokenizer::tokenize(const std::string& raw_text) {
    std::vector<Token> tokens;
    tokens.reserve(raw_text.size() / 6);

    std::string current;
    current.reserve(32);
    uint32_t position = 0;

    size_t pos = 0;
    uint32_t code_point = 0;
    while (pos < raw_text.size()) {
        size_t start = pos;
        CharKind kind = read_char(raw_text, pos, code_point);
        if (kind == CharKind::Word) {
            append_lowercase_char(current, raw_text, start, pos, code_point);
        } else if (kind == CharKind::Separator && !current.empty()) {
            tokens.push_back(Token{current, stem_word(current), position++});
            current.clear();
        }
    }

    if (!current.empty()) {
        tokens.push_back(Token{current, stem_word(current), position++});
    }

    return tokens;
}

std::vector<WordMatch> Tokenizer::find_words(const std::string& text,
                                             const std::vector<std::string>& words,
                                             size_t max_per_word) {
    // A form or stem shared by several searched words belongs to the first of them.
    std::unordered_map<std::string, size_t> forms;
    std::unordered_map<std::string, size_t> stems;
    std::bitset<256> first_bytes;  // stems keep the first letter, so others cannot match
    size_t longest = 0;            // stemming takes at most 12 letters off a word
    for (size_t i = 0; i < words.size(); ++i) {
        std::string form = normalize_word(words[i]);
        if (form.empty()) {
            continue;
        }
        first_bytes.set(static_cast<unsigned char>(form[0]));
        longest = std::max(longest, form.size() + 12);
        stems.emplace(stem_word(form), i);
        forms.emplace(std::move(form), i);
    }

    std::vector<bool> searchable(words.size(), false);
    for (const auto& [form, word] : forms) searchable[word] = true;
    for (const auto& [stem, word] : stems) searchable[word] = true;
    size_t open_words = static_cast<size_t>(std::count(searchable.begin(), searchable.end(), true));
    std::vector<size_t> kept(words.size(), 0);

    std::vector<WordMatch> matches;
    std::string current;
    bool in_word = false;
    bool wanted = false;  // the word starts like a searched word, so it is read in full
    size_t start = 0;
    size_t end = 0;
    size_t position = 0;

    auto finish_word = [&] {
        in_word = false;
        size_t word_position = position++;
        if (!wanted) {
            return;
        }
        auto found = forms.find(current);
        bool exact = found != forms.end();
        if (!exact) {
            found = stems.find(current);
            if (found == stems.end()) {
                found = stems.find(stem_word(current));
            }
            if (found == stems.end()) {
                return;
            }
        }
        size_t word = found->second;
        if (max_per_word > 0 && kept[word] == max_per_word) {
            return;
        }
        matches.push_back(WordMatch{start, end, word, word_position, exact});
        if (max_per_word > 0 && ++kept[word] == max_per_word) {
            --open_words;
        }
    };

    size_t pos = 0;
    size_t chars = 0;
    uint32_t code_point = 0;
    while (pos < text.size() && open_words > 0) {
        size_t char_start = pos;
        CharKind kind = read_char(text, pos, code_point);
        if (kind == CharKind::Word) {
            if (!in_word) {
                in_word = true;
                start = chars;
                current.clear();
                append_lowercase_char(current, text, char_start, pos, code_point);
                wanted = first_bytes[static_cast<unsigned char>(current[0])];
            } else if (wanted) {
                append_lowercase_char(current, text, char_start, pos, code_point);
                wanted = current.size() <= longest;
            }
            end = chars + 1;
        } else if (kind == CharKind::Separator && in_word) {
            finish_word();
        }
        ++chars;
    }
    if (in_word && open_words > 0) {
        finish_word();
    }
    return matches;
}

bool Tokenizer::is_stopword(const std::string& word) {
    static const std::unordered_set<std::string> kStopwords = {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "for",
        "from", "had", "has", "have", "he", "her", "his", "how", "i", "if",
        "in", "into", "is", "it", "its", "me", "my", "no", "not", "of",
        "on", "or", "our", "out", "she", "so", "some", "such", "than", "that",
        "the", "their", "them", "then", "there", "these", "they", "this", "to",
        "too", "up", "us", "very", "was", "we", "were", "what", "when", "where",
        "which", "who", "whom", "why", "will", "with", "would", "you", "your"
    };
    return kStopwords.find(word) != kStopwords.end();
}

int Tokenizer::edit_distance(const std::string& a, const std::string& b, int max_distance) {
    const int len_a = static_cast<int>(a.size());
    const int len_b = static_cast<int>(b.size());

    // Fast length difference check: if lengths differ by more than max_distance, abort early.
    if (std::abs(len_a - len_b) > max_distance) {
        return max_distance + 1;
    }

    std::vector<int> prev_row(len_b + 1);
    std::vector<int> curr_row(len_b + 1);

    for (int j = 0; j <= len_b; ++j) {
        prev_row[j] = j;
    }

    for (int i = 1; i <= len_a; ++i) {
        curr_row[0] = i;
        int row_min = curr_row[0];

        for (int j = 1; j <= len_b; ++j) {
            int cost = (a[i - 1] == b[j - 1]) ? 0 : 1;
            curr_row[j] = std::min({
                prev_row[j] + 1,        // deletion
                curr_row[j - 1] + 1,    // insertion
                prev_row[j - 1] + cost  // substitution
            });
            row_min = std::min(row_min, curr_row[j]);
        }

        // Early exit if every cell in the current DP row exceeds max_distance
        if (row_min > max_distance) {
            return max_distance + 1;
        }
        std::swap(prev_row, curr_row);
    }

    return prev_row[len_b];
}

}  // namespace smartlex
