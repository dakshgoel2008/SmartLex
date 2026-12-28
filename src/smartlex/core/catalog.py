import hashlib
import os
import sqlite3
import stat
import time
import zlib
from contextlib import contextmanager
from functools import cache, partial
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from smartlex.core.files import is_online_only
from smartlex.core.logger import setup_logger
from smartlex.core.media_extractors import same_engine
from smartlex.core.snippets import SNIPPET_LENGTH, make_snippet
from smartlex.core.text_extraction import has_line_timestamps

logger = setup_logger(__name__)

# Reading every movie completely would take hours on a slow disk, so files above
# this size are recognised by their size and a few samples.
LARGE_FILE_BYTES = 64 * 1024 * 1024
HASH_SAMPLES = 8
HASH_SAMPLE_BYTES = 1024 * 1024

# Raise this when files that did not change must be read, indexed or transcribed again after an
# update. 1 is SmartLex 2.2, 6 is 2.3.0, 7 is 2.3.1.
READER_VERSION = 7


def is_damage(error: Exception) -> bool:
    """True if the catalog file itself is broken, and not just busy or out of disk space."""
    return isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.OperationalError)


class CatalogDB:
    """SQLite catalog of indexed files: change tracking, move detection and compressed text for snippets."""

    def __init__(self, db_path: str = "smartlex_catalog.db"):
        self.db_path = str(db_path)
        try:
            self._init_db()
        except sqlite3.DatabaseError as e:
            if not is_damage(e):
                raise
            self.start_over()

    def start_over(self) -> None:
        """Replaces a damaged catalog with an empty one; the next sync fills it again."""
        logger.warning("The catalog is damaged. It is rebuilt from your files.")
        for suffix in ("", "-wal", "-shm"):
            Path(self.db_path + suffix).unlink(missing_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Opens a connection that commits on success, rolls back on error and is always closed."""
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    file_size INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    compressed_text BLOB,
                    updated_at REAL NOT NULL,
                    ocr_engine TEXT NOT NULL DEFAULT '',
                    asr_engine TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # Catalogs created by older versions lack these columns.
            columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
            for column in ("ocr_engine", "asr_engine"):
                if column not in columns:
                    conn.execute(
                        f"ALTER TABLE documents ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_documents_updated_at ON documents(updated_at)"
            )
            # Keyed by content so copies and re-saved files are never transcribed twice.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS transcripts (
                    content_hash TEXT NOT NULL,
                    asr_engine TEXT NOT NULL,
                    compressed_text BLOB,
                    PRIMARY KEY (content_hash, asr_engine)
                )
                """
            )
            # Files being read right now. Rows left from an earlier run point to what crashed it.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS being_read (path TEXT PRIMARY KEY, attempts INTEGER NOT NULL)"
            )

    @staticmethod
    def stat_file(path: str) -> Optional[Tuple[int, int]]:
        """Returns (mtime_ns, file_size), or None if it is inaccessible or not a regular file."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        # Reading a pipe or device could wait forever.
        return (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None

    @staticmethod
    def compute_file_hash(path: str) -> str:
        """Returns a fast 16-byte BLAKE2b digest, or "" if the file cannot be read now."""
        if is_online_only(path):
            return ""
        hasher = hashlib.blake2b(digest_size=16)
        try:
            with open(path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size > LARGE_FILE_BYTES:
                    hasher.update(str(size).encode())
                    for i in range(HASH_SAMPLES):
                        f.seek((size - HASH_SAMPLE_BYTES) * i // (HASH_SAMPLES - 1))
                        hasher.update(f.read(HASH_SAMPLE_BYTES))
                else:
                    while chunk := f.read(65536):
                        hasher.update(chunk)
            return hasher.hexdigest()
        except OSError:
            return ""

    def get_all_metadata(self) -> Dict[str, Tuple[int, int, str]]:
        """Returns {path: (mtime_ns, file_size, content_hash)} for all cataloged files."""
        with self._connect() as conn:
            cursor = conn.execute(
                "SELECT path, mtime_ns, file_size, content_hash FROM documents"
            )
            return {row[0]: (row[1], row[2], row[3]) for row in cursor.fetchall()}

    def get_paths_below(self, folders: Iterable[str]) -> List[str]:
        """Returns all cataloged files inside the given folders and their subfolders."""
        paths: List[str] = []
        with self._connect() as conn:
            for folder in folders:
                # The index on `path` finds this range at once, also among many files.
                start = folder.rstrip(os.sep) + os.sep
                end = start[:-1] + chr(ord(os.sep) + 1)
                rows = conn.execute("SELECT path FROM documents WHERE path > ? AND path < ?", (start, end))
                paths.extend(row[0] for row in rows)
        return paths

    def get_file_state(self, path: str) -> Optional[Tuple[int, int]]:
        """Returns the (mtime_ns, file_size) a file had when it was last read, or None."""
        with self._connect() as conn:
            return conn.execute("SELECT mtime_ns, file_size FROM documents WHERE path = ?", (path,)).fetchone()

    def redo_after_update(
        self,
        was_misread: Callable[[str, int, Callable[[], str]], bool],
        was_split_differently: Callable[[str, int, Callable[[], str]], bool],
        was_transcribed_badly: Callable[[str, int, str], bool],
        was_transcribed_instead_of_read: Optional[Callable[[str, int], bool]] = None,
    ) -> List[str]:
        """Makes the next sync read files again that an older version of SmartLex misread, and returns
        the files whose saved text it split into other words. Both functions get the path, the reader
        version that read it and a function returning its text. `was_transcribed_badly` gets the path,
        version and a saved transcript, and true makes the speech pass transcribe that recording again.
        `was_transcribed_instead_of_read` gets the path and version of a transcribed recording, and true
        makes the speech pass read it again, keeping its transcript in case it is still needed.
        """
        with self._connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= READER_VERSION:
                return []
            misread, split_differently = [], []
            for path, blob in conn.execute("SELECT path, compressed_text FROM documents"):
                read_text = cache(partial(self._decompress, blob))
                if was_misread(path, version, read_text):
                    misread.append((path,))
                elif was_split_differently(path, version, read_text):
                    split_differently.append(path)
            conn.executemany("UPDATE documents SET mtime_ns = 0 WHERE path = ?", misread)
            # If SmartLex stops before the index is saved again, load() indexes these files again.
            now = time.time()
            conn.executemany(
                "UPDATE documents SET updated_at = ? WHERE path = ?", [(now, path) for path in split_differently]
            )
            conn.execute(f"PRAGMA user_version = {READER_VERSION}")
        # Only once the version is saved, so a recording that crashes the app when opened here
        # does not crash every start.
        with self._connect() as conn:
            self._forget_bad_transcripts(conn, version, was_transcribed_badly)
        if was_transcribed_instead_of_read is not None:
            with self._connect() as conn:
                transcribed = [row[0] for row in conn.execute("SELECT path FROM documents WHERE asr_engine != ''")]
                conn.executemany(
                    "UPDATE documents SET asr_engine = '' WHERE path = ?",
                    [(path,) for path in transcribed if was_transcribed_instead_of_read(path, version)],
                )
        return split_differently

    def _forget_bad_transcripts(
        self, conn: sqlite3.Connection, version: int, was_transcribed_badly: Callable[[str, int, str], bool]
    ) -> None:
        """Drops the transcripts of the recordings `was_transcribed_badly` picks, and of files no longer
        indexed, which may be as bad. The speech pass transcribes those recordings again.
        """
        paths_by_hash: Dict[str, List[str]] = {}
        for path, content_hash in conn.execute("SELECT path, content_hash FROM documents"):
            paths_by_hash.setdefault(content_hash, []).append(path)
        bad = set()
        for content_hash, blob in conn.execute("SELECT content_hash, compressed_text FROM transcripts"):
            if content_hash in bad:
                continue
            paths = paths_by_hash.get(content_hash, [])
            transcript = self._decompress(blob)
            if not paths or any(was_transcribed_badly(path, version, transcript) for path in paths):
                bad.add(content_hash)
        conn.executemany("DELETE FROM transcripts WHERE content_hash = ?", [(h,) for h in bad])
        conn.executemany(
            "UPDATE documents SET asr_engine = '' WHERE path = ?",
            [(path,) for h in bad for path in paths_by_hash.get(h, [])],
        )

    def get_text_to_keep(self, path: str, content_hash: str) -> str:
        """The stored text of a file marked to be read again, if its content did not change."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT compressed_text FROM documents WHERE path = ? AND mtime_ns = 0 AND content_hash = ?",
                (path, content_hash),
            ).fetchone()
        return self._decompress(row[0]) if row else ""

    def plan_incremental_sync(
        self, current_paths: Iterable[str]
    ) -> Tuple[List[str], List[str], List[str]]:
        """Returns (files_to_index, unchanged_files, deleted_files) for the given paths."""
        existing_meta = self.get_all_metadata()
        seen_paths = set()

        files_to_index: List[str] = []
        unchanged_files: List[str] = []

        for path in current_paths:
            seen_paths.add(path)
            stat_info = self.stat_file(path)
            if stat_info is None:
                continue

            mtime_ns, file_size = stat_info
            prev = existing_meta.get(path)

            if prev is not None and prev[0] == mtime_ns and prev[1] == file_size:
                unchanged_files.append(path)
            else:
                files_to_index.append(path)

        deleted_files = [p for p in existing_meta.keys() if p not in seen_paths]
        return files_to_index, unchanged_files, deleted_files

    def detect_moves_and_plan_sync(
        self, current_paths: Iterable[str]
    ) -> Tuple[List[str], List[str], List[str], List[Tuple[str, str, int, int]]]:
        """Like plan_incremental_sync, plus moved files matched by size and content hash.
        Returns (files_to_index, unchanged, deleted, moved) with moved as (old, new, mtime_ns, size).
        """
        existing_meta = self.get_all_metadata()
        seen_paths = set()

        candidate_new: List[Tuple[str, int, int]] = []
        unchanged_files: List[str] = []

        for path in current_paths:
            seen_paths.add(path)
            stat_info = self.stat_file(path)
            if stat_info is None:
                continue

            mtime_ns, file_size = stat_info
            prev = existing_meta.get(path)

            if prev is not None and prev[0] == mtime_ns and prev[1] == file_size:
                unchanged_files.append(path)
            else:
                candidate_new.append((path, mtime_ns, file_size))

        raw_deleted = [p for p in existing_meta.keys() if p not in seen_paths]

        # Build lookup of deleted files by (file_size, content_hash) -> list of old_paths
        deleted_by_size_and_hash: Dict[Tuple[int, str], List[str]] = {}
        deleted_sizes = set()
        for old_path in raw_deleted:
            _old_mtime, old_size, old_hash = existing_meta[old_path]
            if old_size > 0 and old_hash:
                deleted_sizes.add(old_size)
                deleted_by_size_and_hash.setdefault((old_size, old_hash), []).append(old_path)

        files_to_index: List[str] = []
        moved_files: List[Tuple[str, str, int, int]] = []
        matched_old_paths = set()

        for new_path, new_mtime_ns, new_size in candidate_new:
            # Only compute hash to check for move if new_path wasn't already in catalog
            # and its size matches at least one deleted file
            if new_path not in existing_meta and new_size in deleted_sizes:
                new_hash = self.compute_file_hash(new_path)
                matching_olds = deleted_by_size_and_hash.get((new_size, new_hash))
                if matching_olds:
                    old_path = matching_olds.pop(0)
                    matched_old_paths.add(old_path)
                    moved_files.append((old_path, new_path, new_mtime_ns, new_size))
                    continue

            files_to_index.append(new_path)

        deleted_files = [p for p in raw_deleted if p not in matched_old_paths]
        # Files marked to be read again after an update are still searchable, so new and
        # changed files go first.
        files_to_index.sort(key=lambda path: path in existing_meta and existing_meta[path][0] == 0)
        return files_to_index, unchanged_files, deleted_files, moved_files

    def rename_document(
        self, old_path: str, new_path: str, new_mtime_ns: int = 0
    ) -> Optional[str]:
        """
        Moves a catalog row to `new_path` without re-extracting the file and returns
        its stored text, or None if `old_path` is not cataloged.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT mtime_ns, compressed_text FROM documents WHERE path = ?",
                (old_path,),
            ).fetchone()
            if not row:
                return None

            old_mtime, blob = row
            final_mtime = new_mtime_ns if new_mtime_ns > 0 else old_mtime
            if new_path != old_path:
                conn.execute("DELETE FROM documents WHERE path = ?", (new_path,))
            conn.execute(
                "UPDATE documents SET path = ?, mtime_ns = ?, updated_at = ? WHERE path = ?",
                (new_path, final_mtime, time.time(), old_path),
            )

        return self._decompress(blob)

    @staticmethod
    def _compress(text: str) -> bytes:
        if not text:
            return b""
        return zlib.compress(text.encode("utf-8", errors="ignore"), level=6)

    @staticmethod
    def _decompress(blob) -> str:
        if not blob:
            return ""
        try:
            return zlib.decompress(blob).decode("utf-8", errors="ignore")
        except Exception:
            return ""

    def upsert_documents_batch(
        self,
        records: List[Tuple[str, int, int, str, str]],
        ocr_engine: str = "",
        asr_engine: str = "",
    ) -> None:
        """Saves (path, mtime_ns, file_size, content_hash, raw_text) records.
        `ocr_engine` and `asr_engine` name the backends that read them ("" = not read yet).
        """
        if not records:
            return

        now = time.time()
        rows = [
            (path, mtime_ns, file_size, content_hash, self._compress(raw_text), now, ocr_engine, asr_engine)
            for path, mtime_ns, file_size, content_hash, raw_text in records
        ]

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO documents
                    (path, mtime_ns, file_size, content_hash, compressed_text, updated_at,
                     ocr_engine, asr_engine)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    mtime_ns = excluded.mtime_ns,
                    file_size = excluded.file_size,
                    content_hash = excluded.content_hash,
                    compressed_text = excluded.compressed_text,
                    updated_at = excluded.updated_at,
                    ocr_engine = excluded.ocr_engine,
                    asr_engine = excluded.asr_engine
                """,
                rows,
            )

    def remove_documents(self, paths: List[str]) -> None:
        """Removes deleted file paths from the catalog."""
        if not paths:
            return
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM documents WHERE path = ?", [(p,) for p in paths]
            )

    def get_document_text(self, path: str) -> str:
        """Decompresses and returns the stored plain text for a document."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT compressed_text FROM documents WHERE path = ?", (path,)
            ).fetchone()
        return self._decompress(row[0]) if row else ""

    def iter_documents(self, paths: List[str]) -> Iterator[Tuple[str, int, int, str]]:
        """Yields (path, mtime_ns, file_size, plain_text) for the given files."""
        with self._connect() as conn:
            for path in paths:
                row = conn.execute(
                    "SELECT mtime_ns, file_size, compressed_text FROM documents WHERE path = ?", (path,)
                ).fetchone()
                if row is not None:
                    yield path, row[0], row[1], self._decompress(row[2])

    def iter_documents_updated_since(
        self, timestamp: float
    ) -> Iterable[Tuple[str, int, int, str]]:
        """Like `iter_documents`, for all files saved at `timestamp` or later."""
        with self._connect() as conn:
            cursor = conn.execute(
                "SELECT path, mtime_ns, file_size, compressed_text FROM documents "
                "WHERE updated_at >= ?",
                (timestamp,),
            )
            for path, mtime_ns, file_size, blob in cursor.fetchall():
                yield path, mtime_ns, file_size, self._decompress(blob)

    @contextmanager
    def reading(self, paths: List[str]) -> Iterator[None]:
        """Notes that these files are being read, until the block ends. If one of them crashes
        the app, the note stays and the next start can be careful with them.
        """
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO being_read VALUES (?, 1) "
                "ON CONFLICT(path) DO UPDATE SET attempts = attempts + 1",
                [(path,) for path in paths],
            )
        try:
            yield
        finally:
            self.forget_interrupted_reads(paths)

    def get_interrupted_reads(self) -> Dict[str, int]:
        """Returns {path: attempts} for files that were being read when the app crashed."""
        with self._connect() as conn:
            return dict(conn.execute("SELECT path, attempts FROM being_read").fetchall())

    def forget_interrupted_reads(self, paths: Optional[List[str]] = None) -> None:
        """Forgets the given files, or all of them."""
        with self._connect() as conn:
            if paths is None:
                conn.execute("DELETE FROM being_read")
            else:
                conn.executemany("DELETE FROM being_read WHERE path = ?", [(path,) for path in paths])

    def get_ocr_engines(self) -> Dict[str, str]:
        """Returns {path: ocr_engine} for every cataloged file."""
        with self._connect() as conn:
            return dict(conn.execute("SELECT path, ocr_engine FROM documents").fetchall())

    def get_ocr_states(self) -> Dict[str, Tuple[str, bool]]:
        """Returns {path: (ocr_engine, has_text)} for every cataloged file."""
        with self._connect() as conn:
            rows = conn.execute("SELECT path, ocr_engine, length(compressed_text) > 0 FROM documents")
            return {path: (ocr_engine, bool(has_text)) for path, ocr_engine, has_text in rows}

    def get_asr_engines(self, skip_unread: bool = False) -> Dict[str, str]:
        """Returns {path: asr_engine} for every cataloged file, or only those the speech pass read."""
        with self._connect() as conn:
            query = "SELECT path, asr_engine FROM documents" + (" WHERE asr_engine != ''" if skip_unread else "")
            return dict(conn.execute(query).fetchall())

    def get_transcript(self, content_hash: str, asr_engine: str) -> Optional[str]:
        """Returns the stored transcript, or None if this content was never transcribed.
        An empty string means it was transcribed and holds no speech.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT asr_engine, compressed_text FROM transcripts WHERE content_hash = ?", (content_hash,)
            ).fetchall()
        for stored_engine, blob in rows:
            if same_engine(stored_engine, asr_engine):
                return self._decompress(blob)
        return None

    def save_transcript(self, content_hash: str, asr_engine: str, text: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO transcripts (content_hash, asr_engine, compressed_text) "
                "VALUES (?, ?, ?)",
                (content_hash, asr_engine, self._compress(text)),
            )

    def generate_snippet(
        self, path: str, matched_words: List[str], max_length: int = SNIPPET_LENGTH
    ) -> str:
        """Cuts the part of the file's text with the most matched words, for its result card."""
        return make_snippet(self.get_document_text(path), matched_words, has_line_timestamps(path), max_length)

