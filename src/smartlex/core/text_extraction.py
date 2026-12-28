import atexit
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Optional, Tuple

from smartlex.core.files import decode_text
from smartlex.core.logger import setup_logger
from smartlex.core.media_extractors import (
    extract_text_audio,
    extract_text_epub,
    extract_text_image,
    extract_text_odf,
    extract_text_pptx,
    extract_text_video,
    extract_text_xlsx,
    get_ocr_engine_id,
    iter_xml,
    read_audio_text,
    read_subtitle_file,
    read_video_text,
    run_image_ocr,
    strip_html,
)

logger = setup_logger(__name__)

# PDFium crashes when two threads use it at the same time, so every call holds this lock.
_pdf_lock = threading.Lock()
_exit_wait_registered = False
_pdf_reading_stopped = False


def _stop_pdf_reading_at_exit():
    """Waits up to 10 s for a PDF being read, then keeps the lock so no thread starts another."""
    global _pdf_reading_stopped
    if not _pdf_reading_stopped:
        _pdf_reading_stopped = True
        _pdf_lock.acquire(timeout=10)


try:
    import pypdfium2
except ImportError:
    pypdfium2 = None
else:
    # At exit, pypdfium2 frees PDFium. Registered after its import, this runs before that.
    atexit.register(_stop_pdf_reading_at_exit)

# PDFium ends lines with CRLF and joins a word broken at a line end with U+FFFE. Other
# control characters would show up as boxes in result previews.
_PDF_TEXT_FIXES = {code: " " for code in range(32) if chr(code) not in "\t\n"}
_PDF_TEXT_FIXES.update({ord("\r"): "\n", 0xFFFE: "-"})

# A scan, a PDF without text, is read with OCR: its first pages, drawn at this resolution.
MAX_OCR_PDF_PAGES = 10
OCR_PDF_DPI = 150
# A poster is drawn smaller. OCR shrinks a larger picture anyway, unless it is long and narrow
# like a receipt, and those stay below this.
MAX_OCR_PDF_PIXELS = 20_000_000


