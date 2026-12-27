"""The panel beside the results: what the selected file says around the match, and its actions."""

from typing import Any, Callable, Dict, List, Optional

from PyQt5.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, pyqtSignal
from PyQt5.QtGui import QImage, QImageReader, QPixmap
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from smartlex.core.text_extraction import has_line_timestamps
from smartlex.gui.file_actions import find_media_player
from smartlex.gui.preview_text import Passage, document_passages, transcript_passages
from smartlex.gui.result_formatting import (
    describe_file,
    format_clock,
    get_file_category,
    has_places,
    short_folder,
)
from smartlex.gui.widgets import ElidedLabel, FileTile, IconButton, clear_layout, make_label, make_snippet_label

PICTURE_SIZE = QSize(360, 240)
# Larger images need several gigabytes of memory to open.
MAX_PICTURE_PIXELS = 150_000_000


class _PictureSignals(QObject):
    loaded = pyqtSignal(str, QImage)


class _PictureTask(QRunnable):
    """Reads and shrinks one image away from the UI thread."""

    def __init__(self, path: str, size: QSize, signals: _PictureSignals):
        super().__init__()
        self._path = path
        self._size = size
        self._signals = signals

    def run(self):
        reader = QImageReader(self._path)
        reader.setAutoTransform(True)
        full_size = reader.size()
        if full_size.isValid() and (
            full_size.width() > self._size.width() or full_size.height() > self._size.height()
        ):
            reader.setScaledSize(full_size.scaled(self._size, Qt.KeepAspectRatio))
        too_large = full_size.width() * full_size.height() > MAX_PICTURE_PIXELS
        image = QImage() if too_large else reader.read()
        try:
            self._signals.loaded.emit(self._path, image)
        except RuntimeError:
            pass  # The window was closed meanwhile


