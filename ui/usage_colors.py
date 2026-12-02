"""Colours of the CPU / RAM / GPU / SSD bars in the desktop Performance widget and the menu-bar
panel (Settings › Widgets & Menu Bar › Usage colours). Saved as settings['usage_colors'],
e.g. {'CPU': '#0a84ff', ...}; anything not set uses the default (Apple's system colours)."""
from __future__ import annotations

from PySide6.QtGui import QColor

NAMES = ('CPU', 'RAM', 'GPU', 'SSD')
DEFAULT = {'CPU': '#0A84FF', 'RAM': '#30D158', 'GPU': '#FF9F0A', 'SSD': '#BF5AF2'}
PRESETS = (
    ('Default', DEFAULT),
    ('Ocean', {'CPU': '#0A84FF', 'RAM': '#64D2FF', 'GPU': '#5E5CE6', 'SSD': '#30B0C7'}),
    ('Sunset', {'CPU': '#FF453A', 'RAM': '#FF9F0A', 'GPU': '#FFD60A', 'SSD': '#FF375F'}),
    ('Forest', {'CPU': '#30D158', 'RAM': '#A2D729', 'GPU': '#00C7BE', 'SSD': '#66D4A0'}),
    ('Neon', {'CPU': '#00FFF0', 'RAM': '#39FF14', 'GPU': '#FF00E6', 'SSD': '#FFF01F'}),
    ('Mono', {'CPU': '#F2F2F7', 'RAM': '#C7C7CC', 'GPU': '#AEAEB2', 'SSD': '#8E8E93'}),
)

_current = dict(DEFAULT)


def load(settings: dict) -> None:
    """Take the colours from the settings (call when they change)."""
    saved = settings.get('usage_colors')
    _current.clear()
    _current.update(DEFAULT)
    if isinstance(saved, dict):
        for name in NAMES:
            value = saved.get(name)
            if isinstance(value, str) and QColor(value).isValid():
                _current[name] = QColor(value).name()


def color(name: str) -> QColor:
    return QColor(_current.get(name, DEFAULT.get(name, '#0A84FF')))


def current() -> dict:
    return dict(_current)
