#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include "smartlex/inverted_index.hpp"
#include "smartlex/scanner.hpp"
#include "smartlex/tokenizer.hpp"

#include <exception>
#include <new>
#include <string>
#include <vector>

namespace {

// Lets other Python threads run. Unlike Py_BEGIN_ALLOW_THREADS, this also takes the
// lock back when the C++ code throws; without it, reporting the error would crash.
class GilRelease {
public:
    GilRelease() : state_(PyEval_SaveThread()) {}
    ~GilRelease() { PyEval_RestoreThread(state_); }
    GilRelease(const GilRelease&) = delete;
    GilRelease& operator=(const GilRelease&) = delete;

private:
    PyThreadState* state_;
};

// Runs `function` and turns a C++ exception into a Python one.
template <typename Function>
PyObject* call_safely(Function function) {
    try {
        return function();
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

PyObject* to_python_list(const std::vector<std::string>& items) {
    PyObject* py_list = PyList_New(static_cast<Py_ssize_t>(items.size()));
    if (!py_list) return nullptr;
    for (size_t i = 0; i < items.size(); ++i) {
        PyObject* item = PyUnicode_DecodeUTF8(items[i].data(), static_cast<Py_ssize_t>(items[i].size()), "replace");
        if (!item) {
            Py_DECREF(py_list);
            return nullptr;
        }
        PyList_SET_ITEM(py_list, static_cast<Py_ssize_t>(i), item);
    }
    return py_list;
}

// Python object wrapping smartlex::InvertedIndex.
struct PyNativeIndexObject {
    PyObject_HEAD
    smartlex::InvertedIndex* index;
};

void PyNativeIndex_dealloc(PyNativeIndexObject* self) {
    delete self->index;
    self->index = nullptr;
    Py_TYPE(self)->tp_free(reinterpret_cast<PyObject*>(self));
}

PyObject* PyNativeIndex_new(PyTypeObject* type, PyObject* /*args*/, PyObject* /*kwds*/) {
    PyNativeIndexObject* self = reinterpret_cast<PyNativeIndexObject*>(type->tp_alloc(type, 0));
    if (self != nullptr) {
        self->index = nullptr;
    }
    return reinterpret_cast<PyObject*>(self);
}

int PyNativeIndex_init(PyNativeIndexObject* self, PyObject* /*args*/, PyObject* /*kwds*/) {
    try {
        delete self->index;
        self->index = new smartlex::InvertedIndex();
        return 0;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return -1;
    }
}

PyObject* PyNativeIndex_add_document(PyNativeIndexObject* self, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"path", "text", "mtime_ns", "file_size", nullptr};
    const char* path = nullptr;
    const char* text = nullptr;
    unsigned long long mtime_ns = 0;
    unsigned long long file_size = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "ss|KK", const_cast<char**>(kwlist),
                                     &path, &text, &mtime_ns, &file_size)) {
        return nullptr;
    }

    return call_safely([&]() -> PyObject* {
        uint32_t doc_id = 0;
        std::string s_path(path);
        std::string s_text(text);
        {
            GilRelease unlocked;
            doc_id = self->index->add_document(s_path, s_text, mtime_ns, file_size);
        }
        return PyLong_FromUnsignedLong(doc_id);
    });
}

PyObject* PyNativeIndex_remove_document(PyNativeIndexObject* self, PyObject* args) {
    const char* path = nullptr;
    if (!PyArg_ParseTuple(args, "s", &path)) {
        return nullptr;
    }
    return call_safely([&]() -> PyObject* {
        bool removed = false;
        std::string s_path(path);
        {
            GilRelease unlocked;
            removed = self->index->remove_document(s_path);
        }
        return PyBool_FromLong(removed ? 1 : 0);
    });
}

PyObject* PyNativeIndex_rename_document(PyNativeIndexObject* self, PyObject* args) {
    const char* old_path = nullptr;
    const char* new_path = nullptr;
    if (!PyArg_ParseTuple(args, "ss", &old_path, &new_path)) {
        return nullptr;
    }
    return call_safely([&]() -> PyObject* {
        bool renamed = false;
        std::string s_old(old_path);
        std::string s_new(new_path);
        {
            GilRelease unlocked;
            renamed = self->index->rename_document(s_old, s_new);
        }
        return PyBool_FromLong(renamed ? 1 : 0);
    });
}

