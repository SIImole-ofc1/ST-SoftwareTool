"""Rows for Settings › Widgets & Menu Bar (gui_view._widgets_box): usage colours, the clock's
extra options, the Music & Audio cover and the menu-bar panel's theme.

Each builder takes the settings dict and `commit`, which saves the settings and applies them
to the widgets and the panel right away (like every other control in that box).
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QSize, Qt, QTimeZone
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QCompleter, QHBoxLayout,
                               QLabel, QLineEdit, QPushButton)

Commit = Callable[[], None]


def _swatch_icon(color: str, size: int = 16) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(QColor(color) if color else Qt.transparent)
    return QIcon(pm)


class ColorButton(QPushButton):
    """A colour swatch: click to pick a colour. `allow_auto`: an empty value means automatic."""

    def __init__(self, value: str, on_change: Callable[[str], None], title: str,
                 allow_auto: bool = False, parent=None):
        super().__init__(parent)
        self._value, self._on_change, self._title = value or '', on_change, title
        self._allow_auto = allow_auto
        self.setIconSize(QSize(16, 16))
        if not allow_auto:          # a swatch: narrow, whatever minimum width the theme gives buttons
            self.setStyleSheet("min-width: 0px; padding-left: 6px; padding-right: 6px;")
            self.setFixedWidth(40)
        self.clicked.connect(self._pick)
        self._show()

    def value(self) -> str:
        return self._value

    def set_value(self, value: str, notify: bool = False) -> None:
        self._value = value or ''
        self._show()
        if notify:
            self._on_change(self._value)

    def _show(self) -> None:
        # no swatch for automatic, so the word sits in the middle
        self.setIcon(_swatch_icon(self._value) if self._value or not self._allow_auto else QIcon())
        self.setText('Auto' if not self._value and self._allow_auto else '')
        self.setToolTip(f'{self._title}: ' + (self._value.upper() if self._value else 'automatic'))

    def _pick(self) -> None:
        start = QColor(self._value) if self._value else QColor('#0A84FF')
        chosen = QColorDialog.getColor(start, self.window(), self._title)
        if chosen.isValid():
            self.set_value(chosen.name(), notify=True)


# ── usage colours ────────────────────────────────────────────────────────────

def usage_colors_row(s: dict, commit: Commit) -> QHBoxLayout:
    from ui import usage_colors
    row = QHBoxLayout()
    row.setSpacing(6)
    current = dict(usage_colors.DEFAULT)
    current.update({k: v for k, v in (s.get('usage_colors') or {}).items() if k in current})
    buttons = {}

    def store(name: str, value: str) -> None:
        colors = dict(s.get('usage_colors') or usage_colors.DEFAULT)
        colors[name] = value
        s['usage_colors'] = colors
        preset.blockSignals(True)
        preset.setCurrentIndex(_preset_index(colors))
        preset.blockSignals(False)
        commit()

    preset = QComboBox()
    preset.addItems([name for name, _ in usage_colors.PRESETS] + ['Custom'])
    preset.setToolTip('Ready-made colour sets for the CPU, RAM, GPU and SSD bars')

    def _preset_index(colors: dict) -> int:
        for i, (_, values) in enumerate(usage_colors.PRESETS):
            if all(QColor(values[k]).name() == QColor(colors.get(k, '')).name() for k in usage_colors.NAMES):
                return i
        return len(usage_colors.PRESETS)

    def preset_chosen(i: int) -> None:
        if i >= len(usage_colors.PRESETS):
            return
        values = dict(usage_colors.PRESETS[i][1])
        s['usage_colors'] = values
        for name, b in buttons.items():
            b.set_value(values[name])
        commit()

    row.addWidget(preset)
    for name in usage_colors.NAMES:
        row.addWidget(QLabel(name))
        b = ColorButton(current[name], lambda v, n=name: store(n, v), f'{name} bar colour')
        buttons[name] = b
        row.addWidget(b)
    preset.setCurrentIndex(_preset_index(current))
    preset.currentIndexChanged.connect(preset_chosen)
    row.addStretch()
    return row


# ── clock ────────────────────────────────────────────────────────────────────

def _time_zones() -> list:
    ids = []
    for raw in QTimeZone.availableTimeZoneIds():
        tz = bytes(raw).decode()
        if '/' in tz and not tz.startswith(('Etc/', 'SystemV/', 'US/', 'Canada/', 'Mexico/',
                                            'Chile/', 'Brazil/')):
            ids.append(tz)
    return sorted(set(ids))


def clock_rows(s: dict, commit: Commit) -> list:
    from ui.desktop_widgets import ClockWidget
    rows = []

    # analog face, weekday, date
    row = QHBoxLayout()
    row.setSpacing(8)
    row.addWidget(QLabel('Analog face'))
    face = QComboBox()
    for key, label in ClockWidget.FACES:
        face.addItem(label, key)
    face.setCurrentIndex(max(0, face.findData(s.get('widget_clock_face', 'ticks'))))
    face.currentIndexChanged.connect(lambda _i: (s.__setitem__('widget_clock_face', face.currentData()), commit()))
    row.addWidget(face)
    for key, label in (('widget_clock_weekday', 'Weekday'), ('widget_clock_date', 'Date')):
        c = QCheckBox(label)
        c.setChecked(bool(s.get(key, True)))
        c.toggled.connect(lambda on, k=key: (s.__setitem__(k, bool(on)), commit()))
        row.addWidget(c)
    row.addStretch()
    rows.append(row)

    # colours
    row = QHBoxLayout()
    row.setSpacing(6)
    for key, label, title in (('widget_clock_color', 'Time colour', 'Clock time colour'),
                              ('widget_clock_accent', 'Accent', 'Clock accent colour')):
        row.addWidget(QLabel(label))
        b = ColorButton(s.get(key, '') or '', lambda v, k=key: (s.__setitem__(k, v), commit()),
                        title, allow_auto=True)
        row.addWidget(b)
        reset = QPushButton('Reset')
        reset.setToolTip('Back to automatic (follows light / dark mode and your accent colour)')
        reset.clicked.connect(lambda _c=False, b=b: b.set_value('', notify=True))
        row.addWidget(reset)
        row.addSpacing(10)
    row.addStretch()
    rows.append(row)

    # another city
    row = QHBoxLayout()
    row.setSpacing(6)
    row.addWidget(QLabel('City / time zone'))
    tz = QComboBox()
    tz.setEditable(True)
    tz.setInsertPolicy(QComboBox.NoInsert)
    tz.addItem("This computer's time", '')
    for zone in _time_zones():
        tz.addItem(zone.replace('_', ' '), zone)
    completer = QCompleter(tz.model(), tz)
    completer.setCaseSensitivity(Qt.CaseInsensitive)
    completer.setFilterMode(Qt.MatchContains)
    tz.setCompleter(completer)
    tz.setMinimumWidth(220)
    tz.setCurrentIndex(max(0, tz.findData(s.get('widget_clock_tz', '') or '')))
    tz.setToolTip('Show the time of another city — type to search, e.g. "Tokyo" or "New York"')
    name = QLineEdit(s.get('widget_clock_city', '') or '')
    name.setPlaceholderText('Name shown (optional)')
    name.setMaximumWidth(170)
    name.setEnabled(bool(s.get('widget_clock_tz')))

    def zone_chosen(_i: int) -> None:
        value = tz.currentData() or ''
        if value != (s.get('widget_clock_tz') or ''):
            s['widget_clock_tz'] = value
            s['widget_clock_city'] = ''
            name.blockSignals(True)
            name.setText('')
            name.blockSignals(False)
        name.setEnabled(bool(value))
        name.setPlaceholderText(ClockWidget.city_name(value) or 'Name shown (optional)')
        commit()
    tz.currentIndexChanged.connect(zone_chosen)
    name.setPlaceholderText(ClockWidget.city_name(s.get('widget_clock_tz', '') or '') or 'Name shown (optional)')
    name.editingFinished.connect(lambda: (s.__setitem__('widget_clock_city', name.text().strip()), commit()))
    row.addWidget(tz)
    row.addWidget(name)
    row.addStretch()
    rows.append(row)
    return rows


# ── Music & Audio cover ──────────────────────────────────────────────────────

def music_cover_row(s: dict, commit: Commit) -> QHBoxLayout:
    from ui import app_icon
    row = QHBoxLayout()
    row.setSpacing(8)
    row.addWidget(QLabel('Music & Audio cover'))
    combo = QComboBox()
    combo.setIconSize(QSize(20, 20))
    combo.addItem("The song's own cover", 'artwork')
    names = {'light': 'ST  —  Light', 'dark': 'ST  —  Dark', 'siimole': 'SIImole Icon',
             'special': 'Special', 'special2': 'Special 2', 'special3': 'Special 3'}
    for key in app_icon.PLAIN + app_icon.SPECIALS:
        if key in app_icon.SPECIALS and not app_icon.special_unlocked(s, key):
            continue                              # locked icons aren't offered
        combo.addItem(app_icon.qicon(key, s), names.get(key, key), key)
    combo.setCurrentIndex(max(0, combo.findData(s.get('widget_music_cover', 'artwork'))))
    combo.setToolTip('Show one of the app icons instead of the cover of what is playing '
                     '(separate from the app icon you chose)')
    combo.currentIndexChanged.connect(
        lambda _i: (s.__setitem__('widget_music_cover', combo.currentData()), commit()))
    row.addWidget(combo)
    row.addStretch()
    return row


# ── menu-bar panel theme ─────────────────────────────────────────────────────

def panel_theme_row(s: dict, commit: Commit) -> QHBoxLayout:
    from ui import panel_theme
    row = QHBoxLayout()
    row.setSpacing(8)
    row.addWidget(QLabel('Menu-bar panel theme'))
    combo = QComboBox()
    for key, label in panel_theme.THEMES:
        combo.addItem(label, key)
    combo.setCurrentIndex(max(0, combo.findData(s.get('popup_theme', 'auto'))))
    combo.currentIndexChanged.connect(
        lambda _i: (s.__setitem__('popup_theme', combo.currentData()), commit()))
    row.addWidget(combo)
    row.addStretch()
    return row