class PreviewPanel(QFrame):
    open_requested = pyqtSignal(str)
    play_requested = pyqtSignal(str, int)
    reveal_requested = pyqtSignal(str)
    copy_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Preview")
        self.setMinimumWidth(400)
        self._shown = None
        self._path = ""
        self._main_action: Optional[Callable[[], None]] = None
        self._player: Optional[str] = None
        self._picture: Optional[QLabel] = None
        self._picture_signals = _PictureSignals()
        self._picture_signals.loaded.connect(self._show_picture)

        contents = QWidget()
        contents.setObjectName("ScrollContents")
        self._layout = QVBoxLayout(contents)
        self._layout.setContentsMargins(24, 24, 24, 24)
        self._layout.setSpacing(16)

        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll_area.setFocusPolicy(Qt.NoFocus)
        self._scroll_area.setWidget(contents)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._scroll_area)

    def show_result(self, result: Dict[str, Any], text: str) -> None:
        """Shows one search result; `text` is everything SmartLex read in that file."""
        path = result["path"]
        matched_words = result.get("matched_words", [])
        if self._shown == (path, matched_words, text):
            return
        self._shown = (path, matched_words, text)

        category = get_file_category(path)
        self._path = path
        self._player = find_media_player() if category in ("audio", "video") else None
        self._main_action = None
        self._picture = None
        clear_layout(self._layout)

        is_transcript = has_line_timestamps(path)
        passages = transcript_passages(text, matched_words) if is_transcript else []
        if not passages:
            passages = document_passages(text, matched_words, has_places(category))

        self._layout.addWidget(self._build_heading(path, category))
        self._layout.addWidget(self._build_actions(path, category, passages))
        if category == "image":
            self._add_picture(path)
        if passages:
            self._layout.addWidget(self._build_passages(passages, matched_words, category))
        self._layout.addStretch()
        self._scroll_area.verticalScrollBar().setValue(0)

    @staticmethod
    def _build_heading(path: str, category: str) -> QWidget:
        details = describe_file(path)
        if details.exists:
            about = f"{details.type_name}  ·  {details.size_text}  ·  {details.modified_text}"
        else:
            about = f"{details.type_name}  ·  File no longer exists"

        text_column = QVBoxLayout()
        text_column.setSpacing(2)
        text_column.addWidget(ElidedLabel(details.name, "PreviewTitle", Qt.ElideMiddle))
        text_column.addWidget(ElidedLabel(short_folder(details.folder), "Hint", Qt.ElideMiddle))
        text_column.addWidget(ElidedLabel(about, "Hint"))

        heading = QWidget()
        heading.setToolTip(path)
        row = QHBoxLayout(heading)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(14)
        row.addWidget(FileTile(category, 56), alignment=Qt.AlignTop)
        row.addLayout(text_column, stretch=1)
        return heading

    def _build_actions(self, path: str, category: str, passages: List[Passage]) -> QWidget:
        start = next((p.start_seconds for p in passages if p.is_start), None)
        if start is not None and category in ("audio", "video") and self._player:
            main_button = IconButton("play", f"Play from {format_clock(start)}", "Primary", "on_accent")
            self._main_action = lambda: self.play_requested.emit(path, start)
        else:
            main_button = IconButton("open", "Open", "Primary", "on_accent")
            self._main_action = lambda: self.open_requested.emit(path)
        main_button.clicked.connect(self._main_action)

        reveal_button = IconButton("folder", "Show in folder")
        reveal_button.clicked.connect(lambda: self.reveal_requested.emit(path))
        copy_button = IconButton("copy", style="Square")
        copy_button.setToolTip("Copy the file's path")
        copy_button.setAccessibleName("Copy path")
        copy_button.clicked.connect(lambda: self.copy_requested.emit(path))

        actions = QWidget()
        column = QVBoxLayout(actions)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        for button in (main_button, reveal_button, copy_button):
            row.addWidget(button)
        row.addStretch()
        column.addLayout(row)
        if start is not None and category in ("audio", "video") and not self._player:
            # Default players cannot start at a given second, so "Open" plays from the beginning.
            column.addWidget(make_label(f"To play from {format_clock(start)}, install VLC or mpv.", "Hint", wrap=True))
        return actions

    def _build_passages(self, passages: List[Passage], matched_words: List[str], category: str) -> QWidget:
        if passages[0].start_seconds is not None:
            title = "What was said" if category in ("audio", "video") else "Subtitles"
        elif category == "image":
            title = "Text in this image"
        else:
            title = "In this file"

        section = QWidget()
        column = QVBoxLayout(section)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        column.addWidget(make_label(title, "Heading"))
        column.addSpacing(6)
        place_width = 0
        if any(passage.place for passage in passages):
            widest = max((passage.place for passage in passages), key=len)
            place_width = min(90, 14 + self.fontMetrics().horizontalAdvance(widest))
        for passage in passages:
            column.addWidget(self._build_passage(passage, matched_words, place_width))
        return section

    def _build_passage(self, passage: Passage, matched_words: List[str], place_width: int) -> QFrame:
        frame = QFrame()
        frame.setObjectName("Passage")
        frame.setProperty("match", passage.is_match)
        row = QHBoxLayout(frame)
        # Matched lines have a background, so every line keeps the same inner margin.
        row.setContentsMargins(10, 8, 10, 8)
        row.setSpacing(10)

        if place_width:
            if passage.start_seconds is not None and self._player:
                place = QPushButton(passage.place)
                place.setObjectName("TimeLink")
                place.setCursor(Qt.PointingHandCursor)
                place.setToolTip("Play from here")
                path, start = self._path, passage.start_seconds
                place.clicked.connect(lambda: self.play_requested.emit(path, start))
            else:
                short_place = self.fontMetrics().elidedText(passage.place, Qt.ElideRight, place_width)
                place = make_label(short_place, "PlaceLabel")
                place.setToolTip(passage.place)
            place.setFixedWidth(place_width)
            row.addWidget(place, alignment=Qt.AlignTop)

        text = make_snippet_label(passage.text, matched_words)
        text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(text, stretch=1)
        return frame

    def press_main_button(self, path: str) -> bool:
        """Does what the main button does, such as playing from the matched words, if `path` is shown."""
        if path != self._path or self._main_action is None:
            return False
        self._main_action()
        return True

    def _add_picture(self, path: str) -> None:
        self._picture = QLabel()
        self._picture.setObjectName("Picture")
        self._picture.setAlignment(Qt.AlignCenter)
        self._picture.setFixedHeight(PICTURE_SIZE.height() + 16)
        self._layout.addWidget(self._picture)
        size = PICTURE_SIZE * self.devicePixelRatioF()
        QThreadPool.globalInstance().start(_PictureTask(path, size, self._picture_signals))

    def _show_picture(self, path: str, image: QImage) -> None:
        if self._picture is None or path != self._path:
            return  # Another file was selected meanwhile
        if image.isNull():
            self._picture.hide()
            return
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(self.devicePixelRatioF())
        self._picture.setPixmap(pixmap)
