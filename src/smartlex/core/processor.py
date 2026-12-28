import concurrent.futures
import os
import re
from collections import Counter
from contextlib import nullcontext
from functools import cache
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from smartlex.core.catalog import CatalogDB
from smartlex.core.config import load_config
from smartlex.core.files import is_online_only, read_path_lists
from smartlex.core.keyword_extraction import extract_keywords
from smartlex.core.logger import setup_logger
from smartlex.core.media_extractors import (
    combine_image_text,
    get_asr_engine_id,
    get_ocr_engine_id,
    has_subtitle_tracks,
    lower_thread_priority,
    needs_transcript,
    prepare_asr_model,
    read_image_metadata,
    read_tag_lines,
    retry_failed_asr_model,
    run_audio_asr,
    run_image_ocr,
    same_engine,
)
from smartlex.core.native_engine import SmartLexEngine, tokenize_keywords
from smartlex.core.recording import get_duration
from smartlex.core.text_extraction import (
    FILES_IN_PARTS,
    LINE_TIMESTAMP_PATTERN,
    PLAIN_TEXT_EXTENSIONS,
    extract_text_from_file,
    extract_text_pdf,
    has_line_timestamps,
    is_image_file,
    is_media_file,
    is_pdf_file,
    is_video_file,
    ocr_scanned_pdf,
    read_recording_text,
    text_to_index,
)

logger = setup_logger(__name__)

Record = Tuple[str, int, int, str, str]  # (path, mtime_ns, file_size, content_hash, text)

CONTENT_BATCH_SIZE = 32
# OCR takes seconds per image, so results are published in small batches to make
# them searchable soon after each image is read.
OCR_BATCH_SIZE = 4

# A file that crashed the app this often is only searchable by name until it changes.
MAX_CRASHES = 2
# Shutting the computer down during a long recording looks like a crash, so be more patient.
MAX_RECORDING_CRASHES = 5

# Joined letters such as "ﬁ" and "ﬂ". A word written with one cannot be found by typing it.
_JOINED_LETTERS = re.compile("[\ufb00-\ufb06]")

# Before 2.3, every character above ASCII and outside these ranges was part of words.
_SPLIT_BEFORE_2_3 = (
    (0x00A0, 0x00BF), (0x00D7, 0x00D7), (0x00F7, 0x00F7), (0x2000, 0x206F), (0x2190, 0x21FF),
    (0x2500, 0x27BF), (0x3000, 0x3011), (0xFEFF, 0xFEFF), (0xFF01, 0xFF65), (0x1F300, 0x1FAFF),
)

# Before 2.3, only what speech detection found was transcribed, which is little of most songs.
# Talks have over 100 words a minute, so a transcript with fewer may have missed singing.
_FEW_WORDS_PER_MINUTE = 60

# Before 2.3, words in these files were split at a change of style and joined at tabs, and the names
# of slides and sheets could be wrong.
_READ_AGAIN_AFTER_2_3 = {".docx", ".pptx", ".xlsx", ".odt", ".ods", ".odp", ".epub", ".html", ".htm"}

# Tag lines written before 2.3. A stored one that the tag reader does not write now was misread.
_TAG_LINE_BEFORE_2_3 = re.compile(
    r"(?:Title|Artist|AlbumArtist|Album|Year|Date|Genre|Comment|Description|Lyrics|Subtitle|Info|Duration): "
)


def extract_keywords_from_file(file_path: str) -> List[str]:
    """Extracts normalized keywords from a supported file."""
    text = extract_text_from_file(file_path)
    return extract_keywords(text)


def _extract_file_record(
    path: str, include_ocr: bool = True, include_asr: bool = True
) -> Optional[Record]:
    """Extracts one file. Returns None if it is gone, locked or still in the cloud, so that it is
    tried again later. A damaged file gets empty text and stays searchable by name.
    """
    stat_info = CatalogDB.stat_file(path)
    if stat_info is None:
        return None
    mtime_ns, file_size = stat_info
    content_hash = CatalogDB.compute_file_hash(path)
    if not content_hash:
        return None

    try:
        text = extract_text_from_file(path, include_ocr=include_ocr, include_asr=include_asr)
    except Exception as e:
        logger.error(f"Could not extract text from {path}: {e}")
        text = ""
    return (path, mtime_ns, file_size, content_hash, text or "")


