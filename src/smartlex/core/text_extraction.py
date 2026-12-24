import atexit
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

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
    iter_xml,
    read_subtitle_file,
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


def _ocr_scanned_pdf_pages(file_path: str, max_pages: int = 10) -> str:
    """
    If a PDF contains scanned images with zero digital text, renders pages to PNG
    via `pdftoppm` (if available) and runs OCR on each page.
    """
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
                    "150",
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
    global _exit_wait_registered
    pages = []
    # Python opens the file, so any path that Python can open works on every system.
    with open(file_path, "rb") as handle, _pdf_lock:
        pdf = pypdfium2.PdfDocument(handle)
        if not _exit_wait_registered:
            # At exit, pypdfium2 also closes PDFs that are still open, through a hook that its
            # first PDF registers. Registered after that, this runs before it.
            atexit.register(_stop_pdf_reading_at_exit)
            _exit_wait_registered = True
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


def extract_text_pdf(file_path: str) -> str:
    """Extracts PDF text with `[Page N]` markers, falling back to pdftotext, then OCR."""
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

    # Scanned PDF fallback (if digital text extraction yielded nothing)
    return _ocr_scanned_pdf_pages(file_path)


def extract_text_docx(file_path: str) -> str:
    """
    Extracts the text of a Word (.docx) file, including paragraphs,
    tables, headers, and footers, by reading the OpenXML ZIP archive directly.
    """
    chunks = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            xml_targets = [
                name
                for name in zf.namelist()
                if name.startswith("word/")
                and name.endswith(".xml")
                and (
                    "document" in name
                    or "header" in name
                    or "footer" in name
                    or "footnotes" in name
                )
            ]
            for target in xml_targets:
                paragraphs = []
                for event, tag, elem in iter_xml(zf, target, ("start", "end")):
                    if event == "start" and tag in ("p", "tr", "br"):
                        paragraphs.append("\n")
                    elif event == "end" and tag == "t" and elem.text:
                        paragraphs.append(elem.text)
                    elif event == "end" and tag == "p":
                        elem.clear()
                chunks.append("".join(paragraphs))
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


def is_media_file(file_path: str) -> bool:
    ext = Path(file_path).suffix.lower()
    return ext in AUDIO_EXTENSIONS or ext in VIDEO_EXTENSIONS


# "[02:18]" or "[01:02:18]" at the start of a transcript or subtitle line.
LINE_TIMESTAMP_PATTERN = re.compile(r"^\[(?:\d{1,2}:)?\d{1,2}:\d{2}\]", re.MULTILINE)


def has_line_timestamps(file_path: str) -> bool:
    """True if this kind of file is read as "[MM:SS] text" lines."""
    return is_media_file(file_path) or Path(file_path).suffix.lower() in SUBTITLE_EXTENSIONS


def extract_text_from_file(
    file_path: str, include_ocr: bool = True, include_asr: bool = True
) -> str:
    """Extracts searchable text from any supported file type.
    Without OCR or ASR, images and audio/video return only their metadata and sidecars.
    """
    ext = Path(file_path).suffix.lower()
    if ext == ".pdf":
        return extract_text_pdf(file_path)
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
