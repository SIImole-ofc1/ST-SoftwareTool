"""macOS app icon: the light or the dark rounded ST logo, SIImole's official logo, or a special
icon (Settings › App Icon).

The special icons are locked until the user types their code (unlock()): Special's code is
shown after pressing Download on the website, Special 2's and Special 3's are handed out
elsewhere. Their
pictures are sealed with a key made from the code (core/vault.py), so they can't be taken out
of the app without it; unlocking keeps that key in the settings.

Automatic follows the Mac: the dark logo when macOS shows dark app icons (macOS 26 "Icon &
widget style: Dark") or, when that isn't set, while Dark Mode is on.

The chosen icon is shown in the Dock right away. So that Finder, Launchpad and the Dock (when
ST isn't running) show it too, the dark logo is set as the app's custom icon — the light logo
is the app's built-in icon, so choosing it simply removes the custom one again.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import time

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QImage, QPainter, QPainterPath, QPixmap

from core import mac_appkit, vault
from core.osinfo import mac_app_bundle

CHOICES = ('auto', 'light', 'dark', 'siimole', 'special', 'special2', 'special3')
PLAIN = ('light', 'dark', 'siimole')        # always available (no code)
SPECIALS = ('special', 'special2', 'special3')
CUSTOM = ('dark', 'siimole') + SPECIALS     # carried by the app bundle as a custom icon

# SHA-256 of each unlock code (lower-case), so the codes aren't sitting in the app as text
_CODES = {'142a281a530e374416a696516bc7feeeb71e6dc1c7ebeb3498784be73a46a12f': 'special',
          '5564fd4c735f4de2e84a2682980ea80c6efdb71b344aa45c28a72b78b6690505': 'special2',
          'aaa3476c007d078308874bc9e84f0607b03a33e20cd43d6da2ed121dcfee734f': 'special3'}
_UNLOCKED_KEY = {'special': 'special_icon_unlocked', 'special2': 'special2_icon_unlocked',
                 'special3': 'special3_icon_unlocked'}


def _keys(settings: dict) -> dict:
    keys = settings.get('special_keys')
    return keys if isinstance(keys, dict) else {}


def special_unlocked(settings: dict, which: str = 'special') -> bool:
    """Unlocked, and the key to its picture is known (unlocked before v1.10.29, when the
    pictures weren't sealed yet: the code has to be typed once more)."""
    return bool(settings.get(_UNLOCKED_KEY[which])) and bool(_keys(settings).get(which))


def needs_code_again(settings: dict, which: str) -> bool:
    return bool(settings.get(_UNLOCKED_KEY[which])) and not _keys(settings).get(which)


def unlock(settings: dict, code: str) -> str | None:
    """Check a code typed in Settings; on success remember which special icon it unlocks (and
    the key that opens its picture) and return its name ('special' / 'special2' / 'special3'),
    else None.
    Capitals and spaces around it don't matter."""
    normal = (code or '').strip().lower()
    which = _CODES.get(hashlib.sha256(normal.encode('utf-8')).hexdigest())
    if not which:
        return None
    key = vault.special_key(normal, which)
    if vault.special(which, key.hex()) is None:          # the picture must open with it
        return None
    settings[_UNLOCKED_KEY[which]] = True
    settings['special_keys'] = {**_keys(settings), which: key.hex()}
    return which


def icon_data(style: str, settings: dict | None = None) -> bytes | None:
    """The picture of an icon style: light / dark / siimole / special / special2 / special3."""
    if style in SPECIALS:
        return vault.special(style, _keys(settings or {}).get(style))
    return vault.data(f'app-icon-{style}.png')


def qicon(style: str, settings: dict | None = None) -> QIcon:
    raw = icon_data(style, settings)
    pm = QPixmap()
    if raw:
        pm.loadFromData(raw)
    return QIcon(pm) if not pm.isNull() else QIcon()

_theme_cache = (0.0, '')


def _icon_theme() -> str:
    """macOS 26 icon style, e.g. RegularDark / ClearLight / TintedAutomatic; '' if not set."""
    global _theme_cache
    checked, value = _theme_cache
    if time.monotonic() - checked < 5:
        return value
    try:
        r = subprocess.run(['/usr/bin/defaults', 'read', '-g', 'AppleIconAppearanceTheme'],
                           capture_output=True, text=True, timeout=5)
        value = r.stdout.strip() if r.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        value = ''
    _theme_cache = (time.monotonic(), value)
    return value


def system_wants_dark() -> bool:
    theme = _icon_theme()
    if 'Dark' in theme:
        return True
    if 'Light' in theme:
        return False
    try:   # no explicit icon style: follow Dark Mode
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except AttributeError:
        return False


def resolve(choice: str, settings: dict | None = None) -> str:
    if choice in PLAIN:
        return choice
    if choice in SPECIALS and settings is not None and special_unlocked(settings, choice):
        return choice
    return 'dark' if system_wants_dark() else 'light'


def current_style(settings: dict) -> str:
    """The icon style in effect for the choice in Settings › App Icon."""
    return resolve(settings.get('app_icon', 'auto'), settings)


def _body(img: QImage, extra: float = 0.0) -> QImage:
    """The rounded square of an icon on Apple's grid (824 of 1024), without the margin and
    shadow around it; `extra` cuts a little more off each side."""
    s = img.width()
    inset = round(s * (100 / 1024 + extra))
    return img.copy(QRect(inset, inset, s - 2 * inset, s - 2 * inset))


def logo_pixmap(settings: dict, size: int = 18, dpr: float = 2.0) -> QPixmap:
    """The chosen app icon as a small rounded logo (the Performance widget's and the menu-bar
    panel's header). A null pixmap if the picture can't be read."""
    raw = icon_data(current_style(settings), settings)
    img = QImage()
    if not raw or not img.loadFromData(raw):
        return QPixmap()
    px = round(size * dpr)
    body = _body(img).scaled(px, px, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return _rounded(body, px, dpr)


def cover_pixmap(style: str, settings: dict, size: int = 160) -> QPixmap:
    """An app icon's picture as a square cover (the Music & Audio widget rounds it itself)."""
    raw = icon_data(style, settings)
    img = QImage()
    if not raw or not img.loadFromData(raw):
        return QPixmap()
    return QPixmap.fromImage(_body(img).scaled(size, size, Qt.IgnoreAspectRatio,
                                               Qt.SmoothTransformation))


def _rounded(img: QImage, px: int, dpr: float) -> QPixmap:
    out = QImage(px, px, QImage.Format_ARGB32_Premultiplied)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, px, px, px * 0.225, px * 0.225)
    p.setClipPath(path)
    p.drawImage(0, 0, img)
    p.end()
    pm = QPixmap.fromImage(out)
    pm.setDevicePixelRatio(dpr)
    return pm


# Menu-bar icon: macOS draws menu-bar icons as one-colour shapes ("template" images) that it
# tints black or white for the menu bar. The ST logos and the SIImole star become such a shape
# (the part of the icon that stands out from its background); the special icons are pictures,
# so the menu bar shows them as a small coloured icon.
_TEMPLATE_FROM = {'light': 'dark', 'dark': 'dark', 'siimole': 'siimole'}   # Light: the same ST shape
_menubar_cache: dict = {}


def _template_shape(img: QImage, lo: float, bold: int, n: int = 80) -> QImage:
    body = _body(img.convertToFormat(QImage.Format_ARGB32), 40 / 1024).scaled(
        n, n, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    lum = [[QColor(body.pixel(x, y)).lightnessF() for x in range(n)] for y in range(n)]
    ring = sorted(lum[y][x] for y in range(n) for x in range(n) if min(x, y, n - 1 - x, n - 1 - y) < 4)
    bg = ring[len(ring) // 2]                      # the icon's own background
    diff = [[abs(lum[y][x] - bg) for x in range(n)] for y in range(n)]
    flat = sorted(v for row in diff for v in row)
    top = flat[int(len(flat) * 0.98)] or 1.0
    alpha = [[0 if d / top < lo else min(255, round(255 * (d / top - lo) / 0.35)) for d in row]
             for row in diff]
    for _ in range(bold):                          # thicken thin strokes by a pixel
        src = alpha
        alpha = [[max(src[yy][xx] for yy in range(max(0, y - 1), min(n, y + 2))
                      for xx in range(max(0, x - 1), min(n, x + 2))) for x in range(n)] for y in range(n)]
    xs = [x for y in range(n) for x in range(n) if alpha[y][x] > 40]
    ys = [y for y in range(n) for x in range(n) if alpha[y][x] > 40]
    out = QImage(n, n, QImage.Format_ARGB32)
    out.fill(Qt.transparent)
    for y in range(n):
        for x in range(n):
            if alpha[y][x]:
                out.setPixelColor(x, y, QColor(0, 0, 0, alpha[y][x]))
    if xs:                                         # crop to the shape: it fills the slot
        side = max(max(xs) - min(xs), max(ys) - min(ys)) + 4
        cx, cy = (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2
        out = out.copy(QRect(cx - side // 2, cy - side // 2, side, side))
    return out


def menubar_icon(settings: dict) -> QIcon:
    """The menu-bar icon for the chosen app icon (see above). An empty QIcon if unreadable."""
    style = current_style(settings)
    if style in _menubar_cache:
        return _menubar_cache[style]
    icon = QIcon()
    source = _TEMPLATE_FROM.get(style)
    raw = icon_data(source or style, settings)
    img = QImage()
    if raw and img.loadFromData(raw):
        if source:
            shape = _template_shape(img, lo=0.18 if style == 'siimole' else 0.30,
                                    bold=1 if style == 'siimole' else 0)
            for px in (18, 36):
                pm = QPixmap.fromImage(shape.scaled(px, px, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                pm.setDevicePixelRatio(px / 18)
                icon.addPixmap(pm)
            icon.setIsMask(True)                   # macOS: a template image
        else:
            for px in (16, 32):
                pm = _rounded(_body(img).scaled(px, px, Qt.IgnoreAspectRatio, Qt.SmoothTransformation),
                              px, px / 16)
                icon.addPixmap(pm)
    if not icon.isNull():
        _menubar_cache[style] = icon
    return icon


def _custom_icon_present(bundle: str) -> bool:
    return os.path.exists(os.path.join(bundle, 'Icon\r'))


def apply(settings: dict) -> str:
    """Show the icon chosen in settings['app_icon'] (auto / light / dark / siimole / special /
    special2 / special3). Returns
    the style in effect. Remembers in settings['app_icon_bundle'] what the app bundle carries."""
    style = resolve(settings.get('app_icon', 'auto'), settings)
    raw = icon_data(style, settings)
    app = QGuiApplication.instance()
    if app is not None and raw:
        app.setWindowIcon(qicon(style, settings))        # the Dock icon while ST runs

    bundle = mac_app_bundle()       # the installed app only — never Python.app from source
    if bundle:
        applied = settings.get('app_icon_bundle', 'light')
        if style in CUSTOM and raw and (applied != style or not _custom_icon_present(bundle)):
            if mac_appkit.set_file_icon(bundle, vault.file(f'app-icon-{style}.png', raw)):
                settings['app_icon_bundle'] = style
        elif style == 'light' and (applied != 'light' or _custom_icon_present(bundle)):
            if mac_appkit.set_file_icon(bundle, None):
                settings['app_icon_bundle'] = 'light'
    return style
