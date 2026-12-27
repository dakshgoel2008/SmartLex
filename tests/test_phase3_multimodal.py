import concurrent.futures
import os
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import wave
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image, PngImagePlugin

import smartlex
from media_samples import m4a
from smartlex.core import text_extraction
from smartlex.core.media_extractors import (
    register_asr_backend,
    register_ocr_backend,
)
from smartlex.core.native_engine import SmartLexEngine, tokenize_keywords
from smartlex.core.processor import process_files_parallel
from smartlex.core.text_extraction import extract_text_pdf


def write_pdf(path: Path, pages) -> None:
    """Writes a small PDF in Helvetica. Each item of `pages` is the list of lines on that page."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_objects = []
    for lines in pages:
        stream = "BT /F1 12 Tf 72 720 Td " + "".join(f"({line}) Tj 0 -16 Td " for line in lines) + "ET"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objects)} 0 R >>"
        )
        page_objects.append(len(objects))
    kids = " ".join(f"{number} 0 R" for number in page_objects)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_objects)} >>"

    data = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref_start = len(data)
    data += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    data += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    data += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode()
    path.write_bytes(data)


class TestPhase3Multimodal(unittest.TestCase):
    """End-to-end tests for office, image, audio and video extraction and type: filters."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.index_path = str(self.root / "test_phase3.slex")
        self.catalog_path = str(self.root / "test_phase3.db")
        self.engine = SmartLexEngine(
            index_file=self.index_path,
            catalog_file=self.catalog_path,
        )
        # Keeps tests from loading a real speech model when one is installed.
        register_asr_backend(lambda path: "")

    def tearDown(self):
        register_ocr_backend(None)
        register_asr_backend(None)
        self.temp_dir.cleanup()


    def _create_sample_xlsx(self, path: Path) -> None:
        workbook_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
            <sheets>
                <sheet name="Q4 Financials" sheetId="1" r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>
            </sheets>
        </workbook>"""

        shared_strings_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="3" uniqueCount="3">
            <si><t>Department</t></si>
            <si><t>Photonic Quantum Hardware</t></si>
            <si><t>Approved Budget</t></si>
        </sst>"""

        sheet1_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
            <sheetData>
                <row r="1">
                    <c r="A1" t="s"><v>0</v></c>
                    <c r="B1" t="s"><v>2</v></c>
                </row>
                <row r="2">
                    <c r="A2" t="s"><v>1</v></c>
                    <c r="B2"><v>4850000</v></c>
                </row>
            </sheetData>
        </worksheet>"""

        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("xl/workbook.xml", workbook_xml)
            zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
            zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)

    def _create_sample_pptx(self, path: Path) -> None:
        slide1_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
               xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
            <p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r>
                <a:t>Executive Summary Overview</a:t>
            </a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>
        </p:sld>"""

        slide2_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
               xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
            <p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r>
                <a:t>Zero Latency Hyperscale Architecture</a:t>
            </a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>
        </p:sld>"""

        notes2_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <p:notes xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
                 xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
            <p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r>
                <a:t>Mention the custom Rust and C++20 SIMD kernels during demo.</a:t>
            </a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>
        </p:notes>"""

        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("ppt/slides/slide1.xml", slide1_xml)
            zf.writestr("ppt/slides/slide2.xml", slide2_xml)
            zf.writestr("ppt/notesSlides/notesSlide2.xml", notes2_xml)

    def _create_sample_epub(self, path: Path) -> None:
        opf_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <package xmlns="http://www.idpf.org/2007/opf" version="2.0">
            <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
                <dc:title>Distributed Consensus Systems</dc:title>
                <dc:creator>Dr. Leslie Lamport</dc:creator>
            </metadata>
            <manifest>
                <item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>
            </manifest>
            <spine>
                <itemref idref="ch1"/>
            </spine>
        </package>"""

        ch1_xhtml = """<html><body><h1>Chapter 1: Paxos and Raft</h1>
        <p>Byzantine fault tolerance guarantees safety even when nodes equivocate.</p>
        </body></html>"""

        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("OEBPS/content.opf", opf_xml)
            zf.writestr("OEBPS/chapter1.xhtml", ch1_xhtml)

    def _create_sample_png(self, path: Path) -> None:
        img = Image.new("RGB", (1280, 720), color=(20, 40, 80))
        meta = PngImagePlugin.PngInfo()
        meta.add_text("Title", "Kubernetes Cluster Topology Diagram")
        meta.add_text("Author", "Platform Engineering Team")
        img.save(path, "PNG", pnginfo=meta)

    def _create_sample_mp3_with_id3v2(self, path: Path) -> None:
        def make_id3v23_frame(frame_id: bytes, text: str) -> bytes:
            payload = b"\x03" + text.encode("utf-8")  # 0x03 = UTF-8
            return frame_id + struct.pack(">I", len(payload)) + b"\x00\x00" + payload

        frames = (
            make_id3v23_frame(b"TIT2", "Keynote on Neuromorphic Computing")
            + make_id3v23_frame(b"TPE1", "Prof. Carver Mead")
            + make_id3v23_frame(b"TALB", "Silicon Valley Symposium 2026")
        )
        size = len(frames)
        synchsafe = bytes(
            [
                (size >> 21) & 0x7F,
                (size >> 14) & 0x7F,
                (size >> 7) & 0x7F,
                size & 0x7F,
            ]
        )
        header = b"ID3\x03\x00\x00" + synchsafe
        path.write_bytes(header + frames + b"\xff\xfb\x90\x64" * 64)

    def _create_sample_wav(self, path: Path) -> None:
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00\x00\x00" * 16000)  # 1 second stereo 16kHz

    def _create_sample_mp4_with_srt(self, mp4_path: Path, srt_path: Path) -> None:
        mp4_path.write_bytes(m4a([(b"\xa9nam", "Autonomous Robotics Field Test")]))

        srt_content = """1