def _ocr_pdf_pages_with_pdftoppm(file_path: str, max_pages: int) -> str:
    """Renders the first pages of a PDF with the `pdftoppm` command, if installed, and reads them with OCR."""
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        return ""

    ocr_pages = []
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_prefix = str(Path(tmpdir) / "page")
            subprocess.run(
                [
                    pdftoppm_bin,
                    "-png",
                    "-r",
                    str(OCR_PDF_DPI),
                    "-l",
                    str(max_pages),
                    str(file_path),
                    out_prefix,
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            rendered = sorted(Path(tmpdir).glob("page*.png"))
            for page_idx, img_path in enumerate(rendered, start=1):
                page_ocr = run_image_ocr(str(img_path))
                if page_ocr:
                    ocr_pages.append(f"[Page {page_idx}] {page_ocr}")
    except Exception as e:
        logger.debug(f"Scanned PDF OCR fallback error on {file_path}: {e}")

    return "\n".join(ocr_pages)


def _open_pdf(handle):
    """Opens a PDF. Call with _pdf_lock held."""
    global _exit_wait_registered
    pdf = pypdfium2.PdfDocument(handle)
    if not _exit_wait_registered:
        # At exit, pypdfium2 also closes PDFs that are still open, through a hook that its
        # first PDF registers. Registered after that, this runs before it.
        atexit.register(_stop_pdf_reading_at_exit)
        _exit_wait_registered = True
    return pdf


def _render_pdf_page(file_path: str, index: int) -> Tuple[int, Optional[Any]]:
    """Returns the number of pages of a PDF and a picture of page `index`, or None if there is no
    such page. The PDF is opened for each page, so that other PDFs can be read in between."""
    with open(file_path, "rb") as handle, _pdf_lock:
        pdf = _open_pdf(handle)
        try:
            page_count = len(pdf)
            if index >= page_count:
                return page_count, None
            page = pdf[index]
            try:
                width, height = page.get_size()
                scale = min(OCR_PDF_DPI / 72, math.sqrt(MAX_OCR_PDF_PIXELS / max(1.0, width * height)))
                bitmap = page.render(scale=scale)
                try:
                    return page_count, bitmap.to_pil().convert("RGB")  # a copy that outlives the bitmap
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            pdf.close()


def ocr_scanned_pdf(file_path: str, max_pages: int = MAX_OCR_PDF_PAGES) -> str:
    """Reads the first pages of a PDF without text, a scan, with OCR as "[Page N] text" lines."""
    if not get_ocr_engine_id():
        return ""
    if pypdfium2 is None:
        return _ocr_pdf_pages_with_pdftoppm(file_path, max_pages)

    pages = []
    index, page_count = 0, 1
    try:
        with tempfile.TemporaryDirectory() as folder:
            picture_path = os.path.join(folder, "page.png")
            while index < min(page_count, max_pages):
                try:
                    page_count, picture = _render_pdf_page(file_path, index)
                except Exception as e:
                    logger.debug(f"Could not draw page {index + 1} of {file_path}: {e}")
                    picture = None
                index += 1
                if picture is not None:
                    picture.save(picture_path, compress_level=1)
                    picture = None  # a large page takes much memory
                    text = run_image_ocr(picture_path)
                    if text:
                        pages.append(f"[Page {index}] {text}")
    except Exception as e:
        logger.debug(f"Could not read the scanned PDF {file_path}: {e}")
    return "\n".join(pages)


def _read_pdf_page(pdf, index: int) -> str:
    page = pdf[index]
    try:
        text_page = page.get_textpage()
        try:
            return text_page.get_text_range()
        finally:
            text_page.close()
    finally:
        page.close()


def _read_pdf_pages(file_path: str) -> list:
    """Text of each page. A page that cannot be read is left empty."""
    pages = []
    # Python opens the file, so any path that Python can open works on every system.
    with open(file_path, "rb") as handle, _pdf_lock:
        pdf = _open_pdf(handle)
        try:
            for index in range(len(pdf)):
                try:
                    pages.append(_read_pdf_page(pdf, index))
                except Exception as e:
                    logger.debug(f"Could not read page {index + 1} of {file_path}: {e}")
                    pages.append("")
        finally:
            pdf.close()
    return pages


def extract_text_pdf(file_path: str, include_ocr: bool = True) -> str:
    """Extracts PDF text with `[Page N]` markers. A scan, a PDF without text, is read with OCR
    when `include_ocr`."""
    text = _read_pdf_text(file_path)
    if text or not include_ocr:
        return text
    return ocr_scanned_pdf(file_path)


def _read_pdf_text(file_path: str) -> str:
    """The text of a PDF with `[Page N]` markers, read by PDFium or else by `pdftotext`."""
    if pypdfium2 is not None:
        try:
            pages = _read_pdf_pages(file_path)
        except Exception as e:
            logger.error(f"Error reading PDF {file_path}: {e}")
            pages = []
        pages_text = []
        for page_num, page_str in enumerate(pages, start=1):
            page_str = page_str.replace("\r\n", "\n").translate(_PDF_TEXT_FIXES).strip()
            if page_str:
                pages_text.append(f"[Page {page_num}] {page_str}")
        if pages_text:
            return "\n".join(pages_text)

    # Fallback: use `pdftotext` CLI if installed on the system
    pdftotext_bin = shutil.which("pdftotext")
    if pdftotext_bin:
        try:
            proc = subprocess.run(
                [pdftotext_bin, "-q", str(file_path), "-"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="ignore",
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                # Split form-feed (\x0c) pages so `[Page N]` markers are preserved
                raw_pages = proc.stdout.split("\x0c")
                pages_out = []
                for idx, p_txt in enumerate(raw_pages, start=1):
                    if p_txt.strip():
                        pages_out.append(f"[Page {idx}] {p_txt.strip()}")
                if pages_out:
                    return "\n".join(pages_out)
        except Exception as e:
            logger.error(f"Error running pdftotext on {file_path}: {e}")
    return ""


# The parts of a Word file that hold its text. Templates in word/glossary/ are not part of it.
_WORD_TEXT_PART = re.compile(r"word/[^/]*(?:document|header|footer|footnotes|endnotes)[^/]*\.xml")
# Word elements that stand for a character between the pieces of text of a paragraph.
_WORD_CHARACTERS = {"p": "\n", "tr": "\n", "br": "\n", "cr": "\n", "tab": "\t", "ptab": "\t", "noBreakHyphen": "-"}


def extract_text_docx(file_path: str) -> str:
    """Extracts the text of a Word (.docx) file: paragraphs, tables, headers, footers and notes."""
    chunks = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            for target in [name for name in zf.namelist() if _WORD_TEXT_PART.fullmatch(name)]:
                pieces = []
                for event, tag, elem in iter_xml(zf, target, ("start", "end")):
                    if event == "start":
                        pieces.append(_WORD_CHARACTERS.get(tag, ""))
                    elif tag == "t" and elem.text:
                        pieces.append(elem.text)
                    elif tag == "p":
                        elem.clear()
                chunks.append("".join(pieces))
    except Exception as e:
        logger.error(f"Error reading DOCX {file_path}: {e}")
    return "\n".join(chunks)


def extract_text_plain(file_path: str, max_bytes: int = 10 * 1024 * 1024) -> str:
    """
    Extracts text from plain-text, Markdown, CSV, JSON, source code, and HTML files.
    """
    try:
        with open(file_path, "rb") as f:
            raw_bytes = f.read(max_bytes)
        text = decode_text(raw_bytes)
        if str(file_path).lower().endswith((".html", ".htm")):
            return strip_html(text)
        return text
    except Exception as e:
        logger.error(f"Error reading text file {file_path}: {e}")
        return ""


IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tiff",
    ".tif",
    ".gif",
}

AUDIO_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".flac",
    ".m4a",
    ".ogg",
    ".aac",
    ".opus",
}

VIDEO_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".mov",
    ".webm",
    ".avi",
    ".m4v",
}

SUBTITLE_EXTENSIONS = {
    ".srt",
    ".vtt",
    ".lrc",
}

PLAIN_TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".csv",
    ".tsv",
    ".json",
    ".py",
    ".cpp",
    ".c",
    ".h",
    ".hpp",
    ".js",
    ".ts",
    ".html",
    ".htm",
    ".css",
    ".xml",
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".rst",
    ".log",
    ".sh",
    ".rs",
    ".go",
    ".java",
}


