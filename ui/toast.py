"""A small popup card in the corner of the screen, used when the system can't show a
notification (macOS with the ST icon hidden from the menu bar, or no system tray).

It never takes focus, closes by itself after a few seconds, and a click on it runs
`on_click` (opens ST-SoftwareTool). Several toasts stack instead of covering each other.
"""
from __future__ import annotations

from typing import Callable, List, Optional

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from core.osinfo import IS_MAC

INFO, WARNING, CRITICAL = 'info', 'warning', 'critical'
_ACCENT = {INFO: '#3d8bfd', WARNING: '#f0a020', CRITICAL: '#e5484d'}

_WIDTH = 340
_MARGIN = 16
_GAP = 10
_open: List['Toast'] = []


class Toast(QWidget):
    def __init__(self, title: str, message: str, level: str = INFO, ms: int = 5000,
                 on_click: Optional[Callable[[], None]] = None):
        super().__init__(None)
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setCursor(Qt.PointingHandCursor)
        self._accent = QColor(_ACCENT.get(level, _ACCENT[INFO]))
        self._on_click = on_click

        root = QHBoxLayout(self)
        root.setContentsMargins(18, 12, 14, 12)
        col = QVBoxLayout()
        col.setSpacing(3)
        t = QLabel(title)
        t.setStyleSheet('color: #ffffff; font-weight: 600; font-size: 13px;'
                        'background: transparent;')
        t.setWordWrap(True)
        m = QLabel(message)
        m.setStyleSheet('color: #d0d0d0; font-size: 12px; background: transparent;')
        m.setWordWrap(True)
        col.addWidget(t)
        col.addWidget(m)
        root.addLayout(col, 1)

        self.setFixedWidth(_WIDTH)
        self.adjustSize()

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.close)
        self._timer.start(max(2000, ms))

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, 12, 12)
        p.fillPath(path, QColor(30, 30, 32, 242))
        p.setPen(QColor(255, 255, 255, 40))
        p.drawPath(path)
        p.setClipPath(path)
        p.fillRect(QRectF(r.left(), r.top(), 5, r.height()), self._accent)

    def enterEvent(self, _event):
        self._timer.stop()               # stays while the pointer is on it

    def leaveEvent(self, _event):
        self._timer.start(2500)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._on_click is not None:
            self._on_click()
        self.close()

    def closeEvent(self, event):
        if self in _open:
            _open.remove(self)
            _place_all()
        super().closeEvent(event)


def _place_all() -> None:
    """Stack the open toasts from the top-right corner (macOS) or bottom-right (Windows)."""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return
    area = screen.availableGeometry()
    x = area.right() - _WIDTH - _MARGIN
    y = area.top() + _MARGIN if IS_MAC else area.bottom() - _MARGIN
    for toast in reversed(_open):        # newest closest to the corner
        h = toast.height()
        if IS_MAC:
            toast.move(x, y)
            y += h + _GAP
        else:
            toast.move(x, y - h)
            y -= h + _GAP


def show(title: str, message: str, level: str = INFO, ms: int = 5000,
         on_click: Optional[Callable[[], None]] = None) -> None:
    while len(_open) >= 4:               # keep the corner tidy
        _open[0].close()
    toast = Toast(title, message, level, ms, on_click)
    _open.append(toast)
    _place_all()
    toast.show()
    toast.raise_()
