"""Light and dark colours, and the Qt stylesheet built from them."""

import subprocess
import sys
from dataclasses import dataclass
from string import Template
from typing import Dict, Tuple

from PyQt5.QtWidgets import QApplication

APPEARANCES = {"Automatic": "", "Light": "light", "Dark": "dark"}


@dataclass(frozen=True)
class Theme:
    background: str
    surface: str
    line: str
    ink: str
    text: str
    muted: str
    accent: str
    accent_hover: str
    on_accent: str
    soft: str
    hover: str
    success: str
    warning: str
    # File category -> (tile background, icon colour)
    tiles: Dict[str, Tuple[str, str]]

    def color(self, role: str) -> str:
        """Returns a colour by field name, or by "tile:<category>" for an icon on its tile."""
        if role.startswith("tile:"):
            return self.tiles[role[5:]][1]
        return getattr(self, role)


LIGHT = Theme(
    background="#F4F6F9",
    surface="#FFFFFF",
    line="#DDE2EA",
    ink="#151A22",
    text="#333C49",
    muted="#586373",
    accent="#2353CF",
    accent_hover="#1B43AB",
    on_accent="#FFFFFF",
    soft="#E4ECFD",
    hover="#EAEDF2",
    success="#14683C",
    warning="#94500B",
    tiles={
        "doc": ("#DCE7FD", "#2353CF"),
        "sheet": ("#DDF3E6", "#14683C"),
        "slide": ("#FDE6DA", "#A1401A"),
        "image": ("#FDEBD5", "#94500B"),
        "audio": ("#E6DEFA", "#5B35B5"),
        "video": ("#FBE3E8", "#A82546"),
        "code": ("#D9F0F2", "#0F626B"),
        "": ("#E3E7ED", "#586373"),
    },
)

DARK = Theme(
    background="#11141A",
    surface="#1A1F28",
    line="#303744",
    ink="#F0F2F6",
    text="#CDD3DD",
    muted="#A0AABA",
    accent="#8AADFF",
    accent_hover="#A9C3FF",
    on_accent="#0F1420",
    soft="#232D45",
    hover="#252B36",
    success="#86DBA9",
    warning="#F5BD7C",
    tiles={
        "doc": ("#22304F", "#9DBBFF"),
        "sheet": ("#1B3A2A", "#86DBA9"),
        "slide": ("#472A1D", "#FFB08C"),
        "image": ("#44301A", "#F5BD7C"),
        "audio": ("#383058", "#C3AEFF"),
        "video": ("#48242F", "#FF9FB4"),
        "code": ("#173A3F", "#7FD6DF"),
        "": ("#2A303B", "#A0AABA"),
    },
)

_current = LIGHT


def current_theme() -> Theme:
    return _current


def apply_theme(appearance: str) -> None:
    """Restyles the whole app; `appearance` is one of the APPEARANCES values."""
    global _current
    dark = appearance == "dark" or (not appearance and system_prefers_dark())
    _current = DARK if dark else LIGHT
    QApplication.instance().setStyleSheet(build_stylesheet(_current))


def system_prefers_dark() -> bool:
    """Reads the system setting directly, because Qt 5 only follows it on macOS."""
    try:
        if sys.platform == "win32":
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
        if sys.platform == "darwin":
            command = ["defaults", "read", "-g", "AppleInterfaceStyle"]
        else:
            command = ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"]
        answer = subprocess.run(command, capture_output=True, text=True, timeout=1)
        return "dark" in answer.stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False


# macOS picks its own system font, so no family is set there.
_FONT_FAMILIES = {
    "win32": "font-family: 'Segoe UI';",
    "darwin": "",
}
_LINUX_FONT = "font-family: 'Inter', 'Noto Sans', 'Ubuntu', 'DejaVu Sans';"