PyObject* PyNativeIndex_is_up_to_date(PyNativeIndexObject* self, PyObject* args) {
    const char* path = nullptr;
    unsigned long long mtime_ns = 0;
    unsigned long long file_size = 0;
    if (!PyArg_ParseTuple(args, "sKK", &path, &mtime_ns, &file_size)) {
        return nullptr;
    }
    return call_safely([&]() -> PyObject* {
        return PyBool_FromLong(self->index->is_up_to_date(path, mtime_ns, file_size) ? 1 : 0);
    });
}

PyObject* PyNativeIndex_search(PyNativeIndexObject* self, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"query", "max_results", nullptr};
    const char* query = nullptr;
    Py_ssize_t max_results = 100;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s|n", const_cast<char**>(kwlist),
                                     &query, &max_results)) {
        return nullptr;
    }

    return call_safely([&]() -> PyObject* {
        std::vector<smartlex::SearchResult> results;
        std::string s_query(query);
        size_t limit = (max_results > 0) ? static_cast<size_t>(max_results) : 100;
        {
            GilRelease unlocked;
            results = self->index->search(s_query, limit);
        }

        PyObject* py_list = PyList_New(static_cast<Py_ssize_t>(results.size()));
        if (!py_list) return nullptr;

        for (size_t i = 0; i < results.size(); ++i) {
            const auto& r = results[i];
            PyObject* matched_words = to_python_list(r.matched_words);
            // "N" hands matched_words over to the dict, also when building the dict fails.
            PyObject* dict = matched_words == nullptr ? nullptr : Py_BuildValue(
                "{s:k, s:s, s:d, s:k, s:k, s:N}",
                "doc_id", static_cast<unsigned long>(r.doc_id),
                "path", r.path.c_str(),
                "score", r.score,
                "matched_terms", static_cast<unsigned long>(r.matched_terms),
                "first_match_pos", static_cast<unsigned long>(r.first_match_pos),
                "matched_words", matched_words
            );
            if (!dict) {
                Py_DECREF(py_list);
                return nullptr;
            }
            PyList_SET_ITEM(py_list, static_cast<Py_ssize_t>(i), dict);
        }
        return py_list;
    });
}

PyObject* PyNativeIndex_search_paths(PyNativeIndexObject* self, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"query", "max_results", nullptr};
    const char* query = nullptr;
    Py_ssize_t max_results = 100;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s|n", const_cast<char**>(kwlist),
                                     &query, &max_results)) {
        return nullptr;
    }

    return call_safely([&]() -> PyObject* {
        std::vector<std::string> paths;
        std::string s_query(query);
        size_t limit = (max_results > 0) ? static_cast<size_t>(max_results) : 100;
        {
            GilRelease unlocked;
            for (smartlex::SearchResult& result : self->index->search(s_query, limit)) {
                paths.push_back(std::move(result.path));
            }
        }
        return to_python_list(paths);
    });
}

PyObject* PyNativeIndex_suggest_autocomplete(PyNativeIndexObject* self, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"prefix", "max_words", nullptr};
    const char* prefix = "";
    Py_ssize_t max_words = 100;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "|sn", const_cast<char**>(kwlist),
                                     &prefix, &max_words)) {
        return nullptr;
    }

    size_t limit = (max_words > 0) ? static_cast<size_t>(max_words) : 100;
    return call_safely([&] { return to_python_list(self->index->suggest_autocomplete(prefix, limit)); });
}

PyObject* PyNativeIndex_get_document_keywords(PyNativeIndexObject* self, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"path", "max_keywords", nullptr};
    const char* path = nullptr;
    Py_ssize_t max_keywords = 150;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s|n", const_cast<char**>(kwlist),
                                     &path, &max_keywords)) {
        return nullptr;
    }

    size_t limit = (max_keywords > 0) ? static_cast<size_t>(max_keywords) : 150;
    return call_safely([&] { return to_python_list(self->index->get_document_keywords(path, limit)); });
}

PyObject* PyNativeIndex_get_all_paths(PyNativeIndexObject* self, PyObject* /*args*/) {
    return call_safely([&] { return to_python_list(self->index->get_all_paths()); });
}

PyObject* PyNativeIndex_save_binary(PyNativeIndexObject* self, PyObject* args) {
    const char* file_path = nullptr;
    if (!PyArg_ParseTuple(args, "s", &file_path)) {
        return nullptr;
    }
    return call_safely([&]() -> PyObject* {
        bool ok = false;
        std::string s_path(file_path);
        {
            GilRelease unlocked;
            ok = self->index->save_binary(s_path);
        }
        return PyBool_FromLong(ok ? 1 : 0);
    });
}

