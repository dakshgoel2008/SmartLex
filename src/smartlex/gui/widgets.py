"""Small reusable widgets: icons, buttons, labels and the word completer."""

from typing import Iterable, List

from PyQt5.QtCore import QEvent, QRectF, QSize, QStringListModel, Qt
from PyQt5.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt5.QtWidgets import (
    QAbstractButton,
    QCompleter,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from smartlex.gui.icons import CATEGORY_ICONS, icon_pixmap
from smartlex.gui.result_formatting import highlight_snippet_html
from smartlex.gui.theme import current_theme


ICON_SIZE = 18
ICON_GAP = 5


class IconLabel(QWidget):
    """An icon in a theme colour, e.g. IconLabel("search", 20, "accent")."""

    def __init__(self, name: str, size: int, color_role: str = "muted", parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._name = name
        self._color_role = color_role

    def set_icon(self, name: str, color_role: str) -> None:
        self._name = name
        self._color_role = color_role
        self.update()

    def paintEvent(self, _event):
        color = current_theme().color(self._color_role)
        QPainter(self).drawPixmap(0, 0, icon_pixmap(self._name, self.width(), color))


class FileTile(QWidget):
    """The coloured square that shows a file's category."""

    def __init__(self, category: str, size: int = 44, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._category = category

    def paintEvent(self, _event):
        background, foreground = current_theme().tiles[self._category]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(self.rect(), 10, 10)
        icon_size = self.width() // 2
        offset = (self.width() - icon_size) // 2
        painter.drawPixmap(offset, offset, icon_pixmap(CATEGORY_ICONS[self._category], icon_size, foreground))


class IconButton(QPushButton):
    """A button whose icon follows the theme, with a second colour while it is checked."""

    def __init__(self, icon: str, text: str = "", style: str = "", color_role: str = "text", parent=None):
        super().__init__(text, parent)
        self._icon = icon
        self._color_role = color_role
        # Qt leaves only 4 px between icon and text, so the icon brings its own gap.
        self.setIconSize(QSize(ICON_SIZE + (ICON_GAP if text else 0), ICON_SIZE))
        self.setCursor(Qt.PointingHandCursor)
        if style:
            self.setObjectName(style)
        self._update_icon()

    def changeEvent(self, event):
        if event.type() == QEvent.StyleChange:
            self._update_icon()
        super().changeEvent(event)

    def _update_icon(self) -> None:
        theme = current_theme()
        icon = QIcon(self._draw_icon(theme.color(self._color_role)))
        icon.addPixmap(self._draw_icon(theme.accent), QIcon.Normal, QIcon.On)
        self.setIcon(icon)

    def _draw_icon(self, color: str) -> QPixmap:
        drawing = icon_pixmap(self._icon, ICON_SIZE, color)
        padded = QPixmap(self.iconSize() * drawing.devicePixelRatio())
        padded.setDevicePixelRatio(drawing.devicePixelRatio())
        padded.fill(Qt.transparent)
        painter = QPainter(padded)
        painter.drawPixmap(0, 0, drawing)
        painter.end()
        return padded


class RowButton(QPushButton):
    """A wide button with an icon, a title, an optional second line and text on the right."""

    def __init__(self, icon: str, title: str, about: str = "", trailing: str = "", style: str = "Row", parent=None):
        super().__init__(parent)
        self.setObjectName(style)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(f"{title}. {about}" if about else title)
        self.icon_label = IconLabel(icon, 20)

        text_column = QVBoxLayout()
        text_column.setSpacing(1)
        text_column.addWidget(make_label(title, "RowTitle"))
        if about:
            text_column.addWidget(make_label(about, "Hint"))

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 14, 8)
        layout.setSpacing(14)
        layout.addWidget(self.icon_label)
        layout.addLayout(text_column, stretch=1)
        if trailing:
            layout.addWidget(make_label(trailing, "Hint"))
        for label in self.findChildren(QLabel):
            label.setAttribute(Qt.WA_TransparentForMouseEvents)

    # QPushButton sizes itself from its own text, which is empty here.
    def sizeHint(self):
        return self.layout().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize()


class ElidedLabel(QLabel):
    """A one-line label that shortens long text with "…" instead of widening its parent."""

    def __init__(self, text: str, object_name: str, elide=Qt.ElideRight, parent=None):
        super().__init__(text, parent)
        self._elide = elide
        self.setObjectName(object_name)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def paintEvent(self, _event):
        painter = QPainter(self)
        text = self.fontMetrics().elidedText(self.text(), self._elide, self.width())
        self.style().drawItemText(
            painter, self.rect(), Qt.AlignLeft | Qt.AlignVCenter, self.palette(), True, text, self.foregroundRole()
        )


class Toggle(QAbstractButton):
    """An on/off switch."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(50, 28)

    def paintEvent(self, _event):
        theme = current_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QColor(theme.ink) if self.hasFocus() else Qt.NoPen)
        painter.setBrush(QColor(theme.accent if self.isChecked() else theme.muted))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 13, 13)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(theme.surface))
        painter.drawEllipse(self.width() - 25 if self.isChecked() else 4, 4, 20, 20)


def make_label(text: str, object_name: str = "", wrap: bool = False) -> QLabel:
    """A label showing `text` literally, so names like "<b>.txt" are safe."""
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(wrap)
    if object_name:
        label.setObjectName(object_name)
    return label


def make_snippet_label(text: str, matched_words: Iterable[str]) -> QLabel:
    """A wrapping label with the matched words marked."""
    # The line height leaves room below the last line; Qt would clip letters like "g" there.
    label = QLabel(f'<div style="line-height: 115%">{highlight_snippet_html(text, matched_words)}</div>')
    label.setObjectName("CardSnippet")
    label.setTextFormat(Qt.RichText)
    label.setWordWrap(True)
    return label


def make_rule() -> QFrame:
    """A thin horizontal line between sections."""
    rule = QFrame()
    rule.setObjectName("Rule")
    rule.setFixedHeight(1)
    return rule


def clear_layout(layout) -> None:
    """Removes and deletes every widget in a layout."""
    while layout.count():
        widget = layout.takeAt(0).widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()


def set_style_flag(widget: QWidget, name: str, value: bool) -> None:
    """Sets a property the stylesheet checks, e.g. [focused="true"], and restyles the widget."""
    widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class CustomCompleter(QCompleter):
    """Completes only the word being typed, so multi-word queries keep their other words."""

    MIN_LETTERS = 2

    def __init__(self, words: List[str], parent=None):
        super().__init__(parent)
        self.words: List[str] = []
        self.setCaseSensitivity(Qt.CaseInsensitive)
        self.setCompletionMode(QCompleter.PopupCompletion)
        self.setMaxVisibleItems(5)
        self.popup().setObjectName("Suggestions")
        self.set_words(words)

    def set_words(self, words: List[str]) -> None:
        unique_words = sorted(set(words))
        if unique_words != self.words:
            self.words = unique_words
            self.setModel(QStringListModel(unique_words, self))

    def pathFromIndex(self, index):
        """Returns the typed text with its last word replaced by the chosen suggestion."""
        suggestion = super().pathFromIndex(index)
        typed = self.widget().text() if self.widget() else ""
        return " ".join(typed.split(" ")[:-1] + [suggestion])

    def splitPath(self, path):
        last_word = path.split(" ")[-1]
        # An empty prefix would suggest every word, so short ones look for one that cannot exist.
        return [last_word if len(last_word) >= self.MIN_LETTERS else "\0"]
