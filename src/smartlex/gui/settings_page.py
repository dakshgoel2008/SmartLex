"""Settings: speech search, its quality and language, and the light or dark look."""

from typing import Dict

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from smartlex.core.config import SPEECH_LANGUAGES, SPEECH_QUALITIES, load_config, save_user_setting
from smartlex.core.media_extractors import is_asr_installed
from smartlex.gui.error_handling import describe_error
from smartlex.gui.theme import APPEARANCES
from smartlex.gui.widgets import IconButton, RowButton, Toggle, make_label, make_rule


class SegmentedControl(QFrame):
    """A few options side by side, one of them selected."""

    chosen = pyqtSignal(str)

    def __init__(self, options: Dict[str, str], selected: str, parent=None):
        super().__init__(parent)
        self.setObjectName("Segments")
        self.buttons: Dict[str, QPushButton] = {}
        group = QButtonGroup(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        for label, value in options.items():
            button = QPushButton(label)
            button.setObjectName("Segment")
            button.setCheckable(True)
            button.setChecked(value == selected)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _checked, value=value: self.chosen.emit(value))
            group.addButton(button)
            layout.addWidget(button)
            self.buttons[value] = button


class QualityButton(RowButton):
    """One speech quality, drawn with a radio mark."""

    def __init__(self, quality, parent=None):
        super().__init__("radio_off", quality.name, quality.about, quality.download_size, "Choice", parent)
        self.setCheckable(True)
        self.toggled.connect(self._update_mark)

    def _update_mark(self, checked: bool) -> None:
        self.icon_label.set_icon("radio_on" if checked else "radio_off", "accent" if checked else "muted")


