#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <unordered_set>
#include <vector>

namespace smartlex {

// A token with its word position, used for phrase matching and proximity ranking.
struct Token {
    std::string text;       // Normalized lowercase token (e.g., "learning", "2024")
    std::string stem;       // Stemmed root form (e.g., "learn", "2024")
    uint32_t position;      // Word index in the document (0, 1, 2, ...)
};

// A word of a text that is one of the searched words, or another form of it.
struct WordMatch {
    size_t start;      // offsets in characters (code points), as Python counts them
    size_t end;
    size_t word;       // index of the searched word
    size_t position;   // word number in the text
    bool exact;        // false for another form, such as "runs" for "running"
};

class Tokenizer {
public:
    // Splits text into lowercase tokens with positions. Numbers and identifiers are kept.
    static std::vector<Token> tokenize(const std::string& raw_text);

    // Lowercases a word and drops punctuation.
    static std::string normalize_word(const std::string& word);

    // Light English suffix stemmer, e.g. "algorithms" -> "algorithm", "running" -> "run".
    static std::string stem_word(const std::string& word);

    // Finds the words of `text` that equal a searched word or share its stem, splitting
    // words like tokenize(). Keeps at most `max_per_word` for each searched word, 0 for all.
    static std::vector<WordMatch> find_words(const std::string& text,
                                             const std::vector<std::string>& words,
                                             size_t max_per_word);

    // Stopwords stay in the index for phrase search; this only filters autocomplete.
    static bool is_stopword(const std::string& word);

    // Levenshtein distance, stopping early once it exceeds max_distance.
    static int edit_distance(const std::string& a, const std::string& b, int max_distance = 2);
};

}  // namespace smartlex

