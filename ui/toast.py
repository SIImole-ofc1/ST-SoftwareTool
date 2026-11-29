"""ST's notification popup: a card in the corner of the screen (top-right on macOS, bottom-right
above the taskbar on Windows), used for every ST notification.

ST draws it itself instead of asking the system: macOS silently drops the kind of
notification Qt sends (it never even lists ST in System Settings › Notifications), so the
popups never appeared. This card always shows: above every window, on the active Space
and over full-screen apps on macOS, without taking focus. It closes by itself after a few
seconds (not while the pointer is on it); a click runs `on_click` (opens ST). Several
popups stack instead of covering each other.
"""
from __future__ import annotations

from typing import Callable, List, Optional

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPainterPath
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from core.osinfo import IS_MAC

INFO, WARNING, CRITICAL = 'info', 'warning', 'critical'
_ACCENT = {INFO: '#3d8bfd', WARNING: '#f0a020', CRITICAL: '#e5484d'}

_WIDTH = 360
_ICON = 40          # px; the rounded macOS app icons carry Apple's margin, so ~33 px show
_MARGIN = 14
_GAP = 10
_MAX_OPEN = 4
_open: List['Toast'] = []


def _dark() -> bool:
    """Follow the system's light / dark appearance (dark when it can't be told)."""
    try:
        return QGuiApplication.styleHints().colorScheme() != Qt.ColorScheme.Light
    except AttributeError:
        return True


class Toast(QWidget):
    def __init__(self, title: str, message: str, level: str = INFO, ms: int = 5000,
                 on_click: Optional[Callable[[], None]] = None, icon: Optional[QIcon] = None):
        super().__init__(None)
        # Windows: a tool window gets no taskbar button. macOS: a plain window, lifted to
        # notification level with AppKit once it exists (see _float()).
        kind = Qt.Window if IS_MAC else Qt.Tool
        self.setWindowFlags(kind | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setCursor(Qt.PointingHandCursor)
        self.level = level
        self._accent = QColor(_ACCENT.get(level, _ACCENT[INFO]))
        self._is_dark = _dark()
        self._on_click = on_click

        fg, sub = ('#ffffff', '#d2d2d7') if self._is_dark else ('#1d1d1f', '#3a3a3c')
        root = QHBoxLayout(self)
        root.setContentsMargins(18, 12, 16, 12)
        root.setSpacing(12)
        if icon is not None and not icon.isNull():
            pic = QLabel()                          # the app icon, as the Dock / taskbar shows it
            pic.setPixmap(icon.pixmap(QSize(_ICON, _ICON)))
            pic.setFixedSize(_ICON, _ICON)
            pic.setStyleSheet('background: transparent;')
            root.addWidget(pic, 0, Qt.AlignVCenter)
            self.icon_label = pic
        col = QVBoxLayout()
        col.setSpacing(3)
        self.title_label = QLabel(title)
        self.title_label.setStyleSheet(f'color: {fg}; font-weight: 600; font-size: 13px;'
                                       'background: transparent;')
        self.title_label.setWordWrap(True)
        self.message_label = QLabel(message)
        self.message_label.setStyleSheet(f'color: {sub}; font-size: 12px; background: transparent;')
        self.message_label.setWordWrap(True)
        col.addWidget(self.title_label)
        col.addWidget(self.message_label)
        col.addStretch(1)
        root.addLayout(col, 1)

        # Height for the real width: wrapped labels otherwise guess a narrower width and
        # leave a gap between the title and the message
        self.setFixedWidth(_WIDTH)
        root.activate()
        self.setFixedHeight(max(58, root.totalHeightForWidth(_WIDTH)))

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.close)
        self._timer.start(max(2000, ms))

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, 14, 14)
        if self._is_dark:
            p.fillPath(path, QColor(36, 36, 38, 245))
            p.setPen(QColor(255, 255, 255, 46))
        else:
            p.fillPath(path, QColor(248, 248, 250, 250))
            p.setPen(QColor(0, 0, 0, 40))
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

    def float_above_all(self) -> Optional[int]:
        """macOS: the AppKit window level now in effect (None elsewhere / offscreen)."""
        if not IS_MAC or QGuiApplication.platformName() != 'cocoa':
            return None
        from core import mac_appkit
        return mac_appkit.float_as_notification(int(self.winId()))


def _place_all() -> None:
    """Stack the open popups from the top-right corner (macOS) or bottom-right (Windows)."""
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
         on_click: Optional[Callable[[], None]] = None,
         icon: Optional[QIcon] = None) -> Toast:
    while len(_open) >= _MAX_OPEN:       # keep the corner tidy
        _open[0].close()
    toast = Toast(title, message, level, ms, on_click, icon)
    _open.append(toast)
    _place_all()
    # macOS: set up the native window before it shows (so it appears even while ST is hidden)
    # and again after (Qt sets its own level on show). No raise_(): on macOS Qt's raise also
    # brings the whole app to the front, which would pull ST's window over what you're doing.
    toast.float_above_all()
    toast.show()
    toast.float_above_all()
    _place_all()      # again once shown: macOS can shift a window that changed size meanwhile
    if not IS_MAC:
        toast.raise_()
    if level in (WARNING, CRITICAL):
        QApplication.beep()              # the system alert sound, like an alert notification
    return toast
