import os
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from smartlex.core.files import is_missing
from smartlex.core.logger import setup_logger
from smartlex.core.media_extractors import get_asr_engine_id, get_ocr_engine_id
from smartlex.core.native_engine import SmartLexEngine, scan_directories
from smartlex.core.processor import read_pdf, run_asr_pass
from smartlex.core.text_extraction import extract_text_from_file, is_image_file, is_media_file, is_pdf_file

logger = setup_logger(__name__)

# The catalog records every change at once and load() catches up from it, so the much
# larger index file does not have to be written after each saved document.
SAVE_INTERVAL_SECONDS = 60

# The system's change reports are not complete, above all when folders move. So the disk is
# compared with the index after such a change and from time to time, which takes 1% of the time at most.
COMPARE_INTERVAL_SECONDS = 600
FIRST_COMPARE_SECONDS = 60
FOLDER_SETTLE_SECONDS = 2
COMPARE_PAUSE_FACTOR = 100

# Many new files are read in portions, so that other changes do not have to wait for all of them.
MAX_READ_SECONDS = 2

# File times can lag behind the clock: by 2 seconds on USB sticks, by milliseconds elsewhere.
FILE_TIME_MARGIN_NS = 2_000_000_000

# A crashed observer is started again, after a pause that doubles if it keeps crashing.
MIN_RESTART_SECONDS = 10
MAX_RESTART_SECONDS = 600

# Optional watchdog import (gracefully falls back to C++20 fast delta monitor if absent)
try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    HAS_WATCHDOG = True
except ImportError:
    FileSystemEventHandler = object
    Observer = None
    HAS_WATCHDOG = False


def _path_below_root(path: str, root: str, real_root: str) -> str:
    """macOS reports real paths, even if the watched folder is a link. The index uses the link."""
    if path.startswith(real_root + os.sep) and not path.startswith(root.rstrip(os.sep) + os.sep):
        return os.path.join(root, path[len(real_root) + 1 :])
    return path