def _extract_contents(path: str) -> Optional[Record]:
    """Reads a file without OCR and speech-to-text, which run later."""
    return _extract_file_record(path, include_ocr=False, include_asr=False)


def _keep_text_if_none_found(engine: SmartLexEngine, record: Record) -> Record:
    """A file read again after an update keeps its old text if the new reader finds none."""
    path, mtime_ns, file_size, content_hash, text = record
    if text:
        return record
    return (path, mtime_ns, file_size, content_hash, engine.catalog.get_text_to_keep(path, content_hash))


def _with_saved_transcript(engine: SmartLexEngine, record: Record, asr_engine: str) -> Tuple[Record, str]:
    """A recording read again keeps its transcript by `asr_engine`, if its content did not change.
    Returns the record and the speech engine to save with it ("" = transcribe it again).
    """
    path, mtime_ns, file_size, content_hash, text = record
    if not needs_transcript(path):
        return record, asr_engine
    transcript = engine.catalog.get_transcript(content_hash, asr_engine)
    if transcript is None:
        return record, ""
    text = "\n".join(part for part in (text, transcript) if part)
    # Before 2.3.1 a video was transcribed even if it had subtitles inside. It keeps the transcript
    # until the speech pass reads those, which only it does.
    if is_video_file(path) and has_subtitle_tracks(path):
        return (path, mtime_ns, file_size, content_hash, text), ""
    return (path, mtime_ns, file_size, content_hash, text), asr_engine


def _save_contents(engine: SmartLexEngine, records: List[Record], asr_engines: Dict[str, str]) -> None:
    """Saves files read by the content pass. `asr_engines` names the speech engine that read each
    recording before, so it keeps its transcript and is not transcribed again.
    """
    by_asr_engine: Dict[str, List[Record]] = {}
    for record in records:
        path, asr_engine = record[0], ""
        if not is_media_file(path):
            record = _keep_text_if_none_found(engine, record)
        elif asr_engines.get(path):
            record, asr_engine = _with_saved_transcript(engine, record, asr_engines[path])
        by_asr_engine.setdefault(asr_engine, []).append(record)
    for asr_engine, group in by_asr_engine.items():
        engine.add_documents_batch(group, asr_engine=asr_engine)


def _name_only_record(engine: SmartLexEngine, path: str) -> Optional[Record]:
    """The record of a file that crashes the app. It is read again only after it changes."""
    logger.warning(f"Reading this file crashed the app before, so only its name is indexed: {path}")
    engine.catalog.forget_interrupted_reads([path])
    stat_info = CatalogDB.stat_file(path)
    if stat_info is None:
        return None
    return (path, *stat_info, CatalogDB.compute_file_hash(path), "")


def process_batch(batch_file: str) -> dict:
    """Backwards-compatible batch processor returning {path: [keywords]}."""
    result = {}
    if not os.path.exists(batch_file):
        logger.error(f"Batch file not found: {batch_file}")
        return result

    for path in read_path_lists([batch_file]):
        if os.path.exists(path):
            kws = extract_keywords_from_file(path)
            if kws:
                result[path] = kws
    return result


def refine_keywords(data: dict, top_n: int) -> dict:
    """Backwards-compatible keyword frequency refiner."""
    for k, v in data.items():
        c = Counter(v)
        top_values = [w for w, _ in c.most_common(top_n)]
        data[k] = list(set(top_values))
    return data


def _remove_deleted_files(engine: SmartLexEngine, paths: List[str]) -> None:
    """Removes files from the search. Those on a drive that is not connected stay in the
    catalog, so they do not have to be read again when the drive is back.
    """
    missing_drives = {drive for drive in {Path(path).anchor for path in paths} if not os.path.exists(drive)}
    for path in paths:
        if Path(path).anchor in missing_drives:
            engine.native_index.remove_document(path)
    engine.remove_documents([path for path in paths if Path(path).anchor not in missing_drives])


def _plan_batches(paths: List[str], crashes: Dict[str, int]) -> List[List[str]]:
    """Groups files for reading. Files that may have crashed the app come last, one at a time."""
    trusted = [path for path in paths if path not in crashes]
    batches = [trusted[i : i + CONTENT_BATCH_SIZE] for i in range(0, len(trusted), CONTENT_BATCH_SIZE)]
    return batches + [[path] for path in paths if path in crashes]