PyObject* PyNativeIndex_load_binary(PyNativeIndexObject* self, PyObject* args) {
    const char* file_path = nullptr;
    if (!PyArg_ParseTuple(args, "s", &file_path)) {
        return nullptr;
    }
    return call_safely([&]() -> PyObject* {
        bool ok = false;
        std::string s_path(file_path);
        {
            GilRelease unlocked;
            ok = self->index->load_binary(s_path);
        }
        return PyBool_FromLong(ok ? 1 : 0);
    });
}

PyObject* PyNativeIndex_active_document_count(PyNativeIndexObject* self, PyObject* /*args*/) {
    return PyLong_FromSize_t(self->index->active_document_count());
}

PyObject* PyNativeIndex_vocabulary_size(PyNativeIndexObject* self, PyObject* /*args*/) {
    return PyLong_FromSize_t(self->index->vocabulary_size());
}

#ifndef _PyCFunction_CAST
#define _PyCFunction_CAST(func) reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(func))
#endif

PyMethodDef PyNativeIndex_methods[] = {
    {"add_document", _PyCFunction_CAST(PyNativeIndex_add_document),
     METH_VARARGS | METH_KEYWORDS, "Add or update a document in the inverted index."},
    {"remove_document", _PyCFunction_CAST(PyNativeIndex_remove_document),
     METH_VARARGS, "Mark a document path as deleted (tombstone) in O(1) time."},
    {"rename_document", _PyCFunction_CAST(PyNativeIndex_rename_document),
     METH_VARARGS, "Rename or move an indexed document path in O(1) time."},
    {"is_up_to_date", _PyCFunction_CAST(PyNativeIndex_is_up_to_date),
     METH_VARARGS, "Check if a file path is already indexed with the same mtime_ns and size."},
    {"search", _PyCFunction_CAST(PyNativeIndex_search),
     METH_VARARGS | METH_KEYWORDS, "Execute BM25F + Exact Phrase + Proximity + Fuzzy search."},
    {"search_paths", _PyCFunction_CAST(PyNativeIndex_search_paths),
     METH_VARARGS | METH_KEYWORDS, "Execute search and return ranked file paths."},
    {"suggest_autocomplete", _PyCFunction_CAST(PyNativeIndex_suggest_autocomplete),
     METH_VARARGS | METH_KEYWORDS, "Return top autocomplete words matching optional prefix."},
    {"get_document_keywords", _PyCFunction_CAST(PyNativeIndex_get_document_keywords),
     METH_VARARGS | METH_KEYWORDS, "Return top indexed keywords for a document path."},
    {"get_all_paths", _PyCFunction_CAST(PyNativeIndex_get_all_paths),
     METH_NOARGS, "Return all active document paths in the index."},
    {"save_binary", _PyCFunction_CAST(PyNativeIndex_save_binary),
     METH_VARARGS, "Save compressed binary index (.slex) to disk."},
    {"load_binary", _PyCFunction_CAST(PyNativeIndex_load_binary),
     METH_VARARGS, "Load compressed binary index (.slex) from disk."},
    {"active_document_count", _PyCFunction_CAST(PyNativeIndex_active_document_count),
     METH_NOARGS, "Return number of active indexed documents."},
    {"vocabulary_size", _PyCFunction_CAST(PyNativeIndex_vocabulary_size),
     METH_NOARGS, "Return number of unique terms in the inverted index."},
    {nullptr, nullptr, 0, nullptr}
};

PyTypeObject PyNativeIndexType = []() {
    PyTypeObject t{};
    t.ob_base = {PyObject_HEAD_INIT(nullptr) 0};
    t.tp_name = "_smartlex_core.NativeIndex";
    t.tp_basicsize = sizeof(PyNativeIndexObject);
    t.tp_dealloc = reinterpret_cast<destructor>(PyNativeIndex_dealloc);
    t.tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE;
    t.tp_doc = "C++20 Compressed Positional Inverted Index Engine";
    t.tp_methods = PyNativeIndex_methods;
    t.tp_init = reinterpret_cast<initproc>(PyNativeIndex_init);
    t.tp_new = PyNativeIndex_new;
    return t;
}();

// Helper to convert a Python sequence of strings into std::vector<std::string>
bool py_sequence_to_string_vector(PyObject* obj, std::vector<std::string>& out) {
    PyObject* seq = PySequence_Fast(obj, "Expected a sequence of strings");
    if (!seq) {
        return false;
    }
    Py_ssize_t len = PySequence_Fast_GET_SIZE(seq);
    out.reserve(static_cast<size_t>(len));
    for (Py_ssize_t i = 0; i < len; ++i) {
        PyObject* item = PySequence_Fast_GET_ITEM(seq, i);
        const char* s = PyUnicode_AsUTF8(item);
        if (!s) {
            Py_DECREF(seq);
            return false;
        }
        out.emplace_back(s);
    }
    Py_DECREF(seq);
    return true;
}