00:00:12,000 --> 00:00:16,500
Initializing lidar calibration sequence on rover alpha.

2
00:02:18,400 --> 00:02:23,000
Obstacle avoidance trajectory converged using reinforcement learning.
"""
        srt_path.write_text(srt_content, encoding="utf-8")


    def test_1_office_and_ebook_extractors(self):
        """Verifies .xlsx, .pptx (with speaker notes), and .epub indexing & location markers."""
        xlsx_path = self.root / "budget_2026.xlsx"
        pptx_path = self.root / "architecture_deck.pptx"
        epub_path = self.root / "consensus_book.epub"

        self._create_sample_xlsx(xlsx_path)
        self._create_sample_pptx(pptx_path)
        self._create_sample_epub(epub_path)

        process_files_parallel(
            [str(xlsx_path), str(pptx_path), str(epub_path)],
            engine=self.engine,
        )

        # 1. Search Excel spreadsheet content & numeric values
        xlsx_hits = self.engine.search("photonic quantum 4850000")
        self.assertEqual(len(xlsx_hits), 1)
        self.assertEqual(xlsx_hits[0]["path"], str(xlsx_path))
        self.assertIn("[Sheet: Q4 Financials]", xlsx_hits[0]["snippet"])

        # 2. Search PowerPoint slide + speaker notes
        pptx_hits = self.engine.search("hyperscale simd kernels")
        self.assertEqual(len(pptx_hits), 1)
        self.assertEqual(pptx_hits[0]["path"], str(pptx_path))
        self.assertIn("[Slide 2]", pptx_hits[0]["snippet"])

        # 3. Search EPUB metadata + chapter content
        epub_hits = self.engine.search("lamport byzantine equivocate")
        self.assertEqual(len(epub_hits), 1)
        self.assertEqual(epub_hits[0]["path"], str(epub_path))

    def test_2_image_metadata_and_pluggable_ocr(self):
        """Verifies PNG metadata chunks, resolution tags, and OCR text indexing."""
        png_path = self.root / "cluster_screenshot.png"
        self._create_sample_png(png_path)

        # Register simulated OCR backend
        register_ocr_backend(
            lambda p: "ERROR 503 Envoy upstream connect error or disconnect reset before headers"
        )

        process_files_parallel([str(png_path)], engine=self.engine)

        # Search by PNG embedded Title + OCR error message
        hits = self.engine.search("kubernetes envoy 503 upstream")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], str(png_path))
        self.assertIn("Envoy", hits[0]["snippet"])

        # Search by image resolution
        res_hits = self.engine.search("1280x720")
        self.assertEqual(len(res_hits), 1)
        self.assertEqual(res_hits[0]["path"], str(png_path))

    def test_3_audio_id3_wav_and_timestamped_asr(self):
        """Verifies MP3 ID3v2 binary tags, WAV header, and [MM:SS] timestamped ASR."""
        mp3_path = self.root / "symposium_keynote.mp3"
        wav_path = self.root / "board_meeting.wav"

        self._create_sample_mp3_with_id3v2(mp3_path)
        self._create_sample_wav(wav_path)

        # Register simulated Whisper ASR backend for WAV file
        register_asr_backend(
            lambda p: (
                "[00:15] Welcome everyone to the third quarter board meeting.\n"
                "[04:42] We approved the acquisition of the semiconductor foundry in Dresden."
            )
            if p.endswith(".wav")
            else ""
        )

        process_files_parallel([str(mp3_path), str(wav_path)], engine=self.engine)

        # 1. Search MP3 by ID3v2 Artist & Title
        mp3_hits = self.engine.search("carver mead neuromorphic")
        self.assertEqual(len(mp3_hits), 1)
        self.assertEqual(mp3_hits[0]["path"], str(mp3_path))

        # 2. Search WAV by spoken phrase at 04:42 and verify timestamp is in snippet
        wav_hits = self.engine.search("semiconductor foundry dresden")
        self.assertEqual(len(wav_hits), 1)
        self.assertEqual(wav_hits[0]["path"], str(wav_path))
        self.assertIn("[04:42]", wav_hits[0]["snippet"])

    def test_4_video_mp4_atoms_and_sidecar_srt_timestamps(self):
        """Verifies MP4 metadata atoms and sidecar .srt subtitle [MM:SS] extraction."""
        mp4_path = self.root / "rover_test.mp4"
        srt_path = self.root / "rover_test.en.srt"
        self._create_sample_mp4_with_srt(mp4_path, srt_path)

        process_files_parallel([str(mp4_path)], engine=self.engine)

        title_hits = self.engine.search("autonomous robotics")
        self.assertEqual([hit["path"] for hit in title_hits], [str(mp4_path)])

        # Search for spoken subtitle line at 02:18
        hits = self.engine.search("obstacle avoidance reinforcement learning")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], str(mp4_path))
        self.assertIn("[02:18]", hits[0]["snippet"])

    def test_5_cpp_semantic_category_filters(self):
        """Verifies C++20 `type:image`, `type:audio`, `type:video`, `type:sheet`, `type:slide` filters."""
        xlsx_path = self.root / "metrics.xlsx"
        pptx_path = self.root / "pitch.pptx"
        png_path = self.root / "diagram.png"
        mp3_path = self.root / "podcast.mp3"
        mp4_path = self.root / "demo.mp4"
        srt_path = self.root / "demo.srt"

        self._create_sample_xlsx(xlsx_path)
        self._create_sample_pptx(pptx_path)
        self._create_sample_png(png_path)
        self._create_sample_mp3_with_id3v2(mp3_path)
        self._create_sample_mp4_with_srt(mp4_path, srt_path)

        process_files_parallel(
            [
                str(xlsx_path),
                str(pptx_path),
                str(png_path),
                str(mp3_path),
                str(mp4_path),
            ],
            engine=self.engine,
        )

        # Filter-only category queries
        img_hits = self.engine.search("type:image")
        self.assertEqual([h["path"] for h in img_hits], [str(png_path)])

        audio_hits = self.engine.search("type:audio")
        self.assertEqual([h["path"] for h in audio_hits], [str(mp3_path)])

        video_hits = self.engine.search("type:video")
        self.assertEqual([h["path"] for h in video_hits], [str(mp4_path)])

        sheet_hits = self.engine.search("type:sheet")
        self.assertEqual([h["path"] for h in sheet_hits], [str(xlsx_path)])

        slide_hits = self.engine.search("type:slide")
        self.assertEqual([h["path"] for h in slide_hits], [str(pptx_path)])


class TestPdfExtraction(unittest.TestCase):
    """PDF text, damaged PDFs, many threads at once, and exiting while a PDF is being read."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        # Tests the PDF library alone, without the pdftotext and OCR fallbacks.
        no_tools = mock.patch("smartlex.core.text_extraction.shutil.which", return_value=None)
        no_tools.start()
        self.addCleanup(no_tools.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_1_pages_hyphens_and_unusual_names(self):
        path = self.root / "résumé 日本.pdf"
        write_pdf(path, [["Quarterly budget review", "second line"], [], ["infor-", "mation retrieval"], [r"alpha\004beta"]])

        # A blank page gets no marker, a word broken at a line end keeps its hyphen,
        # and control characters become spaces.
        self.assertEqual(
            extract_text_pdf(str(path)),
            "[Page 1] Quarterly budget review\nsecond line\n"
            "[Page 3] infor-mation retrieval\n[Page 4] alpha beta",
        )

        engine = SmartLexEngine(index_file=str(self.root / "pdf.slex"), catalog_file=str(self.root / "pdf.db"))
        process_files_parallel([str(path)], engine=engine)
        self.assertEqual([hit["path"] for hit in engine.search("quarterly budget")], [str(path)])
        self.assertEqual([hit["path"] for hit in engine.search("retrieval")], [str(path)])

    def test_2_damaged_pdfs_give_no_text(self):
        good = self.root / "good.pdf"
        write_pdf(good, [["some text"]])
        (self.root / "empty.pdf").write_bytes(b"")
        (self.root / "noise.pdf").write_bytes(bytes(range(256)) * 20)
        (self.root / "picture.pdf").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(100))
        (self.root / "cut_off.pdf").write_bytes(good.read_bytes()[:200])
        write_pdf(self.root / "no_pages.pdf", [])
        (self.root / "folder.pdf").mkdir()

        names = ["empty.pdf", "noise.pdf", "picture.pdf", "cut_off.pdf", "no_pages.pdf", "folder.pdf", "missing.pdf"]
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(extract_text_pdf(str(self.root / name)), "")

    def test_3_a_page_that_fails_keeps_the_other_pages(self):
        path = self.root / "three_pages.pdf"
        write_pdf(path, [["first page"], ["second page"], ["third page"]])
        read_page = text_extraction._read_pdf_page

        def fail_on_second_page(pdf, index):
            if index == 1:
                raise RuntimeError("damaged page")
            return read_page(pdf, index)

        with mock.patch.object(text_extraction, "_read_pdf_page", fail_on_second_page):
            self.assertEqual(extract_text_pdf(str(path)), "[Page 1] first page\n[Page 3] third page")

    def test_4_many_threads_read_pdfs_at_once(self):
        paths = []
        for number in range(12):
            path = self.root / f"report_{number}.pdf"
            write_pdf(path, [[f"report number {number}"], ["last page"]])
            paths.append(str(path))

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(extract_text_pdf, paths * 10))

        expected = [f"[Page 1] report number {number}\n[Page 2] last page" for number in range(12)]
        self.assertEqual(results, expected * 10)

    def test_5_exiting_while_a_pdf_is_being_read_does_not_crash(self):
        path = self.root / "long.pdf"
        write_pdf(path, [[f"line {line} of page {page}" for line in range(40)] for page in range(200)])
        script = textwrap.dedent(
            """
            import sys, threading, time
            from smartlex.core.text_extraction import extract_text_pdf

            def read_forever():
                while True:
                    extract_text_pdf(sys.argv[1])

            threading.Thread(target=read_forever, daemon=True).start()
            time.sleep(float(sys.argv[2]))
            """
        )
        env = dict(os.environ, PYTHONPATH=str(Path(smartlex.__file__).parents[1]))

        def exit_while_reading(delay):
            command = [sys.executable, "-c", script, str(path), delay]
            return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)

        # Without the exit wait, a third to a half of these runs crash.
        delays = [f"{0.1 + 0.05 * step:.2f}" for step in range(12)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            runs = list(pool.map(exit_while_reading, delays))
        for delay, run in zip(delays, runs):
            with self.subTest(delay=delay):
                self.assertEqual(run.returncode, 0, run.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()


A_NAMESPACE = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
P_NAMESPACE = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
R_NAMESPACE = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
W_NAMESPACE = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def office_links(*links) -> str:
    """The links file of a part of an Office file, from (id, kind, target) triples."""
    items = "".join(
        f'<Relationship Id="{link_id}" Target="{target}" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{kind}"/>'
        for link_id, kind, target in links
    )
    return f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{items}</Relationships>'


def slide_part(*paragraphs, root="sld") -> str:
    """A slide or notes page; each paragraph is a list of runs, and "#" stands for the slide number."""
    body = "".join(
        "<a:p>"
        + "".join(
            '<a:fld id="{1}" type="slidenum"><a:t>1</a:t></a:fld>' if run == "#" else f"<a:r><a:t>{run}</a:t></a:r>"
            for run in runs
        )
        + "</a:p>"
        for runs in paragraphs
    )
    return f"<p:{root} {A_NAMESPACE} {P_NAMESPACE}><p:cSld><p:spTree><p:sp><p:txBody>{body}</p:txBody></p:sp></p:spTree></p:cSld></p:{root}>"


def sheet_part(*texts) -> str:
    rows = "".join(f'<row><c t="inlineStr"><is><t>{text}</t></is></c></row>' for text in texts)
    return f"<worksheet><sheetData>{rows}</sheetData></worksheet>"


class TestDocumentWords(unittest.TestCase):
    """Words are read as the document shows them, at the slide, sheet or chapter they are on."""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)

    def archive(self, name: str, parts: dict) -> str:
        path = self.root / name
        with zipfile.ZipFile(path, "w") as archive:
            for part, content in parts.items():
                archive.writestr(part, content)
        return str(path)

    def text_of(self, path) -> str:
        return text_extraction.extract_text_from_file(str(path))

    def test_word_file_keeps_words_apart_at_tabs_and_reads_endnotes_but_not_templates(self):
        body = (
            f"<w:document {W_NAMESPACE}><w:body><w:p><w:pPr><w:tabs><w:tab w:val=\"left\"/></w:tabs></w:pPr>"
            "<w:r><w:t>Name</w:t><w:tab/><w:t>Value</w:t></w:r><w:r><w:t xml:space=\"preserve\"> Smart</w:t></w:r><w:r><w:t>Lex e</w:t>"
            "<w:noBreakHyphen/><w:t>mail</w:t></w:r></w:p></w:body></w:document>"
        )
        endnotes = f"<w:endnotes {W_NAMESPACE}><w:endnote><w:p><w:r><w:t>harbour survey</w:t></w:r></w:p></w:endnote></w:endnotes>"
        template = f"<w:document {W_NAMESPACE}><w:body><w:p><w:r><w:t>Click to enter text</w:t></w:r></w:p></w:body></w:document>"
        path = self.archive(
            "form.docx",
            {"word/document.xml": body, "word/endnotes.xml": endnotes, "word/glossary/document.xml": template},
        )
        self.assertEqual(
            tokenize_keywords(self.text_of(path)), tokenize_keywords("Name Value SmartLex e-mail harbour survey")
        )

    def test_slide_words_split_by_a_change_of_style_stay_whole(self):
        path = self.archive("deck.pptx", {"ppt/slides/slide1.xml": slide_part(["Smart", "Lex", " finds"], ["H", "2", "O"])})
        self.assertEqual(self.text_of(path), "[Slide 1] SmartLex finds H2O")

    def test_slides_and_their_notes_follow_the_links_of_the_presentation(self):
        presentation = (
            f"<p:presentation {P_NAMESPACE} {R_NAMESPACE}><p:sldIdLst>"
            '<p:sldId id="256" r:id="rId3"/><p:sldId id="257" r:id="rId2"/></p:sldIdLst></p:presentation>'
        )
        path = self.archive(
            "moved.pptx",
            {
                "ppt/presentation.xml": presentation,
                "ppt/_rels/presentation.xml.rels": office_links(
                    ("rId2", "slide", "slides/slide1.xml"), ("rId3", "slide", "/ppt/slides/slide2.xml")
                ),
                "ppt/slides/slide1.xml": slide_part(["shown second"]),
                "ppt/slides/slide2.xml": slide_part(["shown first"]),
                "ppt/slides/_rels/slide1.xml.rels": office_links(("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml")),
                "ppt/slides/_rels/slide2.xml.rels": office_links(("rId1", "notesSlide", "../notesSlides/notesSlide1.xml")),
                "ppt/notesSlides/notesSlide1.xml": slide_part(["notes of the first"], ["#"], root="notes"),
            },
        )
        self.assertEqual(self.text_of(path), "[Slide 1] shown first notes of the first\n[Slide 2] shown second")

    def test_a_damaged_slide_keeps_the_other_slides(self):
        path = self.archive(
            "damaged.pptx", {"ppt/slides/slide1.xml": "<p:sld><a:p>", "ppt/slides/slide2.xml": slide_part(["still here"])}
        )
        self.assertEqual(self.text_of(path), "[Slide 2] still here")

    def test_sheet_names_follow_the_links_of_the_workbook_and_a_damaged_sheet_keeps_the_others(self):
        workbook = (
            f'<workbook {R_NAMESPACE}><sheets><sheet name="Chart" r:id="rId1"/><sheet name="Data" r:id="rId2"/>'
            '<sheet name="Notes" r:id="rId3"/><sheet name="More" r:id="rId4"/></sheets></workbook>'
        )
        path = self.archive(
            "book.xlsx",
            {
                "xl/workbook.xml": workbook,
                "xl/_rels/workbook.xml.rels": office_links(
                    ("rId1", "chartsheet", "chartsheets/sheet1.xml"),
                    ("rId2", "worksheet", "worksheets/sheet1.xml"),
                    ("rId3", "worksheet", "/xl/worksheets/sheet2.xml"),
                    ("rId4", "worksheet", "worksheets/sheet3.xml"),
                ),
                "xl/chartsheets/sheet1.xml": "<chartsheet/>",
                "xl/worksheets/sheet1.xml": sheet_part("revenue"),
                "xl/worksheets/sheet2.xml": sheet_part("kept", "cut off")[:-30],
                "xl/worksheets/sheet3.xml": sheet_part("later"),
            },
        )
        self.assertEqual(self.text_of(path), "[Sheet: Data] revenue\n\n[Sheet: Notes] kept\n\n[Sheet: More] later")

    def test_open_document_words_stay_whole_and_program_details_are_left_out(self):
        meta = (
            '<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<office:meta><meta:generator>LibreOffice/24.2$Linux_X86_64 LibreOffice_project/420$Build-2</meta:generator>"
            "<dc:title>Harbour plan</dc:title><dc:date>2024-05-01T10:00:00</dc:date><dc:language>en-US</dc:language>"
            "<meta:keyword>ferry</meta:keyword></office:meta></office:document-meta>"
        )
        content = (
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"><office:body><office:text>'
            "<text:p>Smart<text:span>Lex</text:span> is H<text:span>2</text:span>O<text:tab/>tabbed"
            "<text:line-break/>broken<text:s/>spaced</text:p><text:p>next</text:p></office:text></office:body>"
            "</office:document-content>"
        )
        path = self.archive("plan.odt", {"meta.xml": meta, "content.xml": content})
        self.assertEqual(self.text_of(path), "Harbour plan ferry SmartLex is H2O tabbed broken spaced next")

    def test_web_page_words_split_by_a_change_of_style_stay_whole(self):
        page = self.root / "page.htm"
        page.write_text(
            '<h1>Title</h1><p><SPAN class="drop">O</SPAN>nce H<sub>2</sub>O on the 1<sup>st</sup><br>next</p>'
            '<p>a cited word<a href="#n1"><sup>1</sup></a></p><nav><a href="/">Home</a><a href="/a">About</a></nav>',
            encoding="utf-8",
        )
        self.assertEqual(self.text_of(page), "Title Once H2O on the 1st next a cited word 1 Home About")

    def test_unclosed_style_tags_are_read_quickly(self):
        page = self.root / "page.html"
        page.write_text("<span " * 100_000 + "<b" * 100_000 + "<p>apple</p>", encoding="utf-8")
        started = time.perf_counter()
        self.assertTrue(self.text_of(page).endswith("apple"))
        self.assertLess(time.perf_counter() - started, 5)

    def test_book_chapters_are_found_by_links_with_spaces_and_read_in_order(self):
        package = (
            '<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Sea Stories</dc:title></metadata><manifest><item id="a" href="Text/part%20one.xhtml"/>'
            '<item id="b" href="../Shared/part two.xhtml"/></manifest>'
            '<spine><itemref idref="a"/><itemref idref="b"/></spine></package>'
        )
        path = self.archive(
            "book.epub",
            {
                "OPS/Shared/part two.xhtml": "<p>the end</p>",
                "OPS/content/package.opf": package,
                "OPS/content/Text/part one.xhtml": "<p><b>O</b>nce upon a time</p>",
            },
        )
        self.assertEqual(self.text_of(path), "Sea Stories\n\n[Chapter 1] Once upon a time\n\n[Chapter 2] the end")

    def test_book_with_a_damaged_package_file_is_still_read(self):
        path = self.archive("damaged.epub", {"content.opf": "<package><manifest", "chapter.xhtml": "<p>kept words</p>"})
        self.assertEqual(self.text_of(path), "[Chapter 1] kept words")
