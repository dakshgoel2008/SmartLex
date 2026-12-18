"""The strip at the bottom: how many files are ready, sync progress and short messages."""

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QProgressBar, QVBoxLayout

from smartlex.gui.result_formatting import describe_progress, parse_indexing_progress
from smartlex.gui.widgets import ElidedLabel, IconButton, IconLabel, make_label, set_style_flag

MESSAGE_MS = 5000


class StatusBar(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("StatusBar")
        self.setFixedHeight(50)
        self._resting = ("check", "success", "")
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.timeout.connect(self._show_resting)

        # Always takes up space, so the window does not jump when a sync starts or ends.
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(3)
        self.progress_bar.setRange(0, 1)

        self._icon = IconLabel("check", 18, "success")
        self.label = ElidedLabel("", "", Qt.ElideMiddle)
        self._hint = make_label("You can search while this runs", "Hint")
        self._hint.setContentsMargins(0, 0, 10, 0)
        self._hint.hide()
        self.sync_button = IconButton("sync", "Check for new files", style="Plain")

        row = QHBoxLayout()
        row.setContentsMargins(24, 3, 14, 3)
        row.setSpacing(10)
        row.addWidget(self._icon)
        row.addWidget(self.label, stretch=1)
        row.addWidget(self._hint)
        row.addWidget(self.sync_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.progress_bar)
        layout.addLayout(row)

    def show_syncing(self) -> None:
        self.sync_button.hide()
        self._hint.show()
        set_style_flag(self.progress_bar, "active", True)
        self.progress_bar.setRange(0, 0)  # "busy" animation until counts arrive
        self._set_resting("sync", "accent", "Looking for new files")

    def show_progress(self, message: str) -> None:
        self._set_resting("sync", "accent", describe_progress(message))
        files_done, files_total = parse_indexing_progress(message) or (0, 0)
        self.progress_bar.setRange(0, files_total)
        self.progress_bar.setValue(files_done)

    def show_ready(self, file_count: int) -> None:
        self.sync_button.show()
        self._hint.hide()
        set_style_flag(self.progress_bar, "active", False)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        noun = "file" if file_count == 1 else "files"
        self._set_resting("check", "success", f"{file_count:,} {noun} ready to search")

    def show_message(self, text: str) -> None:
        """Shows a short confirmation, then returns to the previous text."""
        self._show("check", "success", text)
        self._message_timer.start(MESSAGE_MS)

    def show_problem(self, text: str) -> None:
        """Like show_message, but stays twice as long."""
        self._show("warning", "warning", text)
        self._message_timer.start(2 * MESSAGE_MS)

    def _set_resting(self, icon: str, color_role: str, text: str) -> None:
        self._resting = (icon, color_role, text)
        if not self._message_timer.isActive():
            self._show_resting()

    def _show_resting(self) -> None:
        self._show(*self._resting)

    def _show(self, icon: str, color_role: str, text: str) -> None:
        self._icon.set_icon(icon, color_role)
        self.label.setText(text)
