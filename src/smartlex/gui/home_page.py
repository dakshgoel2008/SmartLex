"""What the window shows before a search: recent searches and a few examples."""

from typing import List

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from smartlex.gui.widgets import RowButton, clear_layout, make_label

CONTENT_WIDTH = 820


class HomePage(QWidget):
    search_requested = pyqtSignal(str)
    clear_recent_requested = pyqtSignal()
    settings_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._recent_rows = QVBoxLayout()
        self._recent_rows.setSpacing(2)
        clear_button = QPushButton("Clear")
        clear_button.setObjectName("TimeLink")
        clear_button.setCursor(Qt.PointingHandCursor)
        clear_button.setToolTip("Forget these searches")
        clear_button.clicked.connect(self.clear_recent_requested)
        self._recent_column = self._build_column("Recent searches", self._recent_rows, clear_button)

        self._example_rows = QVBoxLayout()
        self._example_rows.setSpacing(2)
        examples_column = self._build_column("Try one of these", self._example_rows)

        content = QWidget()
        content.setMaximumWidth(CONTENT_WIDTH)
        columns = QHBoxLayout(content)
        columns.setContentsMargins(0, 24, 0, 24)
        columns.setSpacing(32)
        columns.addWidget(self._recent_column, 1, Qt.AlignTop)
        columns.addWidget(examples_column, 1, Qt.AlignTop)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(24, 0, 24, 0)
        layout.addWidget(content, 1, Qt.AlignTop)

    @staticmethod
    def _build_column(title: str, rows: QVBoxLayout, action: QWidget = None) -> QWidget:
        title_row = QHBoxLayout()
        title_row.setContentsMargins(15, 0, 15, 0)
        section_title = make_label(title, "SectionTitle")
        section_title.setFixedHeight(24)
        title_row.addWidget(section_title, stretch=1)
        if action is not None:
            title_row.addWidget(action)

        column = QWidget()
        layout = QVBoxLayout(column)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addLayout(title_row)
        layout.addLayout(rows)
        return column

    def show_recent(self, searches: List[str]) -> None:
        clear_layout(self._recent_rows)
        for search in searches:
            self._add_search(self._recent_rows, "clock", search)
        self._recent_column.setVisible(bool(searches))

    def show_examples(self, speech_enabled: bool) -> None:
        """The spoken-words example leads to the settings until speech search is turned on."""
        clear_layout(self._example_rows)
        self._add_search(self._example_rows, "doc", '"project deadline"', "Quotes find the exact phrase")
        self._add_search(self._example_rows, "image", "wifi password", "Finds text in screenshots and photos")
        if speech_enabled:
            self._add_search(
                self._example_rows, "audio", "call me tomorrow", "Finds words spoken in recordings and videos"
            )
        else:
            row = RowButton("audio", "Search spoken words", "Turn this on to search recordings and videos")
            row.clicked.connect(self.settings_requested)
            self._example_rows.addWidget(row)

    def _add_search(self, rows: QVBoxLayout, icon: str, search: str, about: str = "") -> None:
        row = RowButton(icon, search, about)
        row.clicked.connect(lambda: self.search_requested.emit(search))
        rows.addWidget(row)
