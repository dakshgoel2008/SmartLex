"""Top of the search page: logo, search box, filters and the settings button."""

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QWidget

from smartlex.gui.icons import logo_pixmap
from smartlex.gui.search_widgets import FilterPillBar, SearchBox
from smartlex.gui.widgets import IconButton, make_label, set_style_flag

COMPACT_SEARCH_HEIGHT = 48
HOME_SEARCH_HEIGHT = 60


class Header(QFrame):
    """Large and centred on the home page, one compact row above search results."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Header")

        logo = QLabel()
        logo.setPixmap(logo_pixmap(36))
        self._brand = QWidget()
        brand_row = QHBoxLayout(self._brand)
        brand_row.setContentsMargins(0, 0, 0, 0)
        brand_row.setSpacing(10)
        brand_row.addWidget(logo)
        brand_row.addWidget(make_label("SmartLex", "BrandName"))

        self._title = make_label("Search inside your files", "HomeTitle")
        self._title.setAlignment(Qt.AlignCenter)
        self._title.setContentsMargins(0, 34, 0, 12)
        self.search_box = SearchBox()
        self.filter_bar = FilterPillBar()
        self.settings_button = IconButton("settings", style="Square")
        self.settings_button.setToolTip("Settings (Ctrl+,)")
        self.settings_button.setAccessibleName("Settings")

        self._grid = QGridLayout(self)
        self._grid.setHorizontalSpacing(20)
        self._grid.setColumnStretch(1, 1)
        # The top row is as tall on both pages, so the logo and settings button never move.
        self._grid.setRowMinimumHeight(0, COMPACT_SEARCH_HEIGHT)
        self._compact = None
        self.set_compact(False)

    def set_compact(self, compact: bool) -> None:
        if compact == self._compact:
            return
        self._compact = compact
        widgets = (self._brand, self._title, self.search_box, self.filter_bar, self.settings_button)
        for widget in widgets:
            self._grid.removeWidget(widget)

        # Moving widgets inside one layout keeps the keyboard focus, so typing is not interrupted.
        self._grid.addWidget(self._brand, 0, 0)
        self._grid.addWidget(self.settings_button, 0, 2)
        if compact:
            self._grid.addWidget(self.search_box, 0, 1)
            self._grid.addWidget(self.filter_bar, 1, 0, 1, 3, Qt.AlignLeft)
            self._grid.setContentsMargins(24, 14, 24, 10)
            self._grid.setVerticalSpacing(10)
        else:
            self._grid.addWidget(self._title, 1, 0, 1, 3)
            self._grid.addWidget(self.search_box, 2, 0, 1, 3, Qt.AlignHCenter)
            self._grid.addWidget(self.filter_bar, 3, 0, 1, 3, Qt.AlignHCenter)
            self._grid.setContentsMargins(24, 14, 24, 0)
            self._grid.setVerticalSpacing(14)

        self._title.setVisible(not compact)
        self.search_box.setFixedHeight(COMPACT_SEARCH_HEIGHT if compact else HOME_SEARCH_HEIGHT)
        set_style_flag(self, "compact", compact)
        for child in (self.search_box, self.search_box.input):
            child.style().unpolish(child)
            child.style().polish(child)
