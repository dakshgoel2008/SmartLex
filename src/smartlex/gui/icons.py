"""Line icons drawn from SVG, so they stay sharp on any screen and take any colour."""

from functools import lru_cache
from pathlib import Path

from PyQt5.QtCore import QByteArray, Qt
from PyQt5.QtGui import QPainter, QPixmap
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QApplication

LOGO_FILE = Path(__file__).parent / "assets" / "logo.png"

_SHAPES = {
    "all": '<rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/>'
    '<rect x="4" y="14" width="6" height="6" rx="1"/><rect x="14" y="14" width="6" height="6" rx="1"/>',
    "audio": '<path d="M4 10v4M8 6v12M12 9v6M16 4v16M20 10v4"/>',
    "check": '<path d="M5 12l5 5 9-10"/>',
    "clock": '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
    "code": '<path d="M8 7l-5 5 5 5M16 7l5 5-5 5"/>',
    "copy": '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V4h11"/>',
    "doc": '<path d="M6 3h8l4 4v14H6z"/><path d="M9 12h6M9 16h6"/>',
    "file": '<path d="M6 3h8l4 4v14H6z"/>',
    "folder": '<path d="M3 6h6l2 2h10v11H3z"/>',
    "image": '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.6"/>'
    '<path d="M4 18l5-4 3 2 4-5 5 6"/>',
    "open": '<path d="M14 4h6v6M20 4l-9 9M18 14v6H4V6h6"/>',
    "play": '<path d="M8 5v14l11-7z"/>',
    "radio_off": '<circle cx="12" cy="12" r="9"/>',
    "radio_on": '<circle cx="12" cy="12" r="7" stroke-width="6"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>',
    "settings": '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
    "sheet": '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M4 10h16M4 15h16M10 4v16"/>',
    "slide": '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M12 16v4M8 20h8"/>',
    "sync": '<path d="M20 11a8 8 0 0 0-14-4L4 9M4 4v5h5M4 13a8 8 0 0 0 14 4l2-2M20 20v-5h-5"/>',
    "video": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M10 9l5 3-5 3z"/>',
    "warning": '<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17v.1"/>',
    "x": '<path d="M6 6l12 12M18 6L6 18"/>',
}

# Icon for each file category
CATEGORY_ICONS = {key: key for key in ("doc", "sheet", "slide", "image", "audio", "video", "code")}
CATEGORY_ICONS[""] = "file"


@lru_cache(maxsize=256)
def icon_pixmap(name: str, size: int, color: str) -> QPixmap:
    scale = QApplication.instance().devicePixelRatio()
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{_SHAPES[name]}</svg>'
    )
    pixmap = QPixmap(round(size * scale), round(size * scale))
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(scale)
    return pixmap


def logo_pixmap(size: int) -> QPixmap:
    scale = QApplication.instance().devicePixelRatio()
    pixels = round(size * scale)
    pixmap = QPixmap(str(LOGO_FILE)).scaled(pixels, pixels, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    pixmap.setDevicePixelRatio(scale)
    return pixmap
