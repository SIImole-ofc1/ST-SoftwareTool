"""Windows: the frosted backdrop of the Glass theme and of the desktop widgets.

Windows has no API that blurs what is behind an ordinary app window the way macOS does, but
Windows 11's own Mica material is the desktop wallpaper, blurred and tinted — so that is what
ST paints: the wallpaper (as Windows places it: fill, fit, stretch, centre or tile), blurred,
the part that lies behind the window or widget. The tint and gloss go on top (ui/glass.py).

The blurred wallpaper is made once per screen size and strength and kept; a changed wallpaper
is noticed within a few seconds.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Optional

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

IS_WINDOWS = sys.platform == 'win32'

_info: tuple = (-1e9, None)        # (checked at, (path, mtime, style, tile, colour))
_cache: dict = {}


def _wallpaper_info():
    """(path, mtime, style, tile, background colour) of the current wallpaper, read at most
    every 5 seconds."""
    global _info
    when, value = _info
    if time.monotonic() - when < 5 and value is not None:
        return value
    path, style, tile, colour = '', '10', '0', QColor(0, 120, 215)
    try:
        import ctypes
        import winreg
        buf = ctypes.create_unicode_buffer(520)
        if ctypes.windll.user32.SystemParametersInfoW(0x0073, 520, buf, 0):   # SPI_GETDESKWALLPAPER
            path = buf.value
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Control Panel\Desktop') as k:
            try:
                style = str(winreg.QueryValueEx(k, 'WallpaperStyle')[0])
                tile = str(winreg.QueryValueEx(k, 'TileWallpaper')[0])
            except OSError:
                pass
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Control Panel\Colors') as k:
            r, g, b = (int(x) for x in str(winreg.QueryValueEx(k, 'Background')[0]).split())
            colour = QColor(r, g, b)
    except Exception:
        pass
    try:
        mtime = os.path.getmtime(path) if path else 0.0
    except OSError:
        path, mtime = '', 0.0
    value = (path, mtime, style, tile, colour.name())
    _info = (time.monotonic(), value)
    return value


def _placed(size: tuple, info) -> QImage:
    """The wallpaper as Windows shows it on a screen of `size` (logical pixels)."""
    w, h = size
    path, _mtime, style, tile, colour = info
    out = QImage(w, h, QImage.Format_RGB32)
    out.fill(QColor(colour))
    img = QImage(path) if path else QImage()
    if img.isNull():
        return out
    p = QPainter(out)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    if tile == '1':                                     # tile
        for y in range(0, h, max(1, img.height())):
            for x in range(0, w, max(1, img.width())):
                p.drawImage(x, y, img)
    elif style == '2':                                  # stretch
        p.drawImage(QRect(0, 0, w, h), img)
    elif style == '6':                                  # fit (letterbox)
        s = img.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        p.drawImage((w - s.width()) // 2, (h - s.height()) // 2, s)
    elif style == '0':                                  # centre
        p.drawImage((w - img.width()) // 2, (h - img.height()) // 2, img)
    else:                                               # fill (10) and span (22)
        s = img.scaled(w, h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        p.drawImage((w - s.width()) // 2, (h - s.height()) // 2, s)
    p.end()
    return out


def _blurred(img: QImage, strength: float) -> QImage:
    """A soft blur: shrink a lot, smooth it once more, grow back (bilinear)."""
    w, h = img.width(), img.height()
    factor = 8 + round(22 * max(0.0, min(1.0, strength)))
    small = img.scaled(max(2, w // factor), max(2, h // factor), Qt.IgnoreAspectRatio,
                       Qt.SmoothTransformation)
    tiny = small.scaled(max(1, small.width() // 2), max(1, small.height() // 2),
                        Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    small = tiny.scaled(small.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def backdrop(screen_size: tuple, strength: float) -> Optional[QImage]:
    """The blurred wallpaper for a screen of `screen_size`, or None where unavailable."""
    if not IS_WINDOWS or screen_size[0] <= 0 or screen_size[1] <= 0:
        return None
    info = _wallpaper_info()
    key = (info, screen_size, round(strength, 1))
    img = _cache.get(key)
    if img is None:
        if len(_cache) > 6:
            _cache.clear()
        img = _cache[key] = _blurred(_placed(screen_size, info), strength)
    return img


def paint(p: QPainter, global_rect: QRect, target: QRectF, strength: float = 0.7) -> bool:
    """Draw the part of the blurred wallpaper that lies behind `global_rect` (screen
    coordinates) into `target`. False if there is nothing to draw (not Windows)."""
    if not IS_WINDOWS:
        return False
    screen = QGuiApplication.screenAt(global_rect.center()) or QGuiApplication.primaryScreen()
    if screen is None:
        return False
    geo = screen.geometry()
    img = backdrop((geo.width(), geo.height()), strength)
    if img is None:
        return False
    src = QRectF(global_rect.translated(-geo.topLeft()))
    # partly off the screen (or bigger than it): use the nearest part of the wallpaper, so no
    # edge of the window or widget is left without glass
    bounds = QRectF(img.rect())
    if not bounds.contains(src):
        if src.width() > bounds.width() or src.height() > bounds.height():
            scale = min(bounds.width() / src.width(), bounds.height() / src.height())
            src.setSize(src.size() * scale)
        src.moveLeft(min(max(src.left(), 0.0), bounds.width() - src.width()))
        src.moveTop(min(max(src.top(), 0.0), bounds.height() - src.height()))
    p.drawImage(target, img, src)
    return True