def is_image_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() in IMAGE_EXTENSIONS


def is_pdf_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() == ".pdf"


def is_video_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() in VIDEO_EXTENSIONS


def is_media_file(file_path: str) -> bool:
    ext = Path(file_path).suffix.lower()
    return ext in AUDIO_EXTENSIONS or ext in VIDEO_EXTENSIONS


# "[02:18]" or "[01:02:18]" at the start of a transcript or subtitle line.
LINE_TIMESTAMP_PATTERN = re.compile(r"^\[(?:\d{1,2}:)?\d{1,2}:\d{2}\]", re.MULTILINE)


def has_line_timestamps(file_path: str) -> bool:
    """True if this kind of file is read as "[MM:SS] text" lines."""
    return is_media_file(file_path) or Path(file_path).suffix.lower() in SUBTITLE_EXTENSIONS


# Notes the readers add about a file, such as "[Image PNG 1280x720]" or "[Audio WAV 16000Hz 1ch [01:30]]".
FILE_NOTE_PATTERN = re.compile(r"\[(?:OCR|(?:Audio|Video|Image) [^\[\]]*(?:\[[\d:]+\])?)\]")

# What the readers write into a file's text besides its own words. In the index it would make every
# PDF match "page" and its page numbers, every song "title" and every picture "image", and phrases
# running across two pages could not be found. Snippets still show it.
FILES_IN_PARTS = {".pdf", ".pptx", ".xlsx", ".epub", ".tif", ".tiff"}
_PART_START = re.compile(r"^\[(?:Page \d+|Slide \d+|Chapter \d+|Sheet: ([^\]\n]*))\]", re.MULTILINE)
_TAG_LABEL = re.compile(
    r"^(?:Title|Artist|AlbumArtist|Album|Year|Date|Genre|Subtitle|Info|Comment|Description|Subject|Lyrics): ",
    re.MULTILINE,
)
_NOTE_KIND = re.compile(r"\[OCR\]|\[(?:Audio|Video|Image) ")  # the format and size in a note stay findable


def text_to_index(file_path: str, text: str) -> str:
    """The text of a file as it is indexed: without the labels and markers its reader added.
    The name of a sheet stays, as in "[Sheet: Budget]".
    """
    suffix = Path(file_path).suffix.lower()
    if suffix in FILES_IN_PARTS:
        text = _PART_START.sub(lambda part: part.group(1) or "", text)
    if is_media_file(file_path):
        text = _TAG_LABEL.sub("", text)
    if is_media_file(file_path) or suffix in IMAGE_EXTENSIONS:
        text = _NOTE_KIND.sub(" ", text)
    if has_line_timestamps(file_path):
        text = LINE_TIMESTAMP_PATTERN.sub("", text)
    return text


def read_recording_text(file_path: str, thorough: bool = False) -> Tuple[str, bool]:
    """The text of an audio or video file without speech-to-text, and whether its lyrics or
    subtitles give its words, so that it needs no transcript. See read_video_text for `thorough`.
    """
    if is_video_file(file_path):
        return read_video_text(file_path, thorough)
    return read_audio_text(file_path)


def extract_text_from_file(
    file_path: str, include_ocr: bool = True, include_asr: bool = True
) -> str:
    """Extracts searchable text from any supported file type.
    Without OCR or ASR, images and audio/video return only their metadata and sidecars, and
    scanned PDFs nothing.
    """
    ext = Path(file_path).suffix.lower()
    if ext == ".pdf":
        return extract_text_pdf(file_path, include_ocr=include_ocr)
    if ext == ".docx":
        return extract_text_docx(file_path)
    if ext == ".xlsx":
        return extract_text_xlsx(file_path)
    if ext == ".pptx":
        return extract_text_pptx(file_path)
    if ext == ".epub":
        return extract_text_epub(file_path)
    if ext in {".odt", ".ods", ".odp"}:
        return extract_text_odf(file_path)
    if ext in IMAGE_EXTENSIONS:
        return extract_text_image(file_path, include_ocr=include_ocr)
    if ext in AUDIO_EXTENSIONS:
        return extract_text_audio(file_path, include_asr=include_asr)
    if ext in VIDEO_EXTENSIONS:
        return extract_text_video(file_path, include_asr=include_asr)
    if ext in SUBTITLE_EXTENSIONS:
        try:
            return read_subtitle_file(file_path)
        except OSError:
            return ""
    if ext in PLAIN_TEXT_EXTENSIONS:
        return extract_text_plain(file_path)
    return ""