_STYLESHEET = Template(
    """
* { $font font-size: 15px; color: $text; outline: none; }
QWidget#Window, QDialog, QMessageBox { background: $background; }
QToolTip { background: $surface; color: $ink; border: 1px solid $line; padding: 4px 8px; font-size: 13px; }

QLabel#HomeTitle { font-size: 36px; font-weight: 700; color: $ink; }
QLabel#BrandName { font-size: 18px; font-weight: 700; color: $ink; }
QLabel#PageTitle { font-size: 28px; font-weight: 700; color: $ink; }
QLabel#SectionTitle { font-size: 14px; font-weight: 600; color: $muted; }
QLabel#Heading { font-size: 16px; font-weight: 600; color: $ink; }
QLabel#Hint { font-size: 13px; color: $muted; }

QFrame#Header[compact="true"] { background: $surface; border-bottom: 1px solid $line; }

QFrame#SearchBox { background: $surface; border: 2px solid $line; border-radius: 14px; }
QFrame#SearchBox[focused="true"] { border-color: $accent; }
QFrame#Header[compact="true"] QFrame#SearchBox { background: $background; border-radius: 12px; }
QFrame#SearchBox QLineEdit {
    background: transparent; border: none; color: $ink; font-size: 18px;
    selection-background-color: $accent; selection-color: $on_accent;
}

QPushButton { background: $surface; color: $ink; border: 1px solid $line; border-radius: 10px;
    padding: 0 16px; min-height: 40px; font-size: 14px; font-weight: 600; }
QPushButton:hover { background: $hover; }
QPushButton:focus { border-color: $accent; }
QPushButton#Primary { background: $accent; color: $on_accent; border-color: $accent; }
QPushButton#Primary:hover { background: $accent_hover; border-color: $accent_hover; }
QPushButton#Primary:focus { border-color: $ink; }
QPushButton#Square { padding: 0; min-width: 40px; max-width: 40px; }
QPushButton#Plain { background: transparent; border-color: transparent; padding: 0 10px; color: $text; }
QPushButton#Plain:hover { background: $hover; }
QPushButton#Plain:focus { border-color: $accent; }

QPushButton#FilterPill { background: transparent; color: $text; border: 1px solid transparent; padding: 0 12px; }
QPushButton#FilterPill:hover { background: $hover; }
QPushButton#FilterPill:checked { background: $soft; color: $accent; border-color: $accent; }

QPushButton#Row { background: transparent; border: 1px solid transparent; text-align: left; padding: 0; }
QPushButton#Row:hover { background: $hover; }
QPushButton#Row:focus { border-color: $accent; }
QPushButton#Choice { background: $surface; border: 1px solid $line; border-radius: 12px; padding: 0;
    min-height: 58px; }
QPushButton#Choice:hover { background: $hover; }
QPushButton#Choice:checked { background: $soft; border-color: $accent; }
QPushButton#Choice:focus { border-color: $accent; }
QPushButton#Row QLabel#RowTitle { font-weight: 500; color: $ink; }
QPushButton#Choice QLabel#RowTitle { font-weight: 600; color: $ink; }

QFrame#Segments { background: $background; border: 1px solid $line; border-radius: 12px; }
QPushButton#Segment { background: transparent; border: 1px solid transparent; color: $muted;
    border-radius: 8px; min-height: 36px; }
QPushButton#Segment:hover { color: $ink; }
QPushButton#Segment:checked { background: $surface; border-color: $line; color: $ink; }
QPushButton#Segment:focus { border-color: $accent; }

QFrame#Card { background: $surface; border: 1px solid $line; border-radius: 16px; }
QFrame#Rule { background: $line; border: none; }

QListWidget { background: transparent; border: none; }
QListWidget::item { border: 1px solid transparent; border-radius: 12px; }
QListWidget::item:hover { background: $hover; }
QListWidget::item:selected { background: $soft; border-color: $accent; }
QLabel#CardTitle { font-size: 16px; font-weight: 600; color: $ink; }
QLabel#CardPath, QLabel#CardDate { font-size: 13px; color: $muted; }
QLabel#EmptyTitle { font-size: 20px; font-weight: 600; color: $ink; }

QFrame#Preview { background: $surface; border: none; border-left: 1px solid $line; }
QLabel#PreviewTitle { font-size: 18px; font-weight: 600; color: $ink; }
QFrame#Passage { border-radius: 8px; }
QFrame#Passage[match="true"] { background: $soft; }
QPushButton#TimeLink { background: transparent; border: none; border-radius: 4px; padding: 0; min-height: 22px;
    color: $accent; font-size: 13px; font-weight: 600; text-align: left; }
QPushButton#TimeLink:hover, QPushButton#TimeLink:focus { text-decoration: underline; }
QLabel#PlaceLabel { font-size: 13px; font-weight: 600; color: $muted; }
QLabel#Picture { background: $background; border: 1px solid $line; border-radius: 10px; }

QFrame#StatusBar { background: $surface; border: none; }
QFrame#StatusBar QLabel { font-size: 14px; color: $text; }
QFrame#StatusBar QLabel#Hint { font-size: 13px; color: $muted; }
QProgressBar { background: transparent; border: none; border-top: 1px solid $line; max-height: 3px; }
QProgressBar[active="true"] { background: $line; border: none; }
QProgressBar::chunk { background: $accent; }

QScrollArea, QScrollArea > QWidget > QWidget#ScrollContents { background: transparent; border: none; }
QSplitter::handle { background: transparent; }
QScrollBar:vertical { background: transparent; border: none; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: $line; border-radius: 3px; min-height: 36px; }
QScrollBar::handle:vertical:hover { background: $muted; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

QMenu { background: $surface; border: 1px solid $line; padding: 6px; }
QMenu::item { padding: 8px 24px 8px 14px; border-radius: 6px; color: $ink; }
QMenu::item:selected { background: $soft; }
QMenu::separator { height: 1px; background: $line; margin: 6px 4px; }
QListView#Suggestions { background: $surface; border: 1px solid $line; padding: 4px; }
QListView#Suggestions::item { padding: 7px 12px; border-radius: 6px; color: $ink; }
QListView#Suggestions::item:hover, QListView#Suggestions::item:selected { background: $soft; color: $ink; }
"""
)


def build_stylesheet(theme: Theme) -> str:
    colors = {name: value for name, value in vars(theme).items() if name != "tiles"}
    return _STYLESHEET.substitute(colors, font=_FONT_FAMILIES.get(sys.platform, _LINUX_FONT))
