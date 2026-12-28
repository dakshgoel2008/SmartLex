"""Text and metadata extractors for office files, e-books, images, audio and video."""

import errno
import html
import importlib.metadata
import importlib.util
import math
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
import xml.etree.ElementTree as ET
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

from smartlex.core import fast_speech
from smartlex.core.config import FAST_SPEECH, load_config
from smartlex.core.files import decode_text
from smartlex.core.logger import setup_logger
from smartlex.core.loud_parts import find_music_pieces, opening
from smartlex.core.media_tags import read_media_tags
from smartlex.core.recording import SAMPLE_RATE, get_duration, is_damaged_file, read_parts
from smartlex.core.speech_models import load_whisper

logger = setup_logger(__name__)

# Optional Pillow import for image metadata & OCR preprocessing
try:
    from PIL import ExifTags, Image, ImageOps, ImageStat
except ImportError:
    Image = None
    ExifTags = None
    ImageOps = None
    ImageStat = None

# Pluggable callbacks for OCR (image_path -> str) and ASR (media_path -> str)
# Allows unit tests, custom local models, or enterprise plugins to hook in cleanly.
_custom_ocr_backend: Optional[Callable[[str], str]] = None
_custom_asr_backend: Optional[Callable[[str], str]] = None


def register_ocr_backend(fn: Optional[Callable[[str], str]]) -> None:
    """Registers a custom OCR function `fn(image_path: str) -> str`."""
    global _custom_ocr_backend
    _custom_ocr_backend = fn


def register_asr_backend(fn: Optional[Callable[[str], str]]) -> None:
    """Registers a custom Speech-to-Text ASR function `fn(media_path: str) -> str`."""
    global _custom_asr_backend
    _custom_asr_backend = fn


def format_timestamp(seconds: float) -> str:
    """Formats seconds into `[MM:SS]` or `[HH:MM:SS]` for searchable media snippets."""
    total_secs = max(0, int(round(seconds)))
    hours = total_secs // 3600
    minutes = (total_secs % 3600) // 60
    secs = total_secs % 60
    if hours > 0:
        return f"[{hours:02d}:{minutes:02d}:{secs:02d}]"
    return f"[{minutes:02d}:{secs:02d}]"


# Larger parts of an office file or e-book are skipped: a small "zip bomb" can unpack to terabytes.
MAX_PART_BYTES = 1_000_000_000
MAX_SHEET_TEXT_LENGTH = 10_000_000


def _open_part(archive: zipfile.ZipFile, name: str):
    if archive.getinfo(name).file_size > MAX_PART_BYTES:
        raise ValueError(f"{name} is too large to read")
    return archive.open(name)


def _read_part(archive: zipfile.ZipFile, name: str) -> bytes:
    with _open_part(archive, name) as part:
        return part.read()


def iter_xml(
    archive: zipfile.ZipFile, name: str, events: Sequence[str] = ("end",)
) -> Iterator[Tuple[str, str, ET.Element]]:
    """Yields (event, tag without namespace, element) while reading a part of an office file.
    Callers clear finished elements, so that huge files need little memory.
    """
    with _open_part(archive, name) as part:
        for event, elem in ET.iterparse(part, events):
            yield event, elem.tag.rsplit("}", 1)[-1], elem


def _joined_text(elem: ET.Element) -> str:
    """The text of every <t> element inside `elem`."""
    return "".join(child.text for child in elem.iter() if child.tag.rsplit("}", 1)[-1] == "t" and child.text)


def _related_parts(archive: zipfile.ZipFile, part: str, names: Set[str]) -> Dict[str, Tuple[str, str]]:
    """Maps the link ids of a part of an Office file to (kind of link, linked part), or {} if
    there are none or they are damaged. They are kept in "_rels/<part name>.rels" beside the part.
    """
    folder, file_name = posixpath.split(part)
    links_part = posixpath.join(folder, "_rels", file_name + ".rels")
    related: Dict[str, Tuple[str, str]] = {}
    if links_part not in names:
        return related
    try:
        for _event, tag, elem in iter_xml(archive, links_part):
            if tag == "Relationship" and elem.attrib.get("TargetMode") != "External":
                target = elem.attrib.get("Target", "")
                target = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
                related[elem.attrib.get("Id", "")] = (elem.attrib.get("Type", "").rsplit("/", 1)[-1], target)
    except Exception as e:
        logger.debug(f"Could not read the links of {part}: {e}")
        return {}
    return related


def _link_id(elem: ET.Element) -> str:
    """The r:id attribute, which names a link of the part `elem` is in."""
    return next((value for key, value in elem.attrib.items() if key.endswith("}id")), "")


def _elements(archive: zipfile.ZipFile, part: str, names: Set[str], tags: Set[str]) -> List[ET.Element]:
    """The elements with these names in a small part of an Office file, or [] if it is missing or damaged."""
    if part not in names:
        return []
    try:
        return [elem for _event, tag, elem in iter_xml(archive, part) if tag in tags]
    except Exception as e:
        logger.debug(f"Could not read {part}: {e}")
        return []


