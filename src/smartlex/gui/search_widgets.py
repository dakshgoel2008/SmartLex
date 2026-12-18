"""Search page widgets: search box, filter pills, result cards and the result list."""

from typing import Any, Callable, Dict, List, Optional

from PyQt5.QtCore import QEvent, QSize, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from smartlex.core.text_extraction import has_line_timestamps
from smartlex.gui.icons import CATEGORY_ICONS
from smartlex.gui.result_formatting import (
    FILTER_CATEGORIES,
    clean_snippet,
    describe_file,
    find_playback_start,
    format_clock,
    get_file_category,
    has_places,
    short_folder,
    split_place,
)
from smartlex.gui.theme import current_theme
from smartlex.gui.widgets import ElidedLabel, FileTile, IconButton, IconLabel, make_label, make_snippet_label, set_style_flag


class SearchBox(QFrame):
    """The search field with its icon and a clear button that appears once something is typed."""

    clear_clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SearchBox")

        self.input = QLineEdit()
        self.input.setPlaceholderText("A word, a phrase, or something someone said")
        self.input.setAccessibleName("Search")
        self.input.installEventFilter(self)
        self.setFocusProxy(self.input)

        self.clear_button = IconButton("x", style="Plain", color_role="muted")
        self.clear_button.setFixedSize(40, 40)
        self.clear_button.setFocusPolicy(Qt.NoFocus)
        self.clear_button.setToolTip("Clear (Esc)")
        self.clear_button.setAccessibleName("Clear search")
        self.clear_button.hide()
        self.clear_button.clicked.connect(self.clear_clicked)
        self.input.textChanged.connect(lambda text: self.clear_button.setVisible(bool(text)))

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 0, 4, 0)
        layout.setSpacing(12)
        layout.addWidget(IconLabel("search", 22, "accent"))
        layout.addWidget(self.input, stretch=1)
        layout.addWidget(self.clear_button)

    def sizeHint(self):
        """The width used on the home page; above the results the box fills its row."""
        return QSize(820, super().sizeHint().height())

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.FocusIn, QEvent.FocusOut):
            set_style_flag(self, "focused", event.type() == QEvent.FocusIn)
        return super().eventFilter(watched, event)

    def mousePressEvent(self, _event):
        self.input.setFocus()


class FilterPillBar(QWidget):
    """Exclusive category toggle buttons; emits category_changed(key), "" meaning All."""

    category_changed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._button_group = QButtonGroup(self)
        self._button_group.setExclusive(True)
        self._buttons_by_key: Dict[str, IconButton] = {}

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        for category in FILTER_CATEGORIES:
            icon = CATEGORY_ICONS[category.key] if category.key else "all"
            button = IconButton(icon, category.label, style="FilterPill")
            button.setCheckable(True)
            button.setFocusPolicy(Qt.NoFocus)  # keep keyboard focus in the search box
            button.setProperty("category_key", category.key)

            self._button_group.addButton(button)
            self._buttons_by_key[category.key] = button
            layout.addWidget(button)

        self._buttons_by_key[""].setChecked(True)
        self._button_group.buttonClicked.connect(self._on_button_clicked)

    def current_category(self) -> str:
        """Returns the selected category key ("" for All)."""
        return self._button_group.checkedButton().property("category_key")

    def reset(self) -> None:
        """Selects the "All" pill without emitting `category_changed`."""
        self._buttons_by_key[""].setChecked(True)

    def _on_button_clicked(self, button: IconButton) -> None:
        self.category_changed.emit(button.property("category_key"))


class PlaceChip(QLabel):
    """A small coloured label with the time or page a snippet comes from."""

    def __init__(self, text: str, category: str, parent=None):
        super().__init__(text, parent)
        background, foreground = current_theme().tiles[category]
        self.setStyleSheet(
            f"background: {background}; color: {foreground}; border-radius: 6px; "
            "padding: 0 8px; font-size: 13px; font-weight: 600;"
        )
        self.setFixedHeight(21)  # one line of snippet text