// Module-level helper: scan_directories(root_paths, extensions, num_threads=8)
// Returns list of (path, mtime_ns, file_size, priority_tier) sorted by priority & recency.
PyObject* py_scan_directories(PyObject* /*self*/, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"root_paths", "extensions", "num_threads", nullptr};
    PyObject* py_roots = nullptr;
    PyObject* py_exts = nullptr;
    Py_ssize_t num_threads = 8;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "OO|n", const_cast<char**>(kwlist),
                                     &py_roots, &py_exts, &num_threads)) {
        return nullptr;
    }

    std::vector<std::string> roots;
    std::vector<std::string> exts;
    if (!py_sequence_to_string_vector(py_roots, roots) ||
        !py_sequence_to_string_vector(py_exts, exts)) {
        return nullptr;
    }

    size_t threads = (num_threads > 0) ? static_cast<size_t>(num_threads) : 8;
    return call_safely([&]() -> PyObject* {
        std::vector<smartlex::ScannedFile> files;

        {
            GilRelease unlocked;
            files = smartlex::FileScanner::scan_directories(roots, exts, threads);
        }

        PyObject* py_list = PyList_New(0);
        if (!py_list) return nullptr;

        for (const auto& f : files) {
            PyObject* tuple = Py_BuildValue(
                "(sKKi)",
                f.path.c_str(),
                static_cast<unsigned long long>(f.mtime_ns),
                static_cast<unsigned long long>(f.file_size),
                f.priority_tier
            );
            if (!tuple) {
                // File names that are not valid UTF-8 cannot become Python str objects
                // the rest of SmartLex can store, so such files are skipped.
                if (PyErr_ExceptionMatches(PyExc_UnicodeDecodeError)) {
                    PyErr_Clear();
                    continue;
                }
                Py_DECREF(py_list);
                return nullptr;
            }
            int append_status = PyList_Append(py_list, tuple);
            Py_DECREF(tuple);
            if (append_status != 0) {
                Py_DECREF(py_list);
                return nullptr;
            }
        }
        return py_list;
    });
}

// Module-level helper: tokenize_keywords(text, include_stopwords=False)
PyObject* py_tokenize_keywords(PyObject* /*self*/, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"text", "include_stopwords", nullptr};
    const char* text = nullptr;
    int include_stopwords = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s|p", const_cast<char**>(kwlist),
                                     &text, &include_stopwords)) {
        return nullptr;
    }

    return call_safely([&] {
        std::vector<std::string> words;
        for (smartlex::Token& token : smartlex::Tokenizer::tokenize(text)) {
            if (include_stopwords || !smartlex::Tokenizer::is_stopword(token.text)) {
                words.push_back(std::move(token.text));
            }
        }
        return to_python_list(words);
    });
}

// Copies a list of str or bytes into `words`. Returns false with a Python error set.
bool read_words(PyObject* py_words, std::vector<std::string>& words) {
    PyObject* sequence = PySequence_Fast(py_words, "words must be a list");
    if (!sequence) {
        return false;
    }
    bool ok = true;
    try {
        Py_ssize_t count = PySequence_Fast_GET_SIZE(sequence);
        for (Py_ssize_t i = 0; i < count && ok; ++i) {
            PyObject* item = PySequence_Fast_GET_ITEM(sequence, i);
            Py_ssize_t size = 0;
            if (PyUnicode_Check(item)) {
                const char* data = PyUnicode_AsUTF8AndSize(item, &size);
                ok = data != nullptr;
                if (ok) words.emplace_back(data, static_cast<size_t>(size));
            } else if (PyBytes_Check(item)) {
                char* data = nullptr;
                ok = PyBytes_AsStringAndSize(item, &data, &size) == 0;
                if (ok) words.emplace_back(data, static_cast<size_t>(size));
            } else {
                PyErr_SetString(PyExc_TypeError, "words must be str or bytes");
                ok = false;
            }
        }
    } catch (...) {
        Py_DECREF(sequence);
        throw;
    }
    Py_DECREF(sequence);
    return ok;
}