class SettingsPage(QWidget):
    close_requested = pyqtSignal()
    speech_changed = pyqtSignal()
    appearance_changed = pyqtSignal(str)
    removal_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        cfg = load_config()

        close_button = IconButton("x", style="Square")
        close_button.setToolTip("Close (Esc)")
        close_button.setAccessibleName("Close settings")
        close_button.clicked.connect(self.close_requested)
        title_row = QHBoxLayout()
        title_row.addWidget(make_label("Settings", "PageTitle"), stretch=1)
        title_row.addWidget(close_button)

        self.speech_toggle = Toggle()
        self.speech_toggle.setAccessibleName("Search spoken words")
        self.speech_toggle.setChecked(cfg["ASR_ENABLED"])
        self.speech_toggle.clicked.connect(self._on_speech_toggled)

        quality_column = QVBoxLayout()
        quality_column.setSpacing(8)
        self._quality_group = QButtonGroup(self)
        self.quality_buttons: Dict[str, QualityButton] = {}
        for quality in SPEECH_QUALITIES:
            button = QualityButton(quality)
            button.setChecked(quality.model == cfg["ASR_MODEL"])
            button.clicked.connect(lambda _checked, model=quality.model: self._on_quality_chosen(model))
            self._quality_group.addButton(button)
            quality_column.addWidget(button)
            self.quality_buttons[quality.model] = button

        self.language_control = SegmentedControl(SPEECH_LANGUAGES, cfg["ASR_LANGUAGE"])
        self.language_control.chosen.connect(self._on_language_chosen)
        self.appearance_control = SegmentedControl(APPEARANCES, cfg["APPEARANCE"])
        self.appearance_control.chosen.connect(self._on_appearance_chosen)

        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 24, 24, 24)
        card_layout.setSpacing(20)
        card_layout.addLayout(
            self._build_setting(
                "Search spoken words", "Find what people say in your audio and video files.", self.speech_toggle
            )
        )
        card_layout.addLayout(quality_column)
        card_layout.addWidget(make_rule())
        card_layout.addLayout(
            self._build_setting("Spoken language", "Pick one if automatic gets it wrong.", self.language_control)
        )
        card_layout.addWidget(make_rule())
        card_layout.addLayout(
            self._build_setting("Appearance", "Match your computer or choose a look.", self.appearance_control)
        )

        self.remove_button = QPushButton("Remove\u2026")
        self.remove_button.setCursor(Qt.PointingHandCursor)
        self.remove_button.setAccessibleName("Remove SmartLex data")
        self.remove_button.clicked.connect(lambda: self.removal_requested.emit())
        card_layout.addWidget(make_rule())
        card_layout.addLayout(
            self._build_setting(
                "Remove SmartLex data",
                "Delete the index, settings and speech models. Your own files stay.",
                self.remove_button,
            )
        )

        content = QWidget()
        content.setMaximumWidth(760)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 28, 0, 28)
        content_layout.setSpacing(18)
        content_layout.addLayout(title_row)
        content_layout.addWidget(card)
        privacy_note = make_label("Your files are read on this computer and never uploaded.", "Hint")
        privacy_note.setAlignment(Qt.AlignCenter)
        content_layout.addWidget(privacy_note)

        scroll_contents = QWidget()
        scroll_contents.setObjectName("ScrollContents")
        centered = QHBoxLayout(scroll_contents)
        centered.setContentsMargins(24, 0, 24, 0)
        centered.addWidget(content, 1, Qt.AlignTop)
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setWidget(scroll_contents)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(scroll_area)

    @staticmethod
    def _build_setting(title: str, about: str, control: QWidget) -> QHBoxLayout:
        text_column = QVBoxLayout()
        text_column.setSpacing(2)
        text_column.addWidget(make_label(title, "Heading"))
        text_column.addWidget(make_label(about, "Hint"))
        row = QHBoxLayout()
        row.setSpacing(24)
        row.addLayout(text_column, stretch=1)
        row.addWidget(control, alignment=Qt.AlignVCenter)
        return row

    def _on_speech_toggled(self, enabled: bool) -> None:
        if enabled and not self._confirm_speech_download(load_config()["ASR_MODEL"]):
            self.speech_toggle.setChecked(False)
            return
        if self._save("ASR_ENABLED", enabled):
            self.speech_changed.emit()
        else:
            self.speech_toggle.setChecked(not enabled)

    def _on_quality_chosen(self, model: str) -> None:
        cfg = load_config()
        if model == cfg["ASR_MODEL"]:
            return
        if cfg["ASR_ENABLED"] and not self._confirm_speech_download(model):
            self._select_quality(cfg["ASR_MODEL"])
            return
        if self._save("ASR_MODEL", model):
            self.speech_changed.emit()
        else:
            self._select_quality(cfg["ASR_MODEL"])

    def _select_quality(self, model: str) -> None:
        # A model set by hand in config.json has no button, so then none stays checked.
        self._quality_group.setExclusive(False)
        for button_model, button in self.quality_buttons.items():
            button.setChecked(button_model == model)
        self._quality_group.setExclusive(True)

    def _on_language_chosen(self, language: str) -> None:
        if language != load_config()["ASR_LANGUAGE"] and self._save("ASR_LANGUAGE", language):
            self.speech_changed.emit()

    def _on_appearance_chosen(self, appearance: str) -> None:
        self._save("APPEARANCE", appearance)
        self.appearance_changed.emit(appearance)

    def _save(self, key: str, value) -> bool:
        """Stores a setting. Explains the problem and returns False if that is not possible."""
        try:
            save_user_setting(key, value)
        except OSError as e:
            QMessageBox.warning(self, "The setting was not saved", describe_error(e))
            return False
        return True

    def _confirm_speech_download(self, model: str) -> bool:
        """Explains the one-time download and returns True if the user accepts it."""
        if not is_asr_installed():
            QMessageBox.information(
                self,
                "Speech search is not installed",
                "Searching spoken words needs an extra package. Install it with:\n\n"
                'pipx install --force "smartlex-search[audio]"\n\nThen restart SmartLex.',
            )
            return False
        size = next((quality.download_size for quality in SPEECH_QUALITIES if quality.model == model), "size varies")
        answer = QMessageBox.question(
            self,
            "Search spoken words",
            f"SmartLex will download a speech model ({size}) once, if it is not on this computer yet.\n\n"
            "Your recordings are never uploaded. They are read in the background, "
            "which uses the processor for a while.\n\nContinue?",
        )
        return answer == QMessageBox.Yes
