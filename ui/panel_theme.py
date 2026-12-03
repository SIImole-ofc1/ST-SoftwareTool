"""Themes for the menu-bar panel (Settings › Widgets & Menu Bar › Menu-bar panel theme).

Automatic is the Apple look that follows macOS Light / Dark. Glass adds the frosted blur of the
desktop behind the panel and a glossy sheen; Liquid Glass is clearer and rounder, with a
stronger shine and pill buttons. The others use the colours of ST's own themes
(Settings › Theme): Dark — Black & Green, Dark — Black & White, Light, High Contrast, Classic.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication

THEMES = (
    ('auto', 'Automatic  —  follows macOS Light / Dark'),
    ('glass', 'Glass  —  frosted and glossy'),
    ('liquid', 'Liquid Glass  —  clear, round and shiny'),
    ('dark', 'Dark  —  Black & Green'),
    ('dark_bw', 'Dark  —  Black & White'),
    ('light', 'Light  —  Black & White'),
    ('hc', 'High Contrast'),
    ('win95', 'Classic'),
)
KEYS = tuple(k for k, _ in THEMES)


def system_dark() -> bool:
    try:
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except AttributeError:
        return True


def _apple(dark: bool) -> dict:
    return {
        'dark': dark,
        'bg': QColor(30, 30, 32, 240) if dark else QColor(246, 246, 248, 245),
        'border': QColor(255, 255, 255, 36) if dark else QColor(0, 0, 0, 34),
        'text': QColor('#f5f5f7') if dark else QColor('#1d1d1f'),
        'sub': QColor(235, 235, 245, 160) if dark else QColor(60, 60, 67, 165),
        'line': QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 20),
        'track': QColor(255, 255, 255, 34) if dark else QColor(0, 0, 0, 24),
        'btn': 'rgba(255,255,255,0.12)' if dark else 'rgba(0,0,0,0.06)',
        'btn_hover': 'rgba(255,255,255,0.20)' if dark else 'rgba(0,0,0,0.11)',
        'btn_border': 'none',
        'radius': 16,
        'btn_radius': 7,
        'gloss': None,            # glossy sheen strength 0–1, or None
        'blur': False,            # the desktop shows through, frosted
        'bevel': False,           # Classic's raised 3-D frame
    }


def palette(key: str) -> dict:
    """Colours and look of a panel theme (unknown keys: Automatic)."""
    if key in ('glass', 'liquid'):
        dark = system_dark()
        p = _apple(dark)
        p['bg'] = QColor(28, 28, 30, 120) if dark else QColor(250, 250, 252, 150)
        p['gloss'], p['blur'] = 0.6, True
        if key == 'liquid':
            hi, mid, lo = (0.30, 0.12, 0.20) if dark else (0.92, 0.55, 0.75)
            p.update(bg=QColor(28, 28, 30, 80) if dark else QColor(250, 250, 252, 100),
                     gloss=1.0, radius=22, btn_radius=13,
                     btn=f'qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 rgba(255,255,255,{hi}),'
                         f' stop:0.5 rgba(255,255,255,{mid}), stop:1 rgba(255,255,255,{lo}))',
                     btn_hover=f'rgba(255,255,255,{0.24 if dark else 0.95})',
                     btn_border=f'1px solid rgba(255,255,255,{0.40 if dark else 0.85})')
        return p
    if key == 'dark':
        p = _apple(True)
        p.update(bg=QColor(0, 0, 0, 245), border=QColor('#1a3a1a'), text=QColor('#00ff41'),
                 sub=QColor('#4a7a4a'), line=QColor('#1a3a1a'), track=QColor('#0d1f0d'),
                 btn='#0a0a0a', btn_hover='#1a3a1a', btn_border='1px solid #1a3a1a', radius=8)
        return p
    if key == 'dark_bw':
        p = _apple(True)
        p.update(bg=QColor(0, 0, 0, 245), border=QColor('#2a2a2a'), text=QColor('#ffffff'),
                 sub=QColor('#8a8a8a'), line=QColor('#222222'), track=QColor('#1e1e1e'),
                 btn='#111111', btn_hover='#2a2a2a', btn_border='1px solid #2a2a2a', radius=8)
        return p
    if key == 'light':
        p = _apple(False)
        p.update(bg=QColor(242, 242, 242, 250), border=QColor('#909090'), text=QColor('#000000'),
                 sub=QColor('#555555'), line=QColor('#c4c4c4'), track=QColor('#d0d0d0'),
                 btn='#e6e6e6', btn_hover='#d0d0d0', btn_border='1px solid #909090', radius=8)
        return p
    if key == 'hc':
        p = _apple(True)
        p.update(bg=QColor(0, 0, 0, 255), border=QColor('#ffffff'), text=QColor('#ffff00'),
                 sub=QColor('#ffffff'), line=QColor('#666666'), track=QColor('#2a2a2a'),
                 btn='#000000', btn_hover='#333333', btn_border='1px solid #ffffff', radius=4)
        return p
    if key == 'win95':
        p = _apple(False)
        p.update(bg=QColor('#c0c0c0'), border=QColor('#808080'), text=QColor('#000000'),
                 sub=QColor('#404040'), line=QColor('#808080'), track=QColor('#808080'),
                 btn='#c0c0c0', btn_hover='#d4d4d4',
                 btn_border='2px outset #ffffff', radius=0, bevel=True)
        return p
    return _apple(system_dark())