def read_pdf(path: str, ocr_engine: str, ocr_text_by_hash: Dict[str, str], content_hash: str) -> Tuple[str, str]:
    """The text of a PDF and the OCR engine that read it: its text, with "", or for a scan the text
    `ocr_engine` finds. Identical scans, with the same `content_hash`, are read only once.
    """
    text = extract_text_pdf(path, include_ocr=False)
    if text or not ocr_engine:
        return text, ""
    if content_hash not in ocr_text_by_hash:
        ocr_text_by_hash[content_hash] = ocr_scanned_pdf(path)
    return ocr_text_by_hash[content_hash], ocr_engine


def _ocr_record(path: str, ocr_engine: str, ocr_text_by_hash: Dict[str, str]) -> Tuple[Optional[Record], str]:
    """Builds the full record of an image (metadata + OCR text) or a PDF, and returns it with the
    OCR engine that read it: "" for a PDF that has text now.
    """
    stat_info = CatalogDB.stat_file(path)
    if stat_info is None:
        return None, ocr_engine
    mtime_ns, file_size = stat_info
    content_hash = CatalogDB.compute_file_hash(path)
    if not content_hash:
        return None, ocr_engine

    if is_pdf_file(path):
        text, read_by = read_pdf(path, ocr_engine, ocr_text_by_hash, content_hash)
        return (path, mtime_ns, file_size, content_hash, text), read_by

    # Identical copies of a picture (same bytes) are read only once.
    if content_hash not in ocr_text_by_hash:
        ocr_text_by_hash[content_hash] = run_image_ocr(path)
    text = combine_image_text(read_image_metadata(path), ocr_text_by_hash[content_hash])
    return (path, mtime_ns, file_size, content_hash, text), ocr_engine


def _waits_for_ocr(path: str, stored_engine: str, has_text: bool, ocr_engine: str) -> bool:
    """True for an image, or a scan (a PDF without text), that `ocr_engine` has not read."""
    if same_engine(stored_engine, ocr_engine):
        return False
    if is_image_file(path):
        return True
    # Only scans are read by OCR, so a PDF read by an OCR engine before is one.
    return is_pdf_file(path) and (stored_engine != "" or not has_text)


