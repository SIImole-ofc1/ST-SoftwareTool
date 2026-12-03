"""Liquid Glass theme — glass you could pour: pill-shaped controls with thick, bright glass rims
and a liquid sheen, tinted glass for the main buttons, inset fields, round glass cards, real
on / off switches, and a lens that glides along the tab row and magnifies what it passes over
(ui/nav_fx.py).

It sits on the same frosted backdrop as the Glass theme (macOS: the system blur; Windows: the
wallpaper, frosted — see ui/glass.py and ui/win_glass.py). Its own settings (Settings ›
Appearance › Glass Look › Liquid Glass): button colour, glass colour, tint, blur, saturation,
gloss, roundness and liquid strength.
"""
from __future__ import annotations

import hashlib
import os
import tempfile

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen

from ui import glass

THEME_KEY = glass.LIQUID_KEY
_IMG_DIR = os.path.join(tempfile.gettempdir(), 'st-liquid-glass')


def _rgba(color: str, alpha: float) -> str:
    c = QColor(color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {max(0, min(255, round(alpha * 255)))})"


def _mix(a: str, b: str, t: float) -> str:
    ca, cb = QColor(a), QColor(b)
    return QColor(round(ca.red() + (cb.red() - ca.red()) * t),
                  round(ca.green() + (cb.green() - ca.green()) * t),
                  round(ca.blue() + (cb.blue() - ca.blue()) * t)).name()


def _sides(top: str, side: str, bottom: str) -> str:
    """Border colours, one per side: Qt draws a gradient border on round corners as dashes, so the
    glass rim is three solid colours (light catching the top edge, the sides, the bottom)."""
    return f'border-color: {side}; border-top-color: {top}; border-bottom-color: {bottom}'


def _vgrad(*stops) -> str:
    inner = ', '.join(f'stop:{pos} {col}' for pos, col in stops)
    return f'qlineargradient(x1:0, y1:0, x2:0, y2:1, {inner})'


# ── switches (checkboxes drawn as on / off switches) ─────────────────────────

def _switch_image(on: bool, accent: str, dark: bool, s: float) -> str:
    """A PNG of a liquid-glass switch (2x for sharp screens), made once per look; its path
    with forward slashes, for a stylesheet url() — '' if it can't be saved."""
    key = hashlib.sha1(f'{on}{accent}{dark}{s:.2f}'.encode()).hexdigest()[:12]
    path = os.path.join(_IMG_DIR, f'switch-{key}.png')
    if os.path.exists(path):
        return path.replace('\\', '/')
    try:
        os.makedirs(_IMG_DIR, exist_ok=True)
    except OSError:
        return ''
    w, h, sc = 38, 22, 2
    img = QImage(w * sc, h * sc, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(sc, sc)
    track = QRectF(1, 2, w - 2, h - 4)
    path_t = QPainterPath()
    path_t.addRoundedRect(track, track.height() / 2, track.height() / 2)
    if on:
        a = QColor(accent)
        g = QLinearGradient(0, track.top(), 0, track.bottom())
        g.setColorAt(0, QColor(_mix(accent, '#ffffff', 0.45)))
        g.setColorAt(0.5, a)
        g.setColorAt(1, QColor(_mix(accent, '#ffffff', 0.18)))
        p.fillPath(path_t, g)
    else:
        g = QLinearGradient(0, track.top(), 0, track.bottom())
        g.setColorAt(0, QColor(0, 0, 0, 40 if not dark else 90))       # inset: darker at the top
        g.setColorAt(1, QColor(255, 255, 255, 120 if not dark else 40))
        p.fillPath(path_t, g)
    rim = QLinearGradient(0, track.top(), 0, track.bottom())
    rim.setColorAt(0, QColor(255, 255, 255, round(90 + 120 * s)))
    rim.setColorAt(0.5, QColor(255, 255, 255, 30))
    rim.setColorAt(1, QColor(255, 255, 255, round(60 + 100 * s)))
    p.setPen(QPen(rim, 1.0))
    p.drawPath(path_t)
    # the knob: a glossy glass bead
    d = track.height() - 3
    kx = track.right() - d - 1.5 if on else track.left() + 1.5
    knob = QRectF(kx, track.top() + 1.5, d, d)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(0, 0, 0, 45))
    p.drawEllipse(knob.translated(0, 1.2))                         # soft shadow
    kg = QLinearGradient(0, knob.top(), 0, knob.bottom())
    kg.setColorAt(0, QColor(255, 255, 255))
    kg.setColorAt(0.55, QColor(244, 246, 250))
    kg.setColorAt(1, QColor(226, 230, 238))
    p.setBrush(kg)
    p.drawEllipse(knob)
    p.setPen(QPen(QColor(255, 255, 255, 220), 0.8))
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(knob.adjusted(0.6, 0.6, -0.6, -0.6))
    p.end()
    if not img.save(path):
        return ''
    return path.replace('\\', '/')