class RealTimeFileWatcher:
    """Keeps the index in sync with file creations, edits, moves and deletions, debouncing rapid saves."""

    def __init__(
        self,
        engine: SmartLexEngine,
        watch_roots: Iterable[str],
        supported_extensions: Iterable[str],
        debounce_seconds: float = 0.25,
        poll_interval: float = 60.0,
        on_index_updated: Optional[Callable[[SmartLexEngine], None]] = None,
        is_syncing: Callable[[], bool] = lambda: False,
    ):
        self.engine = engine
        self.watch_roots = [str(r) for r in watch_roots if os.path.exists(str(r))]
        self.supported_extensions: Tuple[str, ...] = tuple(
            ext.lower() if ext.startswith(".") else f".{ext.lower()}"
            for ext in supported_extensions
        )
        self.debounce_seconds = debounce_seconds
        self.poll_interval = poll_interval
        self.on_index_updated = on_index_updated
        self.is_syncing = is_syncing

        self._lock = threading.Lock()
        # path -> timestamp of last event
        self._pending_upserts: Dict[str, float] = {}
        self._pending_deletes: Set[str] = set()
        self._vanished_folders: Set[str] = set()
        self._missing_files: Set[str] = set()
        # (old_path, new_path)
        self._pending_moves: List[Tuple[str, str]] = []
        self._pending_speech: Set[str] = set()
        self._speech_thread: Optional[threading.Thread] = None
        self._unsaved_changes = False
        self._last_save = time.monotonic()

        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._observer = None
        self._observer_threads: List[threading.Thread] = []
        self._observer_started = 0.0
        self._observer_restart: Optional[float] = None
        self._restart_pause = MIN_RESTART_SECONDS
        self._next_compare = 0.0
        self._earliest_compare = 0.0

    def is_supported_file(self, path: str) -> bool:
        if not self._is_text(path):
            return False
        name_lower = os.path.basename(path).lower()
        if not name_lower or name_lower.startswith(".") or name_lower.startswith("~$"):
            return False  # Ignore hidden and Office temporary lock files
        if (
            name_lower in ("autocomplete_words.json", "output.json", "search_engine.log", "cli_batch.txt")
            or (name_lower.startswith("pdf_part_") and name_lower.endswith(".txt"))
        ):
            return False  # Ignore SmartLex's own internal runtime artifacts
        if not name_lower.endswith(self.supported_extensions):
            return False

        return not self._is_in_skipped_folder(path)

    def _is_in_skipped_folder(self, path: str) -> bool:
        """True below a hidden or excluded folder inside the watched folders."""
        from smartlex.core.scanner import EXCLUDE_DIRS

        norm_path = os.path.abspath(path)
        for root in self.watch_roots:
            norm_root = os.path.abspath(root)
            if norm_path.startswith(norm_root + os.sep):
                rel_dir = os.path.dirname(norm_path[len(norm_root) + 1 :])
                if rel_dir:
                    for part in Path(rel_dir).parts:
                        p_low = part.lower()
                        if p_low.startswith(".") or p_low in EXCLUDE_DIRS or p_low in ("logs", "backups"):
                            return True
        return False

    @staticmethod
    def _is_text(path: str) -> bool:
        """Linux allows names that are not text; the index does not."""
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True

    # Event recording; called from watchdog threads.

    def notify_created_or_modified(self, path: str) -> None:
        if not self.is_supported_file(path):
            return
        with self._lock:
            self._pending_deletes.discard(path)
            self._pending_upserts[path] = time.monotonic()

    def notify_deleted(self, path: str) -> None:
        if not self.is_supported_file(path):
            return
        with self._lock:
            self._pending_upserts.pop(path, None)
            self._pending_deletes.add(path)

    def notify_folder_vanished(self, path: str) -> None:
        """Called when a folder was deleted or moved out of the watched folders. The system
        does not say which files were inside.
        """
        if self._is_text(path):
            with self._lock:
                self._vanished_folders.add(path)

    def notify_folder_changed(self, path: str) -> None:
        """Compares the disk with the index soon, because reports about moved folders have gaps."""
        if not self._is_in_skipped_folder(os.path.join(path, "file")):
            with self._lock:
                soon = max(time.monotonic() + FOLDER_SETTLE_SECONDS, self._earliest_compare)
                self._next_compare = min(self._next_compare, soon)

    def notify_missing(self, paths: Iterable[str]) -> None:
        """Called with search results whose file turned out to be gone."""
        with self._lock:
            self._missing_files.update(paths)

    def notify_moved(self, old_path: str, new_path: str) -> None:
        old_ok = self.is_supported_file(old_path)
        new_ok = self.is_supported_file(new_path)
        # The two notify_* calls take the lock themselves, so they must run outside it.
        if old_ok and new_ok:
            with self._lock:
                self._pending_upserts.pop(old_path, None)
                self._pending_deletes.discard(old_path)
                self._pending_deletes.discard(new_path)
                self._pending_moves.append((old_path, new_path))
        elif old_ok:
            with self._lock:
                self._pending_upserts.pop(old_path, None)
                self._missing_files.add(old_path)  # In the trash, for example, and may come back
        elif new_ok:
            self.notify_created_or_modified(new_path)

    def flush_ready_events(self, force: bool = False) -> int:
        """
        Processes all debounced filesystem events that have settled.
        Returns the total number of index operations applied.
        """
        now = time.monotonic()
        with self._lock:
            moves = list(self._pending_moves)
            self._pending_moves.clear()

            deletes = list(self._pending_deletes)
            self._pending_deletes.clear()

            folders, self._vanished_folders = self._vanished_folders, set()
            missing, self._missing_files = self._missing_files, set()

            ready_upserts: List[str] = []
            for path, evt_time in list(self._pending_upserts.items()):
                if force or (now - evt_time) >= self.debounce_seconds:
                    ready_upserts.append(path)
                    del self._pending_upserts[path]

        ops_count = 0

        # 1. Moves / renames reuse the stored text, unless the file was also edited
        for old_path, new_path in moves:
            stored_state = self.engine.catalog.get_file_state(old_path)
            if stored_state is not None and stored_state == self.engine.catalog.stat_file(new_path):
                self.engine.rename_or_move_document(old_path, new_path, *stored_state)
                ops_count += 1
                logger.info(f"[Watcher] Renamed/Moved in index: {old_path} -> {new_path}")
            else:
                deletes.append(old_path)
                ready_upserts.append(new_path)

        # 2. Deletions
        if deletes:
            self.engine.remove_documents(deletes)
            ops_count += len(deletes)
            logger.info(f"[Watcher] Removed {len(deletes)} deleted file(s) from index.")

        # 3. Files in folders that vanished, and search results that turned out to be gone
        hidden = self.engine.hide_documents(self._find_vanished_files(folders, missing))
        if hidden:
            ops_count += hidden
            logger.info(f"[Watcher] Removed {hidden} file(s) that are no longer there from the search.")

        # 4. Created / modified files
        ready_upserts.sort(key=is_image_file)  # Images are slow to read, so they come last
        for position, path in enumerate(ready_upserts):
            # Finished changes are shown before the next image is read.
            must_wait = time.monotonic() - now > MAX_READ_SECONDS or (ops_count and is_image_file(path))
            if must_wait and not force:
                with self._lock:
                    for later_path in ready_upserts[position:]:
                        self._pending_upserts.setdefault(later_path, now)
                break
            try:
                if self._index_file(path):
                    ops_count += 1
                    logger.info(f"[Watcher] Indexed updated file: {path}")
            except Exception as e:
                logger.error(f"[Watcher] Could not index {path}: {e}")

        if ops_count > 0:
            self._unsaved_changes = True
            if self.on_index_updated:
                self.on_index_updated(self.engine)

        self._start_speech_pass()
        return ops_count

    def _find_vanished_files(self, folders: Set[str], missing: Set[str]) -> List[str]:
        folders = {folder for folder in folders if self._is_on_connected_drive(folder)}
        candidates = set(self.engine.catalog.get_paths_below(folders)) if folders else set()
        candidates.update(path for path in missing if self._is_on_connected_drive(path))
        return [path for path in candidates if is_missing(path)]

    def _is_on_connected_drive(self, path: str) -> bool:
        """False for a watched folder itself and for everything on a drive that was unplugged."""
        return any(
            path.startswith(root.rstrip(os.sep) + os.sep) and os.path.isdir(root) for root in self.watch_roots
        )

    def _save_if_needed(self) -> None:
        if self._unsaved_changes:
            self._unsaved_changes = False
            self._last_save = time.monotonic()
            if not self.engine.save():
                self._unsaved_changes = True

    def _start_speech_pass(self) -> None:
        """Transcribes saved recordings on their own thread, so other changes are not held up."""
        with self._lock:
            if not self._pending_speech or (
                self._speech_thread is not None and self._speech_thread.is_alive()
            ):
                return
            paths = list(self._pending_speech)
            self._pending_speech.clear()
            # With speech-to-text off or the watcher stopping, the next sync finds these files.
            if self._stop_event.is_set() or not get_asr_engine_id():
                return
            self._speech_thread = threading.Thread(
                target=self._run_speech_pass, args=(paths,), name="SmartLexSpeech", daemon=True
            )
            self._speech_thread.start()

    def _run_speech_pass(self, paths: List[str]) -> None:
        try:
            transcribed = run_asr_pass(
                self.engine,
                paths,
                on_tier_ready=self.on_index_updated,
                should_cancel=self._stop_event.is_set,
            )
            if transcribed:
                self._unsaved_changes = True
        except Exception as e:
            logger.error(f"[Watcher] Could not transcribe saved recordings: {e}")

    def _index_file(self, path: str) -> bool:
        """Extracts and indexes one created or modified file. Returns False if skipped."""
        stat_info = self.engine.catalog.stat_file(path)
        if stat_info is None or os.path.islink(path):
            return False
        mtime_ns, file_size = stat_info
        if self.engine.native_index.is_up_to_date(path, mtime_ns, file_size):
            return False

        if self.engine.catalog.get_file_state(path) == stat_info:
            # Back from the trash, for example; its text is still known.
            self.engine.index_text(path, self.engine.catalog.get_document_text(path), mtime_ns, file_size)
            return True

        content_hash = self.engine.catalog.compute_file_hash(path)
        if not content_hash:
            return False  # Locked or still in the cloud; the next sync tries again

        ocr_engine = get_ocr_engine_id() if is_image_file(path) or is_pdf_file(path) else ""
        try:
            if is_pdf_file(path):
                text, ocr_engine = read_pdf(path, ocr_engine, {}, content_hash)
            else:
                text = extract_text_from_file(path, include_asr=False)
        except Exception as e:
            logger.error(f"[Watcher] Could not extract text from {path}: {e}")
            text = ""  # Still searchable by name, and not tried again until it changes
        if ocr_engine and get_ocr_engine_id() != ocr_engine:
            ocr_engine = ""  # The OCR engine failed to start meanwhile; the next sync reads the image again
        self.engine.add_or_update_document(
            path,
            text,
            mtime_ns=mtime_ns,
            file_size=file_size,
            content_hash=content_hash,
            save_to_catalog=True,
            ocr_engine=ocr_engine,
        )
        if is_media_file(path):
            with self._lock:
                self._pending_speech.add(path)
        return True

    def scan_for_delta_events(self) -> int:
        """
        Uses the C++20 parallel `scan_directories` engine to detect any file
        creations, modifications, moves/renames, or deletions across `watch_roots`.
        """
        self._note_changes_on_disk()
        return self.flush_ready_events(force=True)

    def _note_changes_on_disk(self) -> None:
        # A disconnected drive must not look like thousands of deleted files.
        roots = [root for root in self.watch_roots if os.path.isdir(root)]
        if not roots:
            return

        scanned = scan_directories(roots, list(self.supported_extensions), 4)
        current_paths = [rec[0] for rec in scanned]

        to_index, _unchanged, deleted, moved = self.engine.catalog.detect_moves_and_plan_sync(
            current_paths
        )

        for old_path, new_path, _mtime, _size in moved:
            self.notify_moved(old_path, new_path)

        self.notify_missing(deleted)
        for mod_path in to_index:
            self.notify_created_or_modified(mod_path)

        # Files that are back although nothing reported it
        self.engine.restore_missing_documents()

    def start(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return

        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._background_loop, name="SmartLexWatcher", daemon=True
        )
        self._worker_thread.start()

    def _start_observer(self) -> None:
        """Registers every folder with the system, which takes seconds for a large home folder."""
        if HAS_WATCHDOG and self.watch_roots:
            watcher_self = self

            class _Handler(FileSystemEventHandler):
                def __init__(self, root: str):
                    super().__init__()
                    self.root = root
                    self.real_root = os.path.realpath(root)

                def index_path(self, path: str) -> str:
                    return _path_below_root(path, self.root, self.real_root)

                def on_created(self, event):
                    path = self.index_path(event.src_path)
                    if event.is_directory:
                        watcher_self.notify_folder_changed(path)
                    else:
                        watcher_self.notify_created_or_modified(path)

                def on_modified(self, event):
                    if not event.is_directory:
                        watcher_self.notify_created_or_modified(self.index_path(event.src_path))

                def on_deleted(self, event):
                    path = self.index_path(event.src_path)
                    # Windows reports a deleted folder as if it were a file.
                    watcher_self.notify_folder_vanished(path)
                    if event.is_directory:
                        watcher_self.notify_folder_changed(path)
                    else:
                        watcher_self.notify_deleted(path)

                def on_moved(self, event):
                    old_path, new_path = self.index_path(event.src_path), self.index_path(event.dest_path)
                    if event.is_directory:
                        watcher_self.notify_folder_vanished(old_path)
                        watcher_self.notify_folder_changed(new_path)
                    else:
                        watcher_self.notify_moved(old_path, new_path)

            try:
                observer = Observer()
                for root in self.watch_roots:
                    if os.path.isdir(root):
                        observer.schedule(_Handler(root), root, recursive=True)
                threads_before = set(threading.enumerate())
                observer.start()
                self._observer = observer
                self._observer_started = time.monotonic()
                self._observer_threads = [
                    thread
                    for thread in set(threading.enumerate()) - threads_before
                    if type(thread).__module__.startswith("watchdog.")
                ]
                logger.info(f"[Watcher] Started OS watchdog on {len(self.watch_roots)} root(s).")
            except Exception as e:
                logger.warning(f"[Watcher] Watchdog init failed ({e}); using C++20 delta monitor.")
                self._observer = None

    def _observer_has_died(self) -> bool:
        """True if any of its threads ended. One can crash while the others seem to work."""
        return self._observer is not None and not all(thread.is_alive() for thread in self._observer_threads)

    def _restart_observer_if_needed(self) -> None:
        if self._observer_has_died():
            logger.warning("[Watcher] The OS watchdog stopped and is started again.")
            self._stop_observer()
            if time.monotonic() - self._observer_started > MAX_RESTART_SECONDS:
                self._restart_pause = MIN_RESTART_SECONDS
            self._observer_restart = self._observer_started + self._restart_pause
            self._restart_pause = min(2 * self._restart_pause, MAX_RESTART_SECONDS)
        if self._observer_restart is not None and time.monotonic() >= self._observer_restart:
            self._observer_restart = None
            self._start_observer()
            with self._lock:
                self._next_compare = 0.0  # Look for what was missed

    def _compare_with_disk(self) -> None:
        started = time.monotonic()
        interval = COMPARE_INTERVAL_SECONDS if self._observer is not None else self.poll_interval
        with self._lock:
            # Set first, so that a folder changed during the comparison asks for another one.
            self._next_compare = started + interval
        self._note_changes_on_disk()
        ended = time.monotonic()
        with self._lock:
            self._earliest_compare = ended + COMPARE_PAUSE_FACTOR * (ended - started)
            self._next_compare = max(self._next_compare, self._earliest_compare)

    def _catch_up(self, since_ns: int) -> None:
        """Picks up files saved while the observer was starting."""
        for path, mtime_ns, *_ in scan_directories(self.watch_roots, list(self.supported_extensions), 4):
            if mtime_ns >= since_ns - FILE_TIME_MARGIN_NS:
                self.notify_created_or_modified(path)

    def _background_loop(self) -> None:
        started_ns = time.time_ns()
        self._start_observer()
        try:
            self._catch_up(started_ns)
        except Exception as e:
            logger.error(f"[Watcher] Could not look for files saved during startup: {e}")

        first_compare = FIRST_COMPARE_SECONDS if self._observer is not None else self.poll_interval
        self._next_compare = time.monotonic() + first_compare
        while not self._stop_event.is_set():
            try:
                self.flush_ready_events(force=False)
                if time.monotonic() - self._last_save >= SAVE_INTERVAL_SECONDS:
                    self._save_if_needed()
                self._restart_observer_if_needed()
                if time.monotonic() >= self._next_compare and not self.is_syncing():
                    self._compare_with_disk()
            except Exception as e:
                logger.error(f"[Watcher] Background loop error: {e}")
            self._stop_event.wait(0.1)
        # Stopping the observer waits for its threads, so it is done here, not by the caller.
        self._stop_observer()
        self._save_if_needed()

    def _stop_observer(self) -> None:
        with self._lock:
            observer, self._observer = self._observer, None
        if observer is None:
            return
        try:
            observer.stop()
            observer.join(timeout=2.0)
        except Exception as e:
            logger.warning(f"[Watcher] Could not stop the OS watchdog: {e}")

    def request_stop(self) -> None:
        """Asks the watcher to stop and returns at once; is_running() tells when it has."""
        self._stop_event.set()

    def is_running(self) -> bool:
        threads = (self._worker_thread, self._speech_thread)
        return any(thread is not None and thread.is_alive() for thread in threads)

    def stop(self, timeout: float = 2.0) -> None:
        """Stops the watcher, waiting up to `timeout` seconds for each thread."""
        self.request_stop()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout)
        # The worker stops the observer on its way out; this covers a worker that is stuck.
        self._stop_observer()
        if self._speech_thread is not None:
            self._speech_thread.join(timeout)
        self._worker_thread = None
        self._speech_thread = None