def run_ocr_pass(
    engine: SmartLexEngine,
    paths: List[str],
    progress_callback: Optional[Callable[[str], None]] = None,
    on_tier_ready: Optional[Callable[[SmartLexEngine], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> int:
    """OCRs every image and scanned PDF in `paths` not yet read by the current engine. Returns the count."""
    ocr_engine = get_ocr_engine_id()
    if not ocr_engine:
        return 0

    stored = engine.catalog.get_ocr_states()
    pending = [path for path in paths if path in stored and _waits_for_ocr(path, *stored[path], ocr_engine)]
    if not pending:
        return 0

    logger.info(f"Reading text in {len(pending)} image(s) with {ocr_engine}.")
    if progress_callback:
        progress_callback(f"Reading text in images: 0/{len(pending)} images...")
    crashes = engine.catalog.get_interrupted_reads()
    ocr_text_by_hash: Dict[str, str] = {}
    batch: List[Record] = []
    processed = 0

    for path in pending:
        if should_cancel is not None and should_cancel():
            break

        if crashes.get(path, 0) >= MAX_CRASHES:
            record, read_by = _name_only_record(engine, path), ocr_engine
        else:
            with engine.catalog.reading([path]):
                record, read_by = _ocr_record(path, ocr_engine, ocr_text_by_hash)
        if get_ocr_engine_id() != ocr_engine:
            # The engine failed to start or was swapped. Recording this image as read
            # would stop it from ever being retried, so leave the rest for the next sync.
            logger.warning("OCR engine changed during indexing; remaining images are left for the next sync.")
            break
        if record is not None and read_by:
            batch.append(record)
        elif record is not None:
            engine.add_documents_batch([record])  # a PDF that has text now
        processed += 1

        if len(batch) >= OCR_BATCH_SIZE or processed == len(pending):
            engine.add_documents_batch(batch, ocr_engine=ocr_engine)
            batch = []
            if progress_callback:
                progress_callback(f"Reading text in images: {processed}/{len(pending)} images...")
            if on_tier_ready:
                on_tier_ready(engine)

    # Keep the images finished before a cancel request.
    if batch:
        engine.add_documents_batch(batch, ocr_engine=ocr_engine)
    return processed


def _transcribe_media_record(
    engine: SmartLexEngine,
    path: str,
    asr_engine: str,
    should_cancel: Optional[Callable[[], bool]],
    prepare_model: Callable[[], bool],
    on_progress: Optional[Callable[[float], None]] = None,
) -> Optional[Record]:
    """Builds the full record (tags, subtitles and transcript) for one audio or video file.
    Returns None if the file is gone, the speech model failed or the transcription did not finish.
    """
    stat_info = CatalogDB.stat_file(path)
    if stat_info is None:
        return None
    mtime_ns, file_size = stat_info
    content_hash = CatalogDB.compute_file_hash(path)
    if not content_hash:
        return None
    try:
        # FFmpeg reads the subtitles inside a video in this process, and a damaged file could crash it.
        with engine.catalog.reading([path]) if is_video_file(path) else nullcontext():
            text, has_words = read_recording_text(path, thorough=True)
    except Exception as e:
        logger.error(f"Could not extract text from {path}: {e}")
        text, has_words = "", False

    # Lyrics or subtitles are more accurate than a transcript.
    if has_words:
        return (path, mtime_ns, file_size, content_hash, text)

    transcript = engine.catalog.get_transcript(content_hash, asr_engine)
    if transcript is None:
        # Loaded before the file is marked as being read, so a failed load is not blamed on it.
        if not prepare_model():
            return None
        with engine.catalog.reading([path]):
            transcript = run_audio_asr(path, should_cancel, on_progress)
        if transcript is None or get_asr_engine_id() != asr_engine:
            return None
        engine.catalog.save_transcript(content_hash, asr_engine, transcript)

    text = "\n".join(part for part in (text, transcript) if part)
    return (path, mtime_ns, file_size, content_hash, text)


def run_asr_pass(
    engine: SmartLexEngine,
    paths: List[str],
    progress_callback: Optional[Callable[[str], None]] = None,
    on_tier_ready: Optional[Callable[[SmartLexEngine], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> int:
    """Transcribes every audio and video file in `paths` not yet read by the current engine.
    Returns the count.
    """
    retry_failed_asr_model()
    asr_engine = get_asr_engine_id()
    if not asr_engine:
        return 0

    def cancelled() -> bool:
        return should_cancel is not None and should_cancel()

    stored_engines = engine.catalog.get_asr_engines()
    pending = [
        path
        for path in paths
        if is_media_file(path) and path in stored_engines and not same_engine(stored_engines[path], asr_engine)
    ]
    if not pending:
        return 0

    # Smallest files first, so many recordings become searchable early.
    pending.sort(key=lambda path: (CatalogDB.stat_file(path) or (0, 0))[1])

    logger.info(f"Transcribing {len(pending)} audio/video file(s) with {asr_engine}.")
    lower_thread_priority()
    if progress_callback:
        progress_callback(f"Transcribing audio: 0/{len(pending)} files...")
    crashes = engine.catalog.get_interrupted_reads()
    processed = 0
    model_ready: Optional[bool] = None  # None until a file needs the model

    def prepare_model() -> bool:
        """Loads the model for the first file that needs it. Songs with lyrics and saved transcripts
        need none, so a music library may never need the download.
        """
        nonlocal model_ready
        if model_ready is None:
            if progress_callback:
                progress_callback("Preparing the speech model (downloaded once on first use)...")
            model_ready = prepare_asr_model(should_cancel)
        return model_ready

    def report_file_progress(fraction: float) -> None:
        if progress_callback:
            name = os.path.basename(path)
            progress_callback(
                f"Transcribing audio: {processed}/{len(pending)} files ({name} {fraction:.0%})..."
            )

    for path in pending:
        if cancelled():
            break
        if crashes.get(path, 0) >= MAX_RECORDING_CRASHES:
            record = _name_only_record(engine, path)
        else:
            record = _transcribe_media_record(
                engine, path, asr_engine, should_cancel, prepare_model, report_file_progress
            )
        if model_ready is False:
            break  # cancelled, or the model could not be loaded; the reason is logged
        if get_asr_engine_id() != asr_engine:
            logger.warning("Speech engine changed during indexing; remaining files are left for the next sync.")
            break
        if record is None and cancelled():
            break

        processed += 1
        if record is not None:
            engine.add_documents_batch([record], asr_engine=asr_engine)
        if progress_callback:
            progress_callback(f"Transcribing audio: {processed}/{len(pending)} files...")
        if on_tier_ready:
            on_tier_ready(engine)

    return processed


def _tags_misread_before_2_3(path: str, read_text: Callable[[], str]) -> bool:
    """True if the tag reader before 2.3 missed words in the tags of this recording, such as lyrics
    after the first line, or wrote lines the tags do not hold, such as garbled UTF-16 text.
    """
    if is_online_only(path):
        return False
    tag_text = "\n".join(read_tag_lines(path)[0])
    stored_text = read_text()
    stored_words = set(tokenize_keywords(stored_text))
    if any(word not in stored_words for word in tokenize_keywords(tag_text)):
        return True
    tag_lines = set(tag_text.splitlines())
    stored_lines = stored_text.splitlines()
    return any(_TAG_LINE_BEFORE_2_3.match(line) and line not in tag_lines for line in stored_lines)


def _was_misread_by_old_version(path: str, version: int, read_text: Callable[[], str]) -> bool:
    """True if the reader `version` that read this file got its text wrong."""
    if is_image_file(path):
        return False
    if is_media_file(path):
        return version < 4 and _tags_misread_before_2_3(path, read_text)
    suffix = Path(path).suffix.lower()
    # Before 2.2, letters of Windows text files were lost and locked files were skipped forever.
    if version < 1 and (suffix in PLAIN_TEXT_EXTENSIONS or not read_text()):
        return True
    if version < 6 and suffix in _READ_AGAIN_AFTER_2_3:
        return True
    # Before 2.3, PDF text kept joined letters.
    return version < 2 and suffix == ".pdf" and _JOINED_LETTERS.search(read_text()) is not None


@cache
def _split_off_since_2_3(char: str) -> bool:
    """True for characters such as "−", "€" and "™" that are no longer part of words."""
    code = ord(char)
    if code < 0x80 or any(first <= code <= last for first, last in _SPLIT_BEFORE_2_3):
        return False
    # "1?2" stays one word of three letters only if "?" is part of words.
    return [len(word) for word in tokenize_keywords(f"1{char}2")] != [3]


def _has_characters_split_off_since_2_3(text: str) -> bool:
    return not text.isascii() and any(_split_off_since_2_3(char) for char in set(text))


def _was_transcribed_badly_by_old_version(path: str, version: int, transcript: str) -> bool:
    """True if the speech pass of reader `version` may have missed the singing in this recording."""
    # Opening a file still in the cloud would download it, and a pipe could wait forever.
    if version >= 5 or not is_media_file(path) or is_online_only(path) or CatalogDB.stat_file(path) is None:
        return False
    try:
        minutes = get_duration(path) / 60
    except Exception:
        return False  # gone or damaged
    words = len(LINE_TIMESTAMP_PATTERN.sub("", transcript).split())
    return minutes > 0 and words < _FEW_WORDS_PER_MINUTE * minutes


def _was_transcribed_instead_of_read(path: str, version: int) -> bool:
    """True if the speech pass of reader `version` transcribed this video, which has subtitles inside
    that give its words. The speech pass reads them once more."""
    # Opening a file still in the cloud would download it, and a pipe could wait forever.
    if version >= 7 or not is_video_file(path) or is_online_only(path) or CatalogDB.stat_file(path) is None:
        return False
    return has_subtitle_tracks(path)


def _indexed_labels_before_2_3(path: str, read_text: Callable[[], str]) -> bool:
    """True if SmartLex before 2.3 indexed labels or markers its reader added to this file's text,
    such as "page" from "[Page 3]" or "title" from "Title: Harbour Song".
    """
    if not (is_media_file(path) or is_image_file(path) or Path(path).suffix.lower() in FILES_IN_PARTS):
        return False
    text = read_text()
    indexed_before = LINE_TIMESTAMP_PATTERN.sub("", text) if has_line_timestamps(path) else text
    return text_to_index(path, text) != indexed_before


def _was_split_differently_by_old_version(path: str, version: int, read_text: Callable[[], str]) -> bool:
    """True if the reader `version` split the name or text of this file into other words than now."""
    if version < 3 and (
        _has_characters_split_off_since_2_3(Path(path).name) or _has_characters_split_off_since_2_3(read_text())
    ):
        return True
    return version < 6 and _indexed_labels_before_2_3(path, read_text)


def process_all_batches(
    batch_files: List[str],
    top_n: int = 150,
    progress_callback=None,
    engine: Optional[SmartLexEngine] = None,
    on_tier_ready=None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> SmartLexEngine:
    """Syncs the index with the listed files: names first, then contents, image OCR and speech.
    `should_cancel` is polled between batches.
    """
    cfg = load_config()
    index_file = cfg.get("INDEX_FILE", "index.slex")
    catalog_file = cfg.get("CATALOG_FILE", "smartlex_catalog.db")

    if engine is None:
        engine = SmartLexEngine(index_file=index_file, catalog_file=catalog_file)
        engine.load(index_file)

    def cancelled() -> bool:
        return should_cancel is not None and should_cancel()

    all_paths = read_path_lists(batch_files)

    # Needed when the index file was missing, damaged or older than the catalog.
    engine.restore_missing_documents()

    engine.index_again(
        engine.catalog.redo_after_update(
            _was_misread_by_old_version,
            _was_split_differently_by_old_version,
            _was_transcribed_badly_by_old_version,
            _was_transcribed_instead_of_read,
        )
    )
    to_index, unchanged, deleted, moved = engine.catalog.detect_moves_and_plan_sync(all_paths)

    if deleted:
        _remove_deleted_files(engine, deleted)
        logger.info(f"Removed {len(deleted)} deleted file(s) from index.")

    for old_path, new_path, new_mtime_ns, file_size in moved:
        engine.rename_or_move_document(old_path, new_path, new_mtime_ns, file_size)
    if moved:
        logger.info(f"Updated {len(moved)} moved/renamed file(s) without re-extraction.")

    if to_index:
        tier0_added = engine.index_filenames_tier0(to_index)
        if tier0_added > 0:
            logger.info(f"Tier-0: {tier0_added} file(s) searchable by file name.")
            if progress_callback:
                progress_callback(
                    f"{len(engine):,} files can be searched by name. Reading their contents..."
                )
            if on_tier_ready:
                on_tier_ready(engine)

        max_workers = min(cfg.get("NUM_PROCESSES", 8), os.cpu_count() or 4)
        total = len(to_index)
        done = 0
        crashes = engine.catalog.get_interrupted_reads()
        has_media = any(is_media_file(path) for path in to_index)
        asr_engines = engine.catalog.get_asr_engines(skip_unread=True) if has_media else {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            for batch in _plan_batches(to_index, crashes):
                if cancelled():
                    return engine
                if crashes.get(batch[0], 0) >= MAX_CRASHES:
                    record = _name_only_record(engine, batch[0])
                    engine.add_documents_batch([_keep_text_if_none_found(engine, record)] if record else [])
                else:
                    with engine.catalog.reading(batch):
                        records = executor.map(_extract_contents, batch)
                        _save_contents(engine, [record for record in records if record], asr_engines)

                done += len(batch)
                if progress_callback:
                    progress_callback(
                        f"Indexing contents: {done}/{total} files "
                        f"({len(unchanged)} unchanged skipped)..."
                    )
                if on_tier_ready:
                    on_tier_ready(engine)
    else:
        logger.info(
            f"Index up-to-date ({len(unchanged)} unchanged, {len(moved)} moved, {len(deleted)} deleted)."
        )
        if progress_callback:
            progress_callback(f"{len(engine):,} files are up to date")
        if on_tier_ready:
            on_tier_ready(engine)

    deleted_set = set(deleted)
    current_paths = [path for path in all_paths if path not in deleted_set]
    if not cancelled():
        run_ocr_pass(engine, current_paths, progress_callback, on_tier_ready, should_cancel)
    if not cancelled():
        run_asr_pass(engine, current_paths, progress_callback, on_tier_ready, should_cancel)

    return engine


def process_files_parallel(
    file_paths: List[str],
    engine: Optional[SmartLexEngine] = None,
) -> SmartLexEngine:
    """
    Indexes a list of file paths in parallel, including OCR and speech-to-text, and
    returns once everything is searchable.
    """
    cfg = load_config()
    if engine is None:
        engine = SmartLexEngine(
            index_file=cfg.get("INDEX_FILE", "index.slex"),
            catalog_file=cfg.get("CATALOG_FILE", "smartlex_catalog.db"),
        )

    max_workers = min(cfg.get("NUM_PROCESSES", 8), os.cpu_count() or 4)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        records = [rec for rec in executor.map(_extract_file_record, file_paths) if rec is not None]

    engine.add_documents_batch(
        records, ocr_engine=get_ocr_engine_id(), asr_engine=get_asr_engine_id()
    )
    return engine