// Module-level helper: find_words(text, words, max_per_word=0)
// Returns [(start, end, word, position, exact), ...] in the order of the text.
PyObject* py_find_words(PyObject* /*self*/, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"text", "words", "max_per_word", nullptr};
    const char* text = nullptr;
    Py_ssize_t text_size = 0;
    PyObject* py_words = nullptr;
    Py_ssize_t max_per_word = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s#O|n", const_cast<char**>(kwlist),
                                     &text, &text_size, &py_words, &max_per_word)) {
        return nullptr;
    }
    if (max_per_word < 0) {
        PyErr_SetString(PyExc_ValueError, "max_per_word must not be negative");
        return nullptr;
    }

    return call_safely([&]() -> PyObject* {
        std::vector<std::string> words;
        if (!read_words(py_words, words)) {
            return nullptr;
        }
        std::string s_text(text, static_cast<size_t>(text_size));
        std::vector<smartlex::WordMatch> matches;
        {
            GilRelease unlocked;
            matches = smartlex::Tokenizer::find_words(s_text, words, static_cast<size_t>(max_per_word));
        }

        PyObject* py_list = PyList_New(static_cast<Py_ssize_t>(matches.size()));
        if (!py_list) return nullptr;
        for (size_t i = 0; i < matches.size(); ++i) {
            const smartlex::WordMatch& m = matches[i];
            PyObject* item = Py_BuildValue(
                "(nnnnO)",
                static_cast<Py_ssize_t>(m.start),
                static_cast<Py_ssize_t>(m.end),
                static_cast<Py_ssize_t>(m.word),
                static_cast<Py_ssize_t>(m.position),
                m.exact ? Py_True : Py_False
            );
            if (!item) {
                Py_DECREF(py_list);
                return nullptr;
            }
            PyList_SET_ITEM(py_list, static_cast<Py_ssize_t>(i), item);
        }
        return py_list;
    });
}

// Module-level helper: stem_word(word)
PyObject* py_stem_word(PyObject* /*self*/, PyObject* args) {
    const char* word = nullptr;
    if (!PyArg_ParseTuple(args, "s", &word)) {
        return nullptr;
    }
    std::string norm = smartlex::Tokenizer::normalize_word(word);
    std::string stemmed = smartlex::Tokenizer::stem_word(norm);
    return PyUnicode_FromString(stemmed.c_str());
}

// Module-level helper: edit_distance(a, b, max_distance=2)
PyObject* py_edit_distance(PyObject* /*self*/, PyObject* args) {
    const char* a = nullptr;
    const char* b = nullptr;
    int max_dist = 2;
    if (!PyArg_ParseTuple(args, "ss|i", &a, &b, &max_dist)) {
        return nullptr;
    }
    int d = smartlex::Tokenizer::edit_distance(a, b, max_dist);
    return PyLong_FromLong(d);
}

PyMethodDef module_methods[] = {
    {"scan_directories", _PyCFunction_CAST(py_scan_directories),
     METH_VARARGS | METH_KEYWORDS, "Parallel C++20 directory scanner returning priority-sorted files."},
    {"tokenize_keywords", _PyCFunction_CAST(py_tokenize_keywords),
     METH_VARARGS | METH_KEYWORDS, "Tokenize text into normalized keywords using C++20 Tokenizer."},
    {"find_words", _PyCFunction_CAST(py_find_words),
     METH_VARARGS | METH_KEYWORDS, "Find the searched words in a text, splitting words like the index."},
    {"stem_word", py_stem_word, METH_VARARGS, "Compute Porter-style English stem of a word."},
    {"edit_distance", py_edit_distance, METH_VARARGS, "Compute bounded Levenshtein edit distance."},
    {nullptr, nullptr, 0, nullptr}
};

struct PyModuleDef smartlex_core_module = {
    PyModuleDef_HEAD_INIT,
    "_smartlex_core",
    "SmartLex C++20 Core Search & Indexing Engine",
    -1,
    module_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr
};

}  // namespace

PyMODINIT_FUNC PyInit__smartlex_core(void) {
    if (PyType_Ready(&PyNativeIndexType) < 0) {
        return nullptr;
    }

    PyObject* m = PyModule_Create(&smartlex_core_module);
    if (m == nullptr) {
        return nullptr;
    }

    Py_INCREF(&PyNativeIndexType);
    if (PyModule_AddObject(m, "NativeIndex", reinterpret_cast<PyObject*>(&PyNativeIndexType)) < 0) {
        Py_DECREF(&PyNativeIndexType);
        Py_DECREF(m);
        return nullptr;
    }

    return m;
}