class ResultCard(QFrame):
    """One search result: file name, folder, date and highlighted snippet."""

    def __init__(self, result: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.setObjectName("ResultCard")
        path = result["path"]
        category = get_file_category(path)
        details = describe_file(path)
        self.setToolTip(path)

        # File names and folders are shown as PLAIN text so a file called
        # "<b>x</b>.txt" is displayed literally instead of being rendered.
        title_row = QHBoxLayout()
        title_row.setSpacing(16)
        title_row.addWidget(ElidedLabel(details.name, "CardTitle", Qt.ElideMiddle), stretch=1)
        date = details.modified_text.split(",")[0] if details.exists else "File no longer exists"
        title_row.addWidget(make_label(date, "CardDate"))

        location = short_folder(details.folder)
        if details.size_text:
            location += f"  ·  {details.size_text}"

        text_column = QVBoxLayout()
        text_column.setSpacing(2)
        text_column.addLayout(title_row)
        text_column.addWidget(ElidedLabel(location, "CardPath", Qt.ElideMiddle))
        snippet_row = self._build_snippet_row(result, category)
        if snippet_row is not None:
            text_column.addSpacing(4)
            text_column.addLayout(snippet_row)
        text_column.addStretch()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(14)
        layout.addWidget(FileTile(category), alignment=Qt.AlignTop)
        layout.addLayout(text_column, stretch=1)

    @staticmethod
    def _build_snippet_row(result: Dict[str, Any], category: str) -> Optional[QHBoxLayout]:
        matched_words = result.get("matched_words", [])
        place, snippet = "", result.get("snippet", "")
        if has_places(category):
            place, snippet = split_place(snippet)
        has_timestamps = has_line_timestamps(result["path"])
        if has_timestamps:
            start = find_playback_start(snippet, matched_words)
            place = format_clock(start) if start is not None else ""
        snippet = clean_snippet(snippet, has_timestamps)
        if not snippet:
            return None

        row = QHBoxLayout()
        row.setSpacing(10)
        if place:
            row.addWidget(PlaceChip(place, category), alignment=Qt.AlignTop)
        row.addWidget(make_snippet_label(snippet, matched_words), stretch=1)
        return row


class ResultListWidget(QListWidget):
    """Result cards, built in portions as the user scrolls so that typing stays fast."""

    CARDS_PER_PORTION = 12
    ITEM_BORDER = 1  # border of QListWidget::item in the stylesheet

    open_item_requested = pyqtSignal(QListWidgetItem)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.results: List[Dict[str, Any]] = []
        self._snippet_for: Callable[[Dict[str, Any]], str] = lambda _result: ""
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.setSelectionMode(QListWidget.SingleSelection)
        self.setSpacing(2)
        self.verticalScrollBar().setSingleStep(24)
        # Queued, because adding cards changes the range itself. rangeChanged covers tall windows.
        self.verticalScrollBar().valueChanged.connect(self._add_cards_near_the_end, Qt.QueuedConnection)
        self.verticalScrollBar().rangeChanged.connect(self._add_cards_near_the_end, Qt.QueuedConnection)

    def show_results(
        self,
        results: List[Dict[str, Any]],
        snippet_for: Callable[[Dict[str, Any]], str],
        card_count: int = 0,
    ) -> None:
        """Replaces the list, building at least `card_count` cards. Only those need a snippet."""
        self.clear()
        self.results = results
        self._snippet_for = snippet_for
        self._add_cards(card_count)

    def clear(self) -> None:
        self.results = []
        super().clear()

    def row_of(self, file_path: str) -> int:
        """Returns the row of a file's card, or -1."""
        for row in range(self.count()):
            if self.item(row).data(Qt.UserRole) == file_path:
                return row
        return -1

    def selected_result(self) -> Optional[Dict[str, Any]]:
        row = self.currentRow()
        return self.results[row] if 0 <= row < len(self.results) else None

    def selected_file_path(self) -> Optional[str]:
        result = self.selected_result()
        return result["path"] if result else None

    def _add_cards(self, card_count: int = 0) -> None:
        end = max(card_count, self.count() + self.CARDS_PER_PORTION)
        for result in self.results[self.count() : end]:
            result["snippet"] = self._snippet_for(result)
            item = QListWidgetItem(self)
            item.setData(Qt.UserRole, result["path"])
            self.setItemWidget(item, ResultCard(result, self.viewport()))
            self._update_item_height(item)

    def _add_cards_near_the_end(self) -> None:
        scroll_bar = self.verticalScrollBar()
        if 0 < self.count() < len(self.results) and scroll_bar.value() >= scroll_bar.maximum() - self.height():
            self._add_cards()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            current = self.currentItem()
            if current is not None:
                event.accept()
                self.open_item_requested.emit(current)
                return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        for row in range(self.count()):
            self._update_item_height(self.item(row))

    def _update_item_height(self, item: QListWidgetItem) -> None:
        card = self.itemWidget(item)
        if card is None:
            return
        # Ensure stylesheet font sizes are applied before measuring height
        card.ensurePolished()
        for child in card.findChildren(QWidget):
            child.ensurePolished()
        card.layout().activate()

        # Always reserve room for the vertical scrollbar so a row never ends up
        # one line too short when the scrollbar appears after results load.
        margins = 2 * (self.spacing() + self.ITEM_BORDER) + self.verticalScrollBar().sizeHint().width()
        card_width = max(1, self.viewport().width() - margins)
        card_height = max(card.heightForWidth(card_width), card.minimumSizeHint().height())
        item.setSizeHint(QSize(card_width, card_height + 2 * self.ITEM_BORDER))