def _read_shared_strings(archive: zipfile.ZipFile) -> List[str]:
    """Excel stores each distinct text once, in this table; cells refer to it by number."""
    strings: List[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        try:
            for _event, tag, elem in iter_xml(archive, "xl/sharedStrings.xml"):
                if tag == "si":
                    strings.append(_joined_text(elem))
                    elem.clear()
        except Exception as e:
            # Cells with texts after the damage stay empty; numbers and the other texts are read.
            logger.debug(f"Could not read all texts of the workbook: {e}")
    return strings


def _cell_text(cell: ET.Element, shared_strings: List[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return _joined_text(cell).strip()
    value = next((child.text for child in cell if child.tag.rsplit("}", 1)[-1] == "v"), None)
    value = (value or "").strip()
    if cell_type == "s" and value.isdigit():
        return shared_strings[int(value)].strip() if int(value) < len(shared_strings) else ""
    return value


def _worksheets(archive: zipfile.ZipFile, names: Set[str]) -> List[Tuple[str, str]]:
    """(name on the tab, worksheet part) in the order of the tabs. Chart sheets hold no cells."""
    links = _related_parts(archive, "xl/workbook.xml", names)
    sheets: Dict[str, str] = {}
    for number, tab in enumerate(_elements(archive, "xl/workbook.xml", names, {"sheet"}), start=1):
        if links:
            kind, part = links.get(_link_id(tab), ("", ""))
            if kind != "worksheet":
                continue
        else:
            part = f"xl/worksheets/sheet{number}.xml"  # without its links, the nth tab is sheetN
        if part in names and part not in sheets:
            sheets[part] = tab.attrib.get("name") or Path(part).stem
    others = sorted(
        (name for name in names if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")),
        key=lambda name: [int(piece) if piece.isdigit() else piece for piece in re.split(r"(\d+)", name)],
    )
    for part in others:
        sheets.setdefault(part, Path(part).stem)
    return [(name, part) for part, name in sheets.items()]


def extract_text_xlsx(file_path: str) -> str:
    """Extracts cell text from an .xlsx workbook, prefixing each sheet with `[Sheet: Name]`."""
    output_sections: List[str] = []
    text_length = 0
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            shared_strings = _read_shared_strings(zf)
            for tab_name, worksheet_file in _worksheets(zf, set(zf.namelist())):
                if text_length > MAX_SHEET_TEXT_LENGTH:
                    break
                rows: List[str] = []
                try:
                    for _event, tag, elem in iter_xml(zf, worksheet_file):
                        if tag != "row":
                            continue
                        cells = [
                            _cell_text(cell, shared_strings) for cell in elem if cell.tag.rsplit("}", 1)[-1] == "c"
                        ]
                        row = " | ".join(cell for cell in cells if cell)
                        elem.clear()
                        if row:
                            rows.append(row)
                            text_length += len(row)
                        if text_length > MAX_SHEET_TEXT_LENGTH:
                            break
                except Exception as e:
                    # A damaged sheet keeps the rows read before the damage; the other sheets are read.
                    logger.debug(f"Could not read all of {worksheet_file} in {file_path}: {e}")
                if rows:
                    output_sections.append(f"[Sheet: {tab_name}] " + "\n".join(rows))

    except Exception as e:
        logger.error(f"Error extracting XLSX {file_path}: {e}")

    return "\n\n".join(output_sections)


_SLIDE_PART = re.compile(r"ppt/slides/slide(\d+)\.xml")


def _slides(archive: zipfile.ZipFile, names: Set[str]) -> List[Tuple[int, str, Optional[str]]]:
    """(number, slide part, notes part or None) of each slide, in the order of the presentation."""
    links = _related_parts(archive, "ppt/presentation.xml", names)
    slide_parts: List[str] = []
    for slide_id in _elements(archive, "ppt/presentation.xml", names, {"sldId"}) if links else []:
        kind, part = links.get(_link_id(slide_id), ("", ""))
        if kind == "slide" and part in names and part not in slide_parts:
            slide_parts.append(part)
    if slide_parts:
        numbered = list(enumerate(slide_parts, start=1))
    else:
        # Without the list of slides, the number in a slide's file name is its number.
        numbered = sorted((int(match.group(1)), name) for name in names if (match := _SLIDE_PART.fullmatch(name)))

    slides = []
    for number, part in numbered:
        slide_links = _related_parts(archive, part, names)
        if slide_links:
            notes = next((target for kind, target in slide_links.values() if kind == "notesSlide"), None)
        else:
            match = _SLIDE_PART.fullmatch(part)
            notes = f"ppt/notesSlides/notesSlide{match.group(1)}.xml" if match else None
        slides.append((number, part, notes if notes in names else None))
    return slides


def _paragraph_text(paragraph: ET.Element) -> str:
    """A paragraph of a slide as it is shown: its runs joined, without the slide number."""
    pieces: List[str] = []
    slide_number: Set[ET.Element] = set()
    for elem in paragraph.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "fld" and elem.attrib.get("type") == "slidenum":
            slide_number.update(elem.iter())
        elif tag == "t" and elem.text and elem not in slide_number:
            pieces.append(elem.text)
        elif tag == "br":
            pieces.append(" ")
    return " ".join("".join(pieces).split())


def _slide_paragraphs(archive: zipfile.ZipFile, part: Optional[str]) -> List[str]:
    """The paragraphs of a slide or notes page, or [] if it is missing or damaged."""
    if part is None:
        return []
    try:
        root = ET.fromstring(_read_part(archive, part))
    except Exception as e:
        logger.debug(f"Could not read {part}: {e}")
        return []
    paragraphs = (_paragraph_text(elem) for elem in root.iter() if elem.tag.rsplit("}", 1)[-1] == "p")
    return [text for text in paragraphs if text]


def extract_text_pptx(file_path: str) -> str:
    """Extracts the text and speaker notes of each slide of a PowerPoint (.pptx) file.
    Each slide starts with `[Slide N]`, so search snippets show the exact slide.
    """
    slide_sections: List[str] = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            for number, slide, notes in _slides(zf, set(zf.namelist())):
                paragraphs = _slide_paragraphs(zf, slide) + _slide_paragraphs(zf, notes)
                if paragraphs:
                    slide_sections.append(f"[Slide {number}] " + " ".join(paragraphs))
    except Exception as e:
        logger.error(f"Error extracting PPTX {file_path}: {e}")

    return "\n".join(slide_sections)


# Tags that are never closed must not make these patterns search the rest of the file again
# and again, which would take hours on a large page.
_SCRIPT_PATTERN = re.compile(r"<(script|style)\b[^<>]*>.*?(?:</\1[^<>]*>|\Z)", re.DOTALL | re.IGNORECASE)
_TAG_PATTERN = re.compile(r"<[^<>]+>")
# Tags that style part of a line, as in "<b>S</b>mart" or "H<sub>2</sub>O". They do not end a word.
# Links do, as a footnote link right after a word, "word<a>1</a>", must not hide the word.
_INLINE_TAG_PATTERN = re.compile(
    r"</?(?:abbr|b|bdi|bdo|big|cite|code|data|dfn|em|font|i|kbd|mark|nobr|s|samp|small|span|strike"
    r"|strong|sub|sup|time|tt|u|var|wbr)(?=[\s/>])[^<>]*>",
    re.IGNORECASE,
)


def strip_html(raw_html: str) -> str:
    """Returns the visible text of an HTML page."""
    text = _SCRIPT_PATTERN.sub(" ", raw_html)
    text = _INLINE_TAG_PATTERN.sub("", text)
    text = _TAG_PATTERN.sub(" ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _book_contents(archive: zipfile.ZipFile, package: str) -> Tuple[List[str], List[str]]:
    """The title, authors, description and subjects of an e-book, and its chapters in reading order."""
    root = ET.fromstring(_read_part(archive, package))
    details: List[str] = []
    files: Dict[str, str] = {}
    chapters: List[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag in ("title", "creator", "description", "subject") and elem.text and elem.text.strip():
            details.append(elem.text.strip())
        elif tag == "item" and elem.attrib.get("id") and elem.attrib.get("href"):
            files[elem.attrib["id"]] = elem.attrib["href"]
        elif tag == "itemref" and elem.attrib.get("idref") in files:
            chapters.append(files[elem.attrib["idref"]])
    return details, chapters


def _book_part(link: str, folder: str, names: Set[str]) -> Optional[str]:
    """The part of an e-book that a link in its package file points to. Links can be relative,
    and spaces and other letters in them are written as "%20" and the like.
    """
    for part in (posixpath.join(folder, link), link, posixpath.normpath(posixpath.join(folder, unquote(link)))):
        if part in names:
            return part
    return None


def extract_text_epub(file_path: str) -> str:
    """Extracts the title, authors and description of an e-book (.epub) and the text of its chapters."""
    sections: List[str] = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()
            package = next((name for name in names if name.lower().endswith(".opf")), None)
            details: List[str] = []
            links: List[str] = []
            if package is not None:
                try:
                    details, links = _book_contents(zf, package)
                except Exception as e:
                    logger.debug(f"Could not read the list of chapters of {file_path}: {e}")
            if details:
                sections.append(" — ".join(details))

            # Chapters in reading order, or else every page of the book in the order stored
            folder, name_set = posixpath.dirname(package or ""), set(names)
            chapters = [part for part in (_book_part(link, folder, name_set) for link in links) if part]
            if not chapters:
                chapters = [
                    name for name in names if name.lower().endswith((".xhtml", ".html", ".htm")) and "nav" not in name.lower()
                ]

            for number, chapter in enumerate(chapters, start=1):
                try:
                    text = strip_html(decode_text(_read_part(zf, chapter)))
                except Exception as e:
                    logger.debug(f"Could not read {chapter} of {file_path}: {e}")
                    continue
                if text:
                    sections.append(f"[Chapter {number}] {text}")

    except Exception as e:
        logger.error(f"Error extracting EPUB {file_path}: {e}")

    return "\n\n".join(sections)


_ODF_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
# Styles, links and marks inside a paragraph. They do not end a word, as in "Smart<span>Lex</span>".
_ODF_INLINE_TAGS = {
    _ODF_TEXT + name
    for name in (
        "span", "a", "meta", "soft-page-break", "bookmark", "bookmark-start", "bookmark-end",
        "reference-mark", "reference-mark-start", "reference-mark-end", "change", "change-start", "change-end",
        "toc-mark", "toc-mark-start", "toc-mark-end", "alphabetical-index-mark", "alphabetical-index-mark-start",
        "alphabetical-index-mark-end", "user-index-mark", "user-index-mark-start", "user-index-mark-end",
    )
}
# Document properties that people write. The program name, dates and counts would match many searches.
_ODF_PROPERTIES = {"title", "subject", "description", "keyword", "creator", "initial-creator", "user-defined"}


class _TextCollector:
    """Collects the text between XML tags without keeping the document in memory."""

    def __init__(self):
        self.pieces: List[str] = []
        self._current: List[str] = []

    def start(self, tag, _attributes):
        if tag not in _ODF_INLINE_TAGS:
            self._finish_piece()

    def end(self, tag):
        if tag not in _ODF_INLINE_TAGS:
            self._finish_piece()

    def data(self, text):
        self._current.append(text)

    def close(self):
        self._finish_piece()

    def _finish_piece(self):
        piece = "".join(self._current).strip()
        if piece:
            self.pieces.append(piece)
        self._current = []


def extract_text_odf(file_path: str) -> str:
    """Extracts the properties and the text of OpenDocument files (.odt, .ods, .odp)."""
    properties: List[str] = []
    collector = _TextCollector()
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = set(zf.namelist())
            for prop in _elements(zf, "meta.xml", names, _ODF_PROPERTIES):
                if prop.text and prop.text.strip():
                    properties.append(prop.text.strip())
            if "content.xml" in names:
                parser = ET.XMLParser(target=collector)
                with _open_part(zf, "content.xml") as part:
                    while chunk := part.read(1024 * 1024):
                        parser.feed(chunk)
                parser.close()
    except Exception as e:
        logger.error(f"Error extracting ODF {file_path}: {e}")
    return " ".join(properties + collector.pieces)


# Image metadata is instant to read; OCR takes seconds per image, so the indexer
# runs it as a separate background pass (see processor.run_ocr_pass).
MIN_OCR_SIDE = 8                # images smaller than this cannot hold readable text
MAX_OCR_PIXELS = 80_000_000     # larger images are skipped to bound memory and time
MIN_OCR_CONTRAST = 12           # a near-uniform image (blank page, solid colour) has no text
MAX_OCR_PAGES = 10              # pages read from a multi-page TIFF
OCR_MAX_SIDE = 2000             # the OCR engine shrinks images whose long side exceeds this
TILE_ASPECT_RATIO = 2.5         # long, narrow images above OCR_MAX_SIDE are read in tiles
MAX_OCR_TILES = 12
SIDECAR_MAX_BYTES = 1_000_000
MAX_SUBTITLE_BYTES = 10_000_000

# Subtitle tracks inside videos: codecs with this property hold text; the others hold pictures,
# as on DVDs and Blu-rays.
_TEXT_SUBTITLE_CODEC = 0x20000  # AV_CODEC_PROP_TEXT_SUB
_FORCED_TRACK = 0x40            # AV_DISPOSITION_FORCED
_SKIP_STREAM = 48               # AVDISCARD_ALL
# Styles such as "{\i1}", and the line breaks "\N" and "\n" and hard space "\h" of ASS subtitles
_ASS_STYLE = re.compile(r"\{[^{}]*\}")
_ASS_BREAK = re.compile(r"\\[Nnh]")

_rapidocr_engine = None
_rapidocr_failed = False
_rapidocr_lock = threading.Lock()


def _decode_exif_value(val) -> str:
    """Decodes EXIF byte sequences (including UTF-16LE Windows XP tags & UserComment)."""
    if isinstance(val, bytes):
        if val.startswith(b"ASCII\x00\x00\x00"):
            val = val[8:]
        elif val.startswith(b"UNICODE\x00"):
            return val[8:].decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
        # Check if it looks like UTF-16LE (alternating null bytes)
        if len(val) >= 4 and val[1] == 0 and val[3] == 0:
            return val.decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
        return val.decode("utf-8", errors="ignore").replace("\x00", "").strip()
    if isinstance(val, (tuple, list)):
        # Windows XP tags sometimes come from Pillow as tuple of byte ints
        if val and all(isinstance(x, int) and 0 <= x <= 255 for x in val):
            return bytes(val).decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
        return " ".join(str(x) for x in val)
    return str(val).replace("\x00", "").strip()


# Only the values are indexed, never the field names: indexing "Software:" or
# "Title:" would make every image match a search for "software" or "title".
_IMAGE_INFO_KEYS = {
    "title", "description", "comment", "comments", "author", "keywords", "subject",
    "software", "copyright", "source", "parameters", "prompt", "ocr_text",
}

_EXIF_TEXT_TAGS = {
    "ImageDescription", "Make", "Model", "Software", "Artist", "Copyright",
    "UserComment", "XPTitle", "XPComment", "XPAuthor", "XPKeywords", "XPSubject",
    "DocumentName",
}

_EXIF_DATE_TAGS = {"DateTime", "DateTimeOriginal"}


def _embedded_text_values(img) -> List[str]:
    """Text chunks stored in PNG, WebP and GIF files (img.info)."""
    values = []
    for key, value in (img.info or {}).items():
        if not isinstance(key, str):
            continue
        key_lower = key.lower()
        if key_lower in _IMAGE_INFO_KEYS or key_lower.startswith("text"):
            decoded = _decode_exif_value(value)
            if decoded and len(decoded) < 10000:
                values.append(decoded)
    return values


def _exif_values(img) -> List[str]:
    """Camera, author and description fields from EXIF, plus the capture date."""
    if ExifTags is None or not hasattr(img, "getexif"):
        return []
    exif = img.getexif()
    if not exif:
        return []

    tags = dict(exif.items())
    # DateTimeOriginal and UserComment live in the Exif sub-IFD, not in IFD0.
    try:
        tags.update(exif.get_ifd(ExifTags.IFD.Exif))
    except Exception:
        pass

    values = []
    date_value = ""
    for tag_id, raw_value in tags.items():
        tag_name = ExifTags.TAGS.get(tag_id, "")
        if tag_name in _EXIF_TEXT_TAGS:
            decoded = _decode_exif_value(raw_value)
            if decoded:
                values.append(decoded)
        elif tag_name in _EXIF_DATE_TAGS and not date_value:
            # "2024:05:01 10:30:00" -> "2024-05-01". The time of day is left out
            # because tokens like "10" or "30" would match unrelated numeric queries.
            match = re.match(r"(\d{4}):(\d{2}):(\d{2})", _decode_exif_value(raw_value))
            if match:
                date_value = "-".join(match.groups())
    if date_value:
        values.append(date_value)
    return values


def _xmp_values(img) -> List[str]:
    """Title, description and keywords from an XMP packet (Lightroom, Photoshop, phones)."""
    packet = img.info.get("xmp") or img.info.get("XML:com.adobe.xmp")
    if not packet:
        return []
    if isinstance(packet, bytes):
        packet = packet.decode("utf-8", errors="ignore")
    packet = packet.strip("\x00 \n\r\t")
    try:
        root = ET.fromstring(packet)
    except ET.ParseError:
        return []

    values = []
    for elem in root.iter():
        if not elem.tag.startswith("{http://purl.org/dc/elements/1.1/}"):
            continue
        if elem.tag.split("}")[-1] not in ("title", "description", "subject"):
            continue
        for child in elem.iter():
            if child.text and child.text.strip():
                values.append(child.text.strip())
    return values


def _read_sidecar_caption(file_path: str) -> str:
    """Reads `photo.caption` or `photo.txt` stored next to `photo.jpg`, if present."""
    base = Path(file_path)
    for ext in (".caption", ".txt"):
        sidecar = base.with_suffix(ext)
        if sidecar == base or not sidecar.is_file():
            continue
        try:
            with open(sidecar, "rb") as f:
                text = decode_text(f.read(SIDECAR_MAX_BYTES)).strip()
            if text:
                return text
        except OSError:
            pass
    return ""


def read_image_metadata(file_path: str) -> str:
    """Returns the searchable metadata of an image. Never raises."""
    parts: List[str] = []
    if Image is not None:
        try:
            with Image.open(file_path) as img:
                width, height = img.size
                fmt = (img.format or Path(file_path).suffix.lstrip(".")).upper()
                parts.append(f"[Image {fmt} {width}x{height}]")
                parts.extend(_embedded_text_values(img))
                parts.extend(_exif_values(img))
                parts.extend(_xmp_values(img))
        except Exception as e:
            logger.debug(f"Could not read image metadata for {file_path}: {e}")

    caption = _read_sidecar_caption(file_path)
    if caption:
        parts.append(caption)

    unique_parts = list(dict.fromkeys(part for part in parts if part))
    return "\n".join(unique_parts)



@lru_cache(maxsize=1)
def _installed_rapidocr_version() -> str:
    """Version of the installed `rapidocr` package, or "" if it is not installed."""
    if importlib.util.find_spec("rapidocr") is None:
        return ""
    try:
        return importlib.metadata.version("rapidocr")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


# Engines are named without their patch release ("3.10.1" -> "3.10"), which only fixes mistakes.
# Reading every image or recording again for one would take hours, and two installs of SmartLex
# with different patch releases would read each other's files again at every start.
_PATCH_RELEASE = re.compile(r"\b(\d+\.\d+)\.\d+\b")


def _without_patch_release(name: str) -> str:
    return _PATCH_RELEASE.sub(r"\1", name)


def same_engine(stored: str, current: str) -> bool:
    """True if a file read by the engine `stored` needs no new reading by `current`.
    Before 2.3, engine names held the patch release too, as in "rapidocr-3.10.1".
    """
    return _without_patch_release(stored) == _without_patch_release(current)


def get_ocr_engine_id() -> str:
    """Names the OCR backend run_image_ocr will use, or "" if none.
    Stored per image in the catalog, so images are re-read when it changes.
    """
    if _custom_ocr_backend is not None:
        return "custom"
    if Image is not None and not _rapidocr_failed and _installed_rapidocr_version():
        return f"rapidocr-{_without_patch_release(_installed_rapidocr_version())}"
    if Image is not None and shutil.which("tesseract"):
        return "tesseract"
    return ""


def _get_rapidocr_engine():
    """Creates the shared RapidOCR engine on first use. Call with _rapidocr_lock held."""
    global _rapidocr_engine, _rapidocr_failed
    if _rapidocr_engine is None and not _rapidocr_failed:
        try:
            from rapidocr import RapidOCR  # type: ignore

            _rapidocr_engine = RapidOCR(
                params={"Global.log_level": "error", "Global.max_side_len": OCR_MAX_SIDE}
            )
        except Exception as e:
            _rapidocr_failed = True
            logger.warning(f"RapidOCR could not be started, OCR falls back to Tesseract if installed: {e}")
    return _rapidocr_engine


def _recognize_with_rapidocr(image) -> Optional[List[str]]:
    """Text lines in reading order, or None if RapidOCR is unavailable."""
    with _rapidocr_lock:
        engine = _get_rapidocr_engine()
        if engine is None:
            return None
        result = engine(image)
    return [text.strip() for text in (getattr(result, "txts", None) or ())]


def _recognize_with_tesseract(image) -> List[str]:
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return []
    with tempfile.TemporaryDirectory() as tmpdir:
        image_path = os.path.join(tmpdir, "page.png")
        image.save(image_path)
        proc = subprocess.run(
            [tesseract_bin, image_path, "stdout", "-l", "eng", "--oem", "1"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="ignore",
            timeout=60,
            check=False,
        )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines()]


def _recognize_lines(image) -> List[str]:
    lines = _recognize_with_rapidocr(image)
    if lines is None:
        lines = _recognize_with_tesseract(image)
    # Drop fragments without any letter or digit, such as a lone icon read as "□".
    return [line for line in lines if any(ch.isalnum() for ch in line)]



def _to_rgb(image):
    """Converts any Pillow mode to RGB so text keeps its contrast. Returns None if empty."""
    if image.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N", "F"):
        # 16-bit and float images: stretch the used value range onto 0..255.
        image = image.convert("F")
        low, high = image.getextrema()
        if high <= low:
            return None
        scale = 255.0 / (high - low)
        return image.point(lambda v: (v - low) * scale).convert("L").convert("RGB")

    has_alpha = image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    )
    if not has_alpha:
        return image.convert("RGB")

    # Transparent pixels usually store black, which would hide black text after RGB
    # conversion, so paste onto a background that contrasts with the visible pixels.
    rgba = image.convert("RGBA")
    alpha = rgba.getchannel("A")
    if alpha.getextrema()[1] == 0:
        return None
    visible_mask = alpha.point(lambda a: 255 if a >= 128 else 0)
    if visible_mask.getextrema()[1] == 0:
        visible_mask = alpha.point(lambda a: 255 if a > 0 else 0)
    visible_brightness = ImageStat.Stat(rgba.convert("L"), mask=visible_mask).mean[0]
    background_colour = (0, 0, 0) if visible_brightness > 160 else (255, 255, 255)
    background = Image.new("RGB", rgba.size, background_colour)
    background.paste(rgba, mask=alpha)
    return background


def _prepare_page_for_ocr(page):
    """Returns an upright RGB copy of `page`, or None if it cannot contain text."""
    width, height = page.size
    if min(width, height) < MIN_OCR_SIDE or width * height > MAX_OCR_PIXELS:
        return None
    try:
        page = ImageOps.exif_transpose(page)
    except Exception:
        pass
    rgb = _to_rgb(page)
    if rgb is None:
        return None
    low, high = rgb.convert("L").getextrema()
    if high - low < MIN_OCR_CONTRAST:
        return None
    return rgb


def _reduce_large_jpeg(img) -> None:
    """Lets the JPEG decoder skip detail OCR does not use, which is much faster."""
    width, height = img.size
    long_side, short_side = max(width, height), min(width, height)
    if img.format != "JPEG" or long_side <= 2 * OCR_MAX_SIDE or long_side > short_side * TILE_ASPECT_RATIO:
        return
    scale = OCR_MAX_SIDE / long_side
    img.draft("RGB", (int(width * scale), int(height * scale)))


def _iter_ocr_pages(img):
    """Yields each page worth reading: every page of a multi-page TIFF, else the first frame."""
    page_count = getattr(img, "n_frames", 1) if img.format == "TIFF" else 1
    for page_index in range(min(page_count, MAX_OCR_PAGES)):
        try:
            img.seek(page_index)
            img.load()
        except Exception:
            return
        yield img


def _tile_ranges(length: int, tile_length: int) -> List[Tuple[int, int]]:
    """Splits 0..length into ranges of tile_length that overlap by 10%."""
    # With a 10% overlap each extra tile adds 0.9 tile lengths, so this keeps the
    # number of tiles at or below MAX_OCR_TILES.
    min_tile_length = math.ceil(length / (0.9 * (MAX_OCR_TILES - 1) + 1))
    tile_length = max(tile_length, min_tile_length)
    step = tile_length - tile_length // 10

    ranges = []
    start = 0
    while True:
        end = min(start + tile_length, length)
        ranges.append((start, end))
        if end >= length:
            return ranges
        start += step


def _split_into_tiles(image) -> list:
    """Splits long, narrow images into overlapping tiles, since the OCR engine would
    shrink them until their text is unreadable. Other images stay whole.
    """
    width, height = image.size
    if height > OCR_MAX_SIDE and height > width * TILE_ASPECT_RATIO:
        return [image.crop((0, top, width, bottom))
                for top, bottom in _tile_ranges(height, OCR_MAX_SIDE)]
    if width > OCR_MAX_SIDE and width > height * TILE_ASPECT_RATIO:
        return [image.crop((left, 0, right, height))
                for left, right in _tile_ranges(width, OCR_MAX_SIDE)]
    return [image]


def _ocr_page(page) -> List[str]:
    lines: List[str] = []
    previous_tile_lines: set = set()
    for tile in _split_into_tiles(page):
        tile_lines = _recognize_lines(tile)
        # Text inside the overlap between two tiles is read twice; keep one copy.
        lines.extend(line for line in tile_lines if line not in previous_tile_lines)
        previous_tile_lines = set(tile_lines)
    return lines


def run_image_ocr(file_path: str) -> str:
    """Returns the text visible in an image, or "". Never raises.
    Tries a registered backend, then RapidOCR, then the tesseract command.
    """
    if _custom_ocr_backend is not None:
        try:
            result = _custom_ocr_backend(file_path)
            return result.strip() if result else ""
        except Exception as e:
            logger.error(f"Custom OCR backend failed on {file_path}: {e}")
            return ""

    if Image is None or not get_ocr_engine_id():
        return ""

    page_texts: List[Tuple[int, str]] = []
    page_count = 0
    try:
        with Image.open(file_path) as img:
            if img.size[0] * img.size[1] > MAX_OCR_PIXELS:
                return ""
            _reduce_large_jpeg(img)
            for page_count, page in enumerate(_iter_ocr_pages(img), start=1):
                prepared = _prepare_page_for_ocr(page)
                if prepared is not None:
                    page_texts.append((page_count, "\n".join(_ocr_page(prepared))))
    except OSError as e:
        # Missing, unreadable, truncated or not really an image.
        logger.debug(f"Could not read image for OCR {file_path}: {e}")
    except Exception as e:
        logger.warning(f"OCR failed on {file_path}: {e}")

    # Blank pages are not read, but still count when numbering the pages after them.
    if page_count > 1:
        return "\n".join(f"[Page {number}] {text}" for number, text in page_texts if text)
    return page_texts[0][1] if page_texts else ""


def combine_image_text(metadata: str, ocr_text: str) -> str:
    return "\n".join(part for part in (metadata, ocr_text) if part)


def extract_text_image(file_path: str, include_ocr: bool = True) -> str:
    """Searchable text of an image: its metadata, plus the OCR text when `include_ocr`."""
    metadata = read_image_metadata(file_path)
    if not include_ocr:
        return metadata
    return combine_image_text(metadata, run_image_ocr(file_path))


def _parse_timecode_to_seconds(tc: str) -> Optional[float]:
    """Parses `HH:MM:SS,mmm`, `HH:MM:SS.mmm`, or `MM:SS.xx` into seconds."""
    tc = tc.strip().replace(",", ".")
    parts = tc.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        pass
    return None


# Minutes, seconds and hundredths, as in "[01:23.45]"
_LRC_TIME_TEXT = r"\d{1,3}:\d{2}(?:\.\d{1,3})?"
_LRC_TIME = re.compile(rf"\[({_LRC_TIME_TEXT})\]")
# An LRC line starts with one or more times: "[00:12.00][01:30.00] chorus line".
_LRC_LINE = re.compile(rf"^((?:\[{_LRC_TIME_TEXT}\]\s*)+)(.*)$")
# Enhanced LRC also marks the time of each word: "<00:12.34>".
_LRC_WORD_TIME = re.compile(rf"<{_LRC_TIME_TEXT}>")


def parse_lrc(raw_content: str) -> str:
    """Converts LRC lyrics into `[MM:SS] text` lines in time order, or "" if they are not LRC."""
    entries: List[Tuple[float, str]] = []
    for line in raw_content.splitlines():
        match = _LRC_LINE.match(line.replace("\ufeff", "").strip())
        if not match:
            continue
        lyric = " ".join(_LRC_WORD_TIME.sub(" ", match.group(2)).split())
        if lyric:
            for time_text in _LRC_TIME.findall(match.group(1)):
                entries.append((_parse_timecode_to_seconds(time_text), lyric))
    entries.sort(key=lambda entry: entry[0])
    return "\n".join(f"{format_timestamp(seconds)} {lyric}" for seconds, lyric in entries)


def parse_subtitle_text(raw_content: str) -> str:
    """Converts SRT, WebVTT or LRC content into `[MM:SS] text` lines."""
    lyrics = parse_lrc(raw_content)
    if lyrics:
        return lyrics
    lines = raw_content.splitlines()
    entries: List[str] = []

    # SRT / WebVTT timecode arrow pattern: `00:01:15,000 --> 00:01:18,500` or `01:15.000 --> 01:18.500`
    arrow_pattern = re.compile(
        r"((?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})"
    )

    current_ts: Optional[str] = None
    current_lines: List[str] = []

    def flush_cue():
        if current_lines:
            text_joined = " ".join(current_lines)
            text_clean = _TAG_PATTERN.sub("", text_joined).strip()
            if text_clean:
                if current_ts:
                    entries.append(f"{current_ts} {text_clean}")
                else:
                    entries.append(text_clean)

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.upper().startswith("WEBVTT") or line.startswith("NOTE"):
            if not line and current_lines:
                flush_cue()
                current_lines = []
            continue

        # Skip pure numeric SRT cue counters
        if line.isdigit() and not current_lines:
            continue

        m = arrow_pattern.search(line)
        if m:
            if current_lines:
                flush_cue()
                current_lines = []
            secs = _parse_timecode_to_seconds(m.group(1))
            current_ts = format_timestamp(secs) if secs is not None else None
        else:
            current_lines.append(line)

    if current_lines:
        flush_cue()

    return "\n".join(entries)


def read_subtitle_file(file_path: str) -> str:
    with open(file_path, "rb") as f:
        return parse_subtitle_text(decode_text(f.read(MAX_SUBTITLE_BYTES)))


SUBTITLE_SUFFIXES = (".srt", ".vtt", ".lrc")
# A folder listing is kept this long. Folders changed just now are listed every time,
# as some drives store change times to the second or do not update them.
_FOLDER_LISTING_SECONDS = 30
_RECENT_CHANGE_NS = 3_000_000_000


def _list_subtitle_names(folder: str) -> Tuple[str, ...]:
    with os.scandir(folder) as entries:
        return tuple(entry.name for entry in entries if entry.name.lower().endswith(SUBTITLE_SUFFIXES))


@lru_cache(maxsize=16)
def _cached_subtitle_names(folder: str, _change_time_ns: int, _period: int) -> Tuple[str, ...]:
    return _list_subtitle_names(folder)


def _subtitle_names(folder: str) -> Tuple[str, ...]:
    """Lists a folder once for all recordings in it; once for each took minutes in music folders."""
    try:
        change_time_ns = os.stat(folder).st_mtime_ns
        if time.time_ns() - change_time_ns < _RECENT_CHANGE_NS:
            return _list_subtitle_names(folder)
        period = int(time.monotonic() // _FOLDER_LISTING_SECONDS)
        return _cached_subtitle_names(folder, change_time_ns, period)
    except OSError:
        return ()


def find_and_parse_sidecar_subtitles(media_path: str) -> str:
    """Reads subtitles or lyrics next to a recording: `talk.srt`, `talk.vtt`, `talk.lrc` or `talk.en.srt`."""
    p = Path(media_path)
    parent = p.parent
    stem = p.stem

    if not parent.is_dir():
        return ""

    candidates = [parent / f"{stem}{ext}" for ext in SUBTITLE_SUFFIXES]
    candidates = [path for path in candidates if path.is_file()]
    # Also language-tagged ones such as `talk.en.srt`
    tagged = sorted(parent / name for name in _subtitle_names(str(parent)) if name.startswith(f"{stem}."))
    candidates += [item for item in tagged if item not in candidates and item.is_file()]

    parsed_chunks: List[str] = []
    for cand in candidates:
        try:
            parsed = read_subtitle_file(str(cand))
            if parsed:
                parsed_chunks.append(parsed)
        except OSError:
            pass

    return "\n".join(parsed_chunks)


def _parse_wav_metadata(file_path: str) -> List[str]:
    """
    Extracts WAV audio properties (sample rate, channels, duration) and RIFF `LIST`/`INFO`
    metadata chunks (`INAM` Title, `IART` Artist, `IPRD` Album, `ICMT` Comment, `IGNR` Genre).
    """
    info: List[str] = []
    try:
        with wave.open(file_path, "rb") as wf:
            channels = wf.getnchannels()
            rate = wf.getframerate()
            frames = wf.getnframes()
            duration = frames / float(rate) if rate > 0 else 0.0
            info.append(
                f"[Audio WAV {rate}Hz {channels}ch {format_timestamp(duration)}]"
            )
    except Exception:
        pass

    # Parse RIFF LIST/INFO chunks directly from binary
    riff_labels = {
        b"INAM": "Title",
        b"IART": "Artist",
        b"IPRD": "Album",
        b"ICMT": "Comment",
        b"IGNR": "Genre",
        b"ICRD": "Date",
        b"ISBJ": "Subject",
    }
    try:
        with open(file_path, "rb") as f:
            raw = f.read(256 * 1024)
        for fourcc, label in riff_labels.items():
            idx = raw.find(fourcc)
            if idx != -1 and idx + 8 <= len(raw):
                sz = struct.unpack("<I", raw[idx + 4 : idx + 8])[0]
                if 0 < sz < 4096 and idx + 8 + sz <= len(raw):
                    val = (
                        raw[idx + 8 : idx + 8 + sz]
                        .decode("utf-8", errors="ignore")
                        .rstrip("\x00")
                        .strip()
                    )
                    if val:
                        info.append(f"{label}: {val}")
    except OSError:
        pass

    return info


def read_tag_lines(file_path: str) -> Tuple[List[str], bool]:
    """The tags of an audio or video file as "Label: value" lines, and whether they hold lyrics.
    Timed lyrics become "[MM:SS] text" lines.
    """
    lines = _parse_wav_metadata(file_path) if file_path.lower().endswith(".wav") else []
    tags = read_media_tags(file_path)
    lines.extend(f"{label}: {value}" for label, value in tags.fields)
    lines.extend(f"{format_timestamp(seconds)} {text}" for seconds, text in tags.timed_lyrics)
    lines.extend(parse_lrc(lyrics) or f"Lyrics: {lyrics}" for lyrics in tags.lyrics)
    return lines, bool(tags.lyrics or tags.timed_lyrics)


def needs_transcript(file_path: str) -> bool:
    """False when lyrics in the file or subtitles next to it already give the words of a recording."""
    tags = read_media_tags(file_path)
    return not (tags.lyrics or tags.timed_lyrics or find_and_parse_sidecar_subtitles(file_path))


# Speech-to-text runs as a separate background pass after OCR (see processor.run_asr_pass).
# Larger batches are no faster on CPU and make cancel checks further apart.
ASR_BATCH_SIZE = 1
# Hindi and Urdu use many tokens per word, so 30 s chunks hit the model's token limit and lose
# words. Shorter chunks fix that, but they are slower and do not help English.
SHORT_CHUNK_LANGUAGES = {"hi", "ur"}
SHORT_CHUNK_SECONDS = 15
# Whisper's own test for a segment it made up from music or noise.
NO_SPEECH_PROBABILITY = 0.6
LOW_AVERAGE_LOG_PROBABILITY = -1.0

_whisper_pipeline = None
_whisper_model_name = ""
_asr_model_problem = ""  # why the speech model could not be loaded, for the user
# Held while a speech model loads or transcribes, so only one does at a time.
_asr_lock = threading.Lock()


def _installed_faster_whisper_version() -> str:
    """Version of the installed `faster-whisper` package, or "" if it is not installed."""
    if importlib.util.find_spec("faster_whisper") is None:
        return ""
    try:
        return importlib.metadata.version("faster-whisper")
    except importlib.metadata.PackageNotFoundError:
        return ""


def is_asr_installed() -> bool:
    return fast_speech.is_installed()


def asr_model_problem() -> str:
    """Returns why speech search could not start, or "" if it did."""
    return _asr_model_problem


def _note_asr_model_problem(error: Exception) -> None:
    global _asr_model_problem
    logger.warning(f"The speech model could not be loaded, audio is not transcribed: {error}", exc_info=True)
    if getattr(error, "errno", None) == errno.ENOSPC:
        _asr_model_problem = "There is not enough disk space for the speech model."
    elif isinstance(error, MemoryError):
        _asr_model_problem = "There is not enough free memory for the speech model."
    else:
        _asr_model_problem = "The speech model could not be downloaded or started. Check your connection."


def get_asr_engine_id() -> str:
    """Names the speech-to-text backend run_audio_asr will use, or "" if none.
    Stored per file in the catalog, so recordings are transcribed again when it changes.
    """
    if _custom_asr_backend is not None:
        return "custom"
    settings = load_config()
    if _asr_model_problem or not settings["ASR_ENABLED"]:
        return ""

    if settings["ASR_MODEL"] == FAST_SPEECH:
        if not fast_speech.is_installed():
            return ""
        engine = fast_speech.ENGINE_ID
    else:
        version = _installed_faster_whisper_version()
        if not version:
            return ""
        engine = f"faster-whisper-{_without_patch_release(version)}-{settings['ASR_MODEL']}"
    return f"{engine}-{settings['ASR_LANGUAGE']}" if settings["ASR_LANGUAGE"] else engine


def retry_failed_asr_model() -> None:
    """Lets the next load try again, so a failed download does not last until a restart."""
    global _asr_model_problem
    _asr_model_problem = ""


def _get_whisper_pipeline(model_name: str):
    """Loads the shared model on first use. Call with _asr_lock held."""
    global _whisper_pipeline, _whisper_model_name
    if _asr_model_problem:
        return None
    if _whisper_pipeline is None or _whisper_model_name != model_name:
        try:
            fast_speech.unload()
            from faster_whisper import BatchedInferencePipeline  # type: ignore

            _whisper_pipeline = BatchedInferencePipeline(model=load_whisper(model_name))
            _whisper_model_name = model_name
        except Exception as e:
            _whisper_pipeline = None
            _note_asr_model_problem(e)
    return _whisper_pipeline


def _prepare_fast_speech(language: str) -> None:
    """Loads the fast speech models. Call with _asr_lock held."""
    global _whisper_pipeline
    _whisper_pipeline = None
    try:
        fast_speech.prepare(language)
    except Exception as e:
        _note_asr_model_problem(e)


def lower_thread_priority() -> None:
    """Lets other programs go first. Model threads started by this thread inherit it.
    Only Linux has a priority per thread; elsewhere this would slow the whole app down.
    """
    if sys.platform != "linux":
        return
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except OSError as e:
        logger.debug(f"Could not lower the thread priority: {e}")


def prepare_asr_model(should_cancel: Optional[Callable[[], bool]] = None) -> bool:
    """Loads the speech model, downloading it once if needed. Returns False if it failed
    or was cancelled. A download cannot be interrupted, so only the wait for it is.
    """
    if _custom_asr_backend is not None:
        return True

    def load() -> None:
        lower_thread_priority()
        settings = load_config()
        with _asr_lock:
            if settings["ASR_MODEL"] == FAST_SPEECH:
                _prepare_fast_speech(settings["ASR_LANGUAGE"])
            else:
                _get_whisper_pipeline(settings["ASR_MODEL"])

    loader = threading.Thread(target=load, name="SmartLexSpeechModel", daemon=True)
    loader.start()
    while loader.is_alive():
        if should_cancel is not None and should_cancel():
            return False
        loader.join(0.2)
    return not _asr_model_problem


def _build_transcript(
    file_path: str,
    transcribe_part: Callable[..., Iterable],
    should_cancel: Optional[Callable[[], bool]],
    on_progress: Optional[Callable[[float], None]],
) -> Optional[str]:
    """Transcribes a recording part by part into "[MM:SS] text" lines. Returns None if cancelled."""
    lines = []
    duration = get_duration(file_path)
    for part in read_parts(file_path):
        for segment in transcribe_part(part.samples):
            if should_cancel is not None and should_cancel():
                return None
            text = segment.text.strip()
            if text:
                lines.append(f"{format_timestamp(part.start_seconds + segment.start)} {text}")
            if on_progress is not None and duration:
                on_progress(min(1.0, (part.start_seconds + segment.end) / duration))
    return "\n".join(lines)


def _transcribe_with_fast_speech(
    file_path: str,
    should_cancel: Optional[Callable[[], bool]],
    on_progress: Optional[Callable[[float], None]],
) -> Optional[str]:
    with _asr_lock:
        language = load_config()["ASR_LANGUAGE"]
        return _build_transcript(
            file_path, lambda samples: fast_speech.transcribe(samples, language), should_cancel, on_progress
        )


def _transcribe_with_whisper(
    file_path: str,
    should_cancel: Optional[Callable[[], bool]],
    on_progress: Optional[Callable[[float], None]],
) -> Optional[str]:
    with _asr_lock:
        settings = load_config()
        pipeline = _get_whisper_pipeline(settings["ASR_MODEL"])
        if pipeline is None:
            return None

        def transcribe_part(samples) -> Iterable:
            speech = fast_speech.find_speech(samples)
            music_pieces = find_music_pieces(samples, speech)
            if music_pieces is not None:
                return _transcribe_music(pipeline, samples, speech, music_pieces, settings["ASR_LANGUAGE"])
            language = (
                settings["ASR_LANGUAGE"] or pipeline.model.detect_language(samples, vad_filter=True)[0]
            )
            # Silence and music are skipped by the built-in voice activity filter.
            segments, _info = pipeline.transcribe(
                samples,
                batch_size=ASR_BATCH_SIZE,
                language=language,
                chunk_length=SHORT_CHUNK_SECONDS if language in SHORT_CHUNK_LANGUAGES else None,
            )
            return segments

        return _build_transcript(file_path, transcribe_part, should_cancel, on_progress)


def _transcribe_music(pipeline, samples, speech: List[dict], pieces: List[dict], language: str) -> Iterable:
    """Transcribes each piece of a song on its own, leaving out what Whisper made up."""
    if not pieces:
        return []
    language = language or pipeline.model.detect_language(opening(samples, speech))[0]
    segments, _info = pipeline.transcribe(
        samples,
        batch_size=ASR_BATCH_SIZE,
        language=language,
        clip_timestamps=[
            {"start": piece["start"] / SAMPLE_RATE, "end": piece["end"] / SAMPLE_RATE} for piece in pieces
        ],
    )
    return (
        segment
        for segment in segments
        if segment.no_speech_prob <= NO_SPEECH_PROBABILITY or segment.avg_logprob >= LOW_AVERAGE_LOG_PROBABILITY
    )


def run_audio_asr(
    file_path: str,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[float], None]] = None,
) -> Optional[str]:
    """Transcribes speech as "[MM:SS] text" lines; "" means the file holds no speech or is damaged.
    Returns None when it failed or `should_cancel` stopped it, so it is retried later.
    """
    if _custom_asr_backend is not None:
        try:
            result = _custom_asr_backend(file_path)
            return result.strip() if result else ""
        except Exception as e:
            logger.error(f"Custom ASR backend failed on {file_path}: {e}")
            return None

    if not get_asr_engine_id():
        return None
    use_fast_speech = load_config()["ASR_MODEL"] == FAST_SPEECH
    transcribe = _transcribe_with_fast_speech if use_fast_speech else _transcribe_with_whisper
    try:
        return transcribe(file_path, should_cancel, on_progress)
    except Exception as e:
        logger.warning(f"Could not transcribe {file_path}: {e}")
        return "" if is_damaged_file(e) else None


def _as_text(value) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


def _is_dialogue_track(stream) -> bool:
    """True for a subtitle track of text, unless it is forced: those only translate signs and
    lines in another language, so they do not give the words of a video."""
    try:
        if not stream.codec_context.codec.properties & _TEXT_SUBTITLE_CODEC:
            return False
    except Exception:  # no decoder for this track
        return False
    try:
        disposition = stream.disposition
        forced = int(getattr(disposition, "value", disposition)) & _FORCED_TRACK
    except Exception:  # PyAV 12 does not tell
        forced = 0
    title = _as_text(stream.metadata.get("title", ""))
    return not forced and "forced" not in title.lower()


def _skip_stream(stream) -> None:
    """Lets the demuxer skip a stream; an MP4 then reads only its subtitles, not the whole file."""
    try:
        stream.discard = _SKIP_STREAM
    except Exception:  # older PyAV
        pass


def _ass_dialogue(event: str) -> str:
    """The text of a subtitle line that FFmpeg gives as ASS: "ReadOrder,Layer,Style,Name,MarginL,
    MarginR,MarginV,Effect,Text", or before FFmpeg 3 "Dialogue: Layer,Start,End,Style,...,Text"."""
    fields = 10 if event.startswith("Dialogue:") else 9
    parts = event.split(",", fields - 1)
    return _ASS_BREAK.sub(" ", _ASS_STYLE.sub("", parts[-1])) if len(parts) == fields else ""


def _subtitle_line(packet) -> str:
    """The text of one subtitle packet, or "" for a picture or a packet that clears the screen."""
    texts = []
    for decoded in packet.decode():
        # Older PyAV gives sets of subtitles, newer PyAV the subtitles themselves.
        for subtitle in decoded.rects if hasattr(decoded, "rects") else (decoded,):
            kind = _as_text(getattr(subtitle, "type", ""))
            if kind == "text":
                texts.append(_as_text(subtitle.text))
            elif kind == "ass":
                texts.append(_ass_dialogue(_as_text(subtitle.ass)))
    return " ".join(_TAG_PATTERN.sub("", " ".join(texts)).split())


def has_subtitle_tracks(file_path: str) -> bool:
    """True if a video has a subtitle track of text inside, found from its header alone."""
    try:
        import av  # type: ignore

        with av.open(file_path, metadata_errors="ignore") as container:
            return any(_is_dialogue_track(stream) for stream in container.streams.subtitles)
    except Exception:  # no PyAV, or not a readable video
        return False


def read_subtitle_tracks(file_path: str) -> Optional[str]:
    """The text subtitle tracks inside a video as "[MM:SS] text" lines, one track after the other,
    or None without PyAV. This can mean reading the whole file.
    """
    try:
        import av  # type: ignore
    except ImportError:
        return None

    tracks: Dict[int, List[str]] = {}
    try:
        with av.open(file_path, metadata_errors="ignore") as container:
            streams = [stream for stream in container.streams.subtitles if _is_dialogue_track(stream)]
            tracks = {stream.index: [] for stream in streams}
            if not streams:
                return ""
            for stream in container.streams:
                if stream.index not in tracks:
                    _skip_stream(stream)
            start = (container.start_time or 0) / av.time_base
            size = 0
            for packet in container.demux(streams):
                if not packet.size:
                    continue  # the empty packets that end each track
                try:
                    line = _subtitle_line(packet)
                except av.error.FFmpegError:
                    continue  # one damaged line
                if not line:
                    continue
                timestamp = packet.pts if packet.pts is not None else packet.dts
                if timestamp is not None and packet.time_base:
                    line = f"{format_timestamp(float(timestamp * packet.time_base) - start)} {line}"
                tracks[packet.stream.index].append(line)
                size += len(line) + 1
                if size > MAX_SUBTITLE_BYTES:
                    break
    except Exception as e:
        # A damaged or cut off file keeps the lines before the damage.
        logger.debug(f"Could not read the subtitles inside {file_path}: {e}")
    return "\n".join(line for lines in tracks.values() for line in lines)


def _read_subtitle_track_with_ffmpeg(file_path: str) -> str:
    """The first subtitle track inside a video, read by the `ffmpeg` command if it is installed."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return ""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-v", "quiet", "-i", str(file_path), "-map", "0:s:0", "-f", "srt", "-"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="ignore",
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return parse_subtitle_text(proc.stdout)
    except Exception:
        pass
    return ""


def read_audio_text(file_path: str) -> Tuple[str, bool]:
    """The tags of an audio file and the transcripts or lyrics next to it, and whether its lyrics
    or those files give its words, so that it needs no transcript."""
    parts, has_lyrics = read_tag_lines(file_path)
    sidecar_subs = find_and_parse_sidecar_subtitles(file_path)
    if sidecar_subs:
        parts.append(sidecar_subs)
    return "\n".join(parts), bool(has_lyrics or sidecar_subs)


def read_video_text(file_path: str, thorough: bool = False) -> Tuple[str, bool]:
    """The tags of a video and its subtitles, and whether those give its words, so that it needs no
    transcript. Only `ffmpeg`, if installed, reads the subtitles inside it, for at most 15 s; with
    `thorough` PyAV reads them however long that takes, which is still far quicker than transcribing.
    """
    parts: List[str] = [f"[Video {Path(file_path).suffix.lstrip('.').upper()}]"]
    tag_lines, has_lyrics = read_tag_lines(file_path)
    parts.extend(tag_lines)

    inside = read_subtitle_tracks(file_path) if thorough else None
    if inside is None:
        inside = _read_subtitle_track_with_ffmpeg(file_path)
    if inside:
        parts.append(inside)

    # Sidecar subtitles (`.srt`, `.vtt`, `.lrc`, including `.en.srt`)
    sidecar_subs = find_and_parse_sidecar_subtitles(file_path)
    if sidecar_subs:
        parts.append(sidecar_subs)
    return "\n".join(parts), bool(has_lyrics or inside or sidecar_subs)


def _with_transcript(file_path: str, text: str, transcribe: bool) -> str:
    transcript = run_audio_asr(file_path) if transcribe else ""
    return "\n".join(part for part in (text, transcript) if part)


def extract_text_audio(file_path: str, include_asr: bool = True) -> str:
    """Audio tags and sidecar transcripts, or speech-to-text when `include_asr` and there are none."""
    text, has_words = read_audio_text(file_path)
    return _with_transcript(file_path, text, include_asr and not has_words)


def extract_text_video(file_path: str, include_asr: bool = True) -> str:
    """Container metadata and subtitles, or speech-to-text when `include_asr` and there are none."""
    text, has_words = read_video_text(file_path, thorough=include_asr)
    return _with_transcript(file_path, text, include_asr and not has_words)