# ── the stylesheet ───────────────────────────────────────────────────────────

def build_qss(lk: dict, native: bool, dark: bool | None = None, painted_backdrop: bool = False,
              radius_control: bool = True) -> str:
    """The Liquid Glass stylesheet for a Glass Look `lk` (glass.look(settings, 'liquid')).
    painted_backdrop: the window paints its own frosted backdrop and tint (Windows)."""
    dark = glass.is_dark() if dark is None else dark
    A = glass.look_accent(lk, dark)
    p = glass.palette(dark, A, lk.get('tint_color', ''))
    g = lk.get('gloss', 80) / 100.0                      # gloss: the sheen's strength
    s = lk.get('strength', 70) / 100.0                    # liquid strength: rims, light, depth
    rd = lk.get('round', 100) / 100.0                     # 0 = square-ish … 1 = pills
    # (Qt draws square corners when a radius is more than half the height: controls are about
    # 27 px tall, so 13 px is a pill)
    r_ctl = round(4 + 9 * rd)                             # buttons, fields (a pill at 1)
    r_box = round(10 + 16 * rd)                           # cards
    r_tab = round(4 + 9 * rd)
    rim_w = 1                     # (2 px rims of several colours get dotted round corners in Qt)
    bubble, _zoom = glass.lens_params(lk)
    # the tabs make room for the glass bubble (ui/nav_fx.py) around their names
    tab_pad_v, tab_pad_h = 5 + round(3 * bubble), 10 + round(12 * bubble)
    W, K = '#ffffff', '#000000'

    # the window's tint over the frosted desktop
    tint = glass.look_tint(lk, native, radius_control)
    win_top = _rgba(_mix(p['base'], p['base_hi'], 0.4 + 0.6 * g), tint)
    win_bot = _rgba(p['base'], tint)
    window_bg = 'transparent' if painted_backdrop else \
        _vgrad((0, win_top), (1, win_bot))

    # secondary text: the main text colour, see-through, so it takes on the glass's colour and
    # stays readable on any glass colour (fixed greys look muddy on coloured glass)
    text, text2, text3 = p['text'], _rgba(p['text'], 0.70), _rgba(p['text'], 0.46)
    solid = p['solid']
    on_a = glass.on_color(A)

    # glass surfaces (white light through glass; less of it in dark mode)
    k = 0.45 if dark else 1.0
    card = _vgrad((0, _rgba(W, (0.30 + 0.16 * s) * k)), (0.5, _rgba(W, (0.14 + 0.06 * s) * k)),
                  (1, _rgba(W, (0.22 + 0.12 * s) * k)))
    # rims: light catching the top edge; on light glass the sides and bottom are a soft shade
    if dark:
        rim = _sides(_rgba(W, 0.30 + 0.60 * s), _rgba(W, 0.10 + 0.20 * s), _rgba(W, 0.16 + 0.36 * s))
        rim_soft = _sides(_rgba(W, 0.20 + 0.40 * s), _rgba(W, 0.07 + 0.12 * s), _rgba(W, 0.10 + 0.24 * s))
        inset_rim = _sides(_rgba(K, 0.30 + 0.20 * s), _rgba(W, 0.06 + 0.06 * s), _rgba(W, 0.18 + 0.40 * s))
    else:
        rim = _sides(_rgba(W, 1.0), _rgba(K, 0.08 + 0.08 * s), _rgba(K, 0.13 + 0.10 * s))
        rim_soft = _sides(_rgba(W, 0.95), _rgba(K, 0.06 + 0.05 * s), _rgba(K, 0.08 + 0.07 * s))
        inset_rim = _sides(_rgba(K, 0.14 + 0.10 * s), _rgba(K, 0.07 + 0.05 * s), _rgba(W, 0.95))
    edge = _rgba(W if dark else K, 0.10)

    def liquid(alpha_top, alpha_mid, alpha_low, alpha_bot):
        """A liquid sheen: bright cap, the surface line in the middle, a glow at the bottom."""
        gl = 0.35 + 0.65 * g
        return _vgrad((0, _rgba(W, alpha_top * gl * k)), (0.47, _rgba(W, alpha_mid * k)),
                      (0.53, _rgba(W, alpha_low * k)), (1, _rgba(W, alpha_bot * gl * k)))

    btn = liquid(0.95, 0.52, 0.36, 0.62)
    btn_hover = liquid(1.0, 0.64, 0.48, 0.74)
    btn_press = _vgrad((0, _rgba('#000000', 0.10)), (1, _rgba(W, 0.36 * k)))
    a_top, a_mid, a_bot = _mix(A, W, 0.32 * g + 0.06), A, _mix(A, W, 0.16)
    accent_btn = _vgrad((0, _rgba(a_top, 0.96)), (0.47, _rgba(a_mid, 0.90)),
                        (0.53, _rgba(_mix(A, K, 0.06), 0.86)), (1, _rgba(a_bot, 0.94)))
    accent_hov = _vgrad((0, _rgba(_mix(a_top, W, 0.15), 0.98)), (0.47, _rgba(_mix(A, W, 0.08), 0.94)),
                        (0.53, _rgba(A, 0.90)), (1, _rgba(_mix(a_bot, W, 0.08), 0.96)))
    accent_rim = _sides(_rgba(_mix(A, W, 0.65), 0.95), _rgba(_mix(A, K, 0.10), 0.60),
                        _rgba(_mix(A, W, 0.45), 0.90))
    field = _rgba(K, 0.22) if dark else 'rgba(118, 118, 128, 30)'
    hover = _rgba(W, 0.30 if not dark else 0.08)
    sel = _rgba(A, 0.30 if not dark else 0.42)
    knob = _vgrad((0, '#ffffff'), (0.55, '#f4f6fa'), (1, '#e2e6ee'))
    track = _vgrad((0, _rgba('#000000', 0.14 if not dark else 0.35)), (1, _rgba(W, 0.45 if not dark else 0.10)))
    sw_off = _switch_image(False, A, dark, s)
    sw_on = _switch_image(True, A, dark, s)
    if sw_off and sw_on:            # (quoted: the temp folder's path may have spaces)
        switch = (f'QCheckBox::indicator {{ width: 38px; height: 22px; image: url("{sw_off}"); '
                  f'border: none; background: transparent; }}\n'
                  f'QCheckBox::indicator:checked {{ image: url("{sw_on}"); }}')
    else:                           # no pictures: round glass boxes instead
        switch = (f'QCheckBox::indicator {{ width: 16px; height: 16px; border-radius: 8px; '
                  f'border: 1px solid; {inset_rim}; background: {field}; }}\n'
                  f'QCheckBox::indicator:checked {{ background: {accent_btn}; '
                  f'border: 1px solid; {accent_rim}; }}')

    return f"""
        * {{ outline: 0; }}
        QWidget               {{ background: transparent; color: {text}; }}
        QMainWindow           {{ background: {window_bg}; }}
        QDialog, QMessageBox  {{ background: {solid}; color: {text}; }}
        QToolTip              {{ background: {solid}; color: {text}; border: 1px solid {edge};
                                 border-radius: {max(6, r_ctl // 2)}px; padding: 5px 8px; }}

        QMenuBar              {{ background: transparent; color: {text}; }}
        QMenuBar::item:selected {{ background: {hover}; border-radius: {r_tab}px; }}
        QMenu                 {{ background: {solid}; color: {text}; border: 1px solid {edge};
                                 border-radius: {max(8, r_box // 2)}px; padding: 6px; }}
        QMenu::item           {{ padding: 5px 20px; border-radius: {max(6, r_ctl // 2)}px; }}
        QMenu::item:selected  {{ background: {accent_btn}; color: {on_a}; }}
        QMenu::separator      {{ height: 1px; background: {edge}; margin: 5px 10px; }}

        QStatusBar            {{ background: transparent; color: {text2}; font-size: 11px; border-top: 1px solid {edge}; }}
        QStatusBar QLabel     {{ color: {text2}; }}

        QTabWidget::pane      {{ background: {card}; border: {rim_w}px solid; {rim};
                                 border-radius: {r_box}px; top: -1px; }}
        QTabWidget::tab-bar   {{ left: 10px; }}
        QTabBar               {{ background: transparent; }}
        QTabBar::tab          {{ background: transparent; color: {text2}; padding: {tab_pad_v}px {tab_pad_h}px; margin: 5px 2px 6px 2px;
                                 border: 1px solid transparent; border-radius: {r_tab}px; }}
        QTabBar::tab:hover    {{ color: {text}; }}
        QTabBar::tab:selected {{ color: {text}; }}

        QGroupBox             {{ background: {card}; border: {rim_w}px solid; {rim};
                                 border-radius: {r_box}px; margin-top: 22px; padding: 12px 10px 10px 10px; font-weight: 600; }}
        QGroupBox::title      {{ subcontrol-origin: margin; subcontrol-position: top left; left: 16px; top: 2px;
                                 color: {text2}; }}

        QListView, QTreeView, QTableView {{ background: {card}; color: {text}; border: 1px solid; {rim_soft};
                                 border-radius: {max(8, r_box // 2)}px; selection-background-color: {A}; selection-color: {on_a}; }}
        QListWidget, QTreeWidget, QTableView, QTreeView {{ background: {card}; color: {text};
                                 border: 1px solid; {rim_soft}; border-radius: {max(8, r_box // 2)}px;
                                 alternate-background-color: {_rgba(W, 0.06 * k)}; gridline-color: transparent; }}
        QListWidget::item, QTreeWidget::item, QTableView::item {{ padding: 3px 6px; border-radius: {max(5, r_ctl // 2)}px; }}
        QListWidget::item:hover, QTreeWidget::item:hover, QTreeView::item:hover, QTableView::item:hover
                              {{ background: {hover}; }}
        QListWidget::item:selected, QTreeWidget::item:selected, QTreeView::item:selected, QTableView::item:selected
                              {{ background: {sel}; color: {text}; }}
        QHeaderView           {{ background: transparent; }}
        QHeaderView::section  {{ background: transparent; color: {text2}; border: none;
                                 border-bottom: 1px solid {edge}; padding: 5px 8px; }}
        QTableCornerButton::section {{ background: transparent; border: none; }}

        QTextEdit, QPlainTextEdit {{ background: {field}; color: {text}; border: 1px solid; {inset_rim};
                                 border-radius: {max(8, r_box // 2)}px; selection-background-color: {A}; }}
        QLineEdit             {{ background: {field}; color: {text}; border: 1px solid; {inset_rim};
                                 border-radius: {r_ctl}px; padding: 5px 10px; selection-background-color: {A}; }}
        QLineEdit:focus       {{ border: 2px solid {_rgba(A, 0.75)}; padding: 4px 9px; }}
        QLineEdit::placeholder-text {{ color: {text3}; }}

        QPushButton           {{ background: {btn}; color: {text}; border: {rim_w}px solid; {rim};
                                 border-radius: {r_ctl}px; padding: 5px 12px; }}
        QPushButton:hover     {{ background: {btn_hover}; }}
        QPushButton:pressed   {{ background: {btn_press}; }}
        QPushButton:checked   {{ background: {accent_btn}; color: {on_a}; {accent_rim}; }}
        QPushButton:disabled  {{ color: {text3}; background: {_rgba(W, 0.10 * k)}; }}
        QPushButton#primaryButton {{ background: {accent_btn}; color: {on_a}; font-weight: 600;
                                 border: {rim_w}px solid; {accent_rim}; }}
        QPushButton#primaryButton:hover {{ background: {accent_hov}; }}

        QComboBox             {{ background: {btn}; color: {text}; border: {rim_w}px solid; {rim};
                                 border-radius: {r_ctl}px; padding: 4px 10px; }}
        QComboBox::drop-down  {{ border: none; width: 22px; }}
        QComboBox QAbstractItemView {{ background: {solid}; color: {text}; border: 1px solid {edge};
                                 selection-background-color: {A}; selection-color: {on_a}; }}
        QSpinBox, QDoubleSpinBox {{ background: {field}; color: {text}; border: 1px solid; {inset_rim};
                                 border-radius: {max(6, r_ctl // 2)}px; padding: 3px 6px; }}

        QRadioButton, QCheckBox {{ color: {text}; spacing: 8px; background: transparent; }}
        QRadioButton::indicator {{ width: 16px; height: 16px; border-radius: 8px; border: 1px solid; {inset_rim};
                                 background: {field}; }}
        QRadioButton::indicator:checked {{ background: qradialgradient(cx:0.5, cy:0.45, radius:0.6, fx:0.45, fy:0.35,
                                 stop:0 {_mix(A, W, 0.55)}, stop:0.55 {A}, stop:1 {_mix(A, '#000000', 0.10)});
                                 border: 1px solid; {accent_rim}; }}
        {switch}
        QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ background: transparent; }}

        QLabel                {{ color: {text}; background: transparent; }}
        QLabel:disabled       {{ color: {text3}; }}

        QSlider::groove:horizontal {{ height: 8px; background: {track}; border-radius: 4px; margin: 8px 0; }}
        QSlider::sub-page:horizontal {{ background: {accent_btn}; border-radius: 4px; }}
        QSlider::add-page:horizontal {{ background: {track}; border-radius: 4px; }}
        QSlider::handle:horizontal {{ background: {knob}; border: 1px solid; {rim};
                                 width: 22px; height: 22px; border-radius: 11px; margin: -8px 0; }}
        QSlider::groove:vertical {{ width: 8px; background: {track}; border-radius: 4px; margin: 0 8px; }}
        QSlider::handle:vertical {{ background: {knob}; border: 1px solid; {rim};
                                 width: 22px; height: 22px; border-radius: 11px; margin: 0 -8px; }}

        QProgressBar          {{ background: {track}; border: none; color: {text}; text-align: center;
                                 border-radius: 6px; min-height: 12px; }}
        QProgressBar::chunk   {{ background: {accent_btn}; border-radius: 6px; }}

        QListView#fmIconView  {{ background: {card}; border: 1px solid; {rim_soft};
                                 border-radius: {max(8, r_box // 2)}px; }}
        QToolButton           {{ background: transparent; color: {text}; border: none;
                                 border-radius: {max(6, r_ctl // 2)}px; padding: 4px 8px; }}
        QToolButton:hover     {{ background: {hover}; }}
        QToolButton:disabled  {{ color: {text3}; }}
        QToolButton::menu-indicator {{ image: none; width: 0; }}

        QSplitter::handle     {{ background: transparent; }}
        QScrollArea           {{ background: transparent; border: none; }}
        QScrollBar:vertical   {{ background: transparent; width: 11px; margin: 3px; }}
        QScrollBar::handle:vertical {{ background: {_rgba(W if dark else '#000000', 0.26)}; border-radius: 4px; min-height: 26px; }}
        QScrollBar::handle:vertical:hover {{ background: {_rgba(W if dark else '#000000', 0.42)}; }}
        QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 3px; }}
        QScrollBar::handle:horizontal {{ background: {_rgba(W if dark else '#000000', 0.26)}; border-radius: 4px; min-width: 26px; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
        QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
        QDialogButtonBox QPushButton {{ min-width: 76px; }}
        {glass.button_rules(dark, rim_w)}
    """
