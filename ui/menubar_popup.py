"""Menu-bar popup (macOS): opens when the ST logo in the menu bar is clicked, like Stats.

Shows live performance, more system details (cores, memory, disk, network, battery, busiest
apps), the VPN state with a connect button, the desktop-widget switch and Open / Quit. Closes
again when the user clicks anywhere else.

It is a panel that takes the keyboard focus without making ST the active app (like the
panels of other menu-bar apps): it opens on the Space the user is on — also over an app in
full screen — instead of macOS switching to ST's Space, the desktop (core/mac_appkit
.show_menu_bar_panel). It closes itself: a click outside it (in another app, on the desktop
or in another ST window — it loses the focus), Esc, or a click on the menu-bar icon.
"""
from __future__ import annotations

import os
import time

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QCursor, QGuiApplication, QLinearGradient, QPainter,
                           QPainterPath, QPen)
from PySide6.QtWidgets import (QApplication, QCheckBox, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout, QWidget)

from ui.async_call import call_async
from ui.perf_widget import PerfPanel
from ui.popup_details import DetailsPanel

class MenuBarPopup(QWidget):
    open_app       = Signal()
    quit_app       = Signal()
    widget_toggled = Signal(bool)
    vpn_clicked    = Signal()
    closed         = Signal()

    def __init__(self, version: str):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint
                         | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)   # hidden by us, not behind our back
        self.setAttribute(Qt.WA_QuitOnClose, False)
        QApplication.instance().applicationStateChanged.connect(self._app_state)
        self.closed_at = 0.0      # when it last closed (a click on the menu-bar icon closes it)
        self._theme_key = 'auto'  # Settings › Widgets & Menu Bar › Menu-bar panel theme
        self._pal = None
        self._backdrop = None     # the Glass theme's native blur (made when first needed)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 12)
        root.setSpacing(8)

        self.panel = PerfPanel(self, title='ST-SoftwareTool', framed=False)
        root.addWidget(self.panel)

        # More details, refreshed every 2 s while the popup is open (never in the background)
        self.details = DetailsPanel(self)
        root.addWidget(self.details)
        self._details_timer = QTimer(self)
        from ui import perf_mode
        self._details_timer.setInterval(perf_mode.interval(2000))   # Performance mode: 4 s
        self._details_timer.timeout.connect(self._refresh_details)
        self._details_busy = False
        # Shown without making ST active (show_below), it hears of no click in another app:
        # watch for one (and for another app coming to the front) while it is open
        self._outside = QTimer(self)
        self._outside.setInterval(100)
        self._outside.timeout.connect(self._watch_outside)
        self._armed = False
        self._front_at_open = None

        # VPN (shown once the VPN is available on this Mac)
        self._vpn_row = QWidget()
        vpn = QHBoxLayout(self._vpn_row)
        vpn.setContentsMargins(16, 0, 16, 0)
        self._vpn_dot = QLabel('●')
        self._vpn_lbl = QLabel('VPN  Off')
        self._vpn_btn = QPushButton('Connect')
        self._vpn_btn.clicked.connect(self.vpn_clicked)
        vpn.addWidget(self._vpn_dot)
        vpn.addWidget(self._vpn_lbl)
        vpn.addStretch()
        vpn.addWidget(self._vpn_btn)
        self._vpn_row.setVisible(False)
        root.addWidget(self._vpn_row)

        self._widget_chk = QCheckBox('Performance widget on desktop')
        self._widget_chk.toggled.connect(self.widget_toggled)
        widget_row = QHBoxLayout()
        widget_row.setContentsMargins(16, 0, 16, 0)
        widget_row.addWidget(self._widget_chk)
        root.addLayout(widget_row)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(16, 4, 16, 0)
        self._open_btn = QPushButton('Open ST-SoftwareTool')
        self._quit_btn = QPushButton('Quit')
        self._open_btn.clicked.connect(lambda: (self._keep_st_in_front(), self.hide(),
                                                self.open_app.emit()))
        self._quit_btn.clicked.connect(lambda: (self._keep_st_in_front(), self.hide(),
                                                self.quit_app.emit()))
        buttons.addWidget(self._open_btn, 1)
        buttons.addWidget(self._quit_btn)
        root.addLayout(buttons)

        self._version = QLabel(f'v{version}')
        self._version.setAlignment(Qt.AlignRight)
        root.addWidget(self._version)

        try:
            QGuiApplication.styleHints().colorSchemeChanged.connect(lambda *_: self._apply_style())
        except AttributeError:
            pass
        self._apply_style()
        self.setFixedWidth(self.panel.width() + 20)

    # ── what's shown (Settings › Widgets & Menu Bar) ───────────────────────────

    def set_theme(self, key: str) -> None:
        """A theme from ui/panel_theme.py (Automatic, Glass, Dark, Light, Classic, …)."""
        from ui import panel_theme
        self._theme_key = key if key in panel_theme.KEYS else 'auto'
        self._apply_style()
        if self.isVisible():
            self._apply_backdrop()

    def _apply_backdrop(self) -> None:
        from core import mac_appkit
        from core.osinfo import IS_MAC
        if not IS_MAC or QGuiApplication.platformName() != 'cocoa':
            return                       # the native blur needs a real macOS window
        want = bool(self._pal and self._pal['blur'])
        if want and self._backdrop is None:
            from ui.glass import rounded_mask_png
            r = self._pal['radius']
            self._backdrop = mac_appkit.BlurBackdrop(material='hud', mask_png=rounded_mask_png(r),
                                                     cap_inset=r + 1)
        if self._backdrop is not None and self._backdrop.attach(int(self.winId())):
            self._backdrop.update(want, 1.0, dark=None)      # below 1 macOS stops blurring

    def apply_sections(self, settings: dict) -> None:
        keys = settings.get('popup_sections')
        on = (lambda k: True) if not keys else (lambda k: k in keys)
        self.panel.set_visible_parts(on('bars'), on('netline'))
        self.details.set_shown(None if not keys else keys)
        self._vpn_allowed = on('vpn')
        self._vpn_row.setVisible(self._vpn_allowed and self._vpn_available)
        self._widget_chk.setVisible(on('widgets'))
        self.adjustSize()

    # ── state in ──────────────────────────────────────────────────────────────

    _vpn_allowed = True
    _vpn_available = False

    def set_vpn(self, available: bool, connected: bool = False, busy: bool = False) -> None:
        self._vpn_available = available
        self._vpn_row.setVisible(available and self._vpn_allowed)
        self._vpn_lbl.setText('VPN  Connecting…' if busy else
                              'VPN  Connected (Tor)' if connected else 'VPN  Off')
        self._vpn_dot.setStyleSheet(f'color: {"#30D158" if connected else "#FF9F0A" if busy else "#8E8E93"};')
        self._vpn_btn.setText('Disconnect' if connected else 'Connect')
        self._vpn_btn.setEnabled(not busy)
        self.adjustSize()

    def set_widget_checked(self, on: bool) -> None:
        if self._widget_chk.isChecked() != on:
            self._widget_chk.blockSignals(True)
            self._widget_chk.setChecked(on)
            self._widget_chk.blockSignals(False)

    # ── showing ───────────────────────────────────────────────────────────────

    def show_below(self, anchor: QRect) -> None:
        """Open just under the menu-bar icon (or top-right of the screen if unknown)."""
        self.adjustSize()
        screen = QGuiApplication.screenAt(anchor.center()) if anchor.isValid() else None
        area = (screen or QGuiApplication.primaryScreen()).availableGeometry()
        if anchor.isValid() and not anchor.isEmpty():
            x = anchor.center().x() - self.width() // 2
            y = anchor.bottom() + 6
        else:
            x, y = area.right() - self.width() - 8, area.top() + 6
        x = max(area.left() + 6, min(x, area.right() - self.width() - 6))
        y = max(area.top() + 2, y)
        self.move(QPoint(x, y))
        self.show()
        self.native_panel = False
        from core.osinfo import IS_MAC
        if IS_MAC and QGuiApplication.platformName() == 'cocoa':
            # over every window, on the Space the user is on (full-screen apps too), with the
            # keyboard focus but without making ST the active app (see the module doc). Not
            # raise_(): on macOS that also activates the app.
            from core import mac_appkit
            self.native_panel = mac_appkit.show_menu_bar_panel(int(self.winId()))
            if self.native_panel:
                self._armed = False      # (the click that opened it may still be held down)
                self._front_at_open = mac_appkit.frontmost_app_pid()
                self._outside.start()
        if not self.native_panel:
            self.raise_()
            self.activateWindow()

    def _keep_st_in_front(self) -> None:
        self._front_at_open = None                   # Open / Quit: ST itself goes on

    def _hand_back_focus(self) -> None:
        """Closed with Esc or the menu-bar icon: the app that was in front when the panel
        opened (e.g. one in full screen) gets the keyboard back. (A click into another app
        already gives it the front.)"""
        front = self._front_at_open
        self._front_at_open = None
        if not self.native_panel or front in (None, os.getpid()):
            return
        from core import mac_appkit
        if mac_appkit.frontmost_app_pid() == os.getpid():
            mac_appkit.activate_pid(front)

    def _watch_outside(self) -> None:
        """Close on a new click anywhere outside the panel (another app, the desktop, the
        menu bar, another ST window), or when another app comes to the front."""
        if not self.isVisible():
            self._outside.stop()
            return
        from core import mac_appkit
        if not mac_appkit.pressed_mouse_buttons():
            self._armed = True
        elif self._armed and not self.frameGeometry().contains(QCursor.pos()):
            self.hide()
            return
        front = mac_appkit.frontmost_app_pid()
        if front not in (None, self._front_at_open, os.getpid()):
            self.hide()

    native_panel = False      # shown without making ST the active app (show_below)

    # ── closing when the user clicks elsewhere ────────────────────────────────

    def _app_state(self, state) -> None:
        if state != Qt.ApplicationActive and self.isVisible() and not self.native_panel:
            self.hide()                  # another app, or the desktop, was clicked

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        # Shown without activating ST, it closes when it loses the keyboard focus: a click
        # in another app, on the desktop or in another ST window
        if (event.type() == QEvent.ActivationChange and self.native_panel
                and self.isVisible() and not self.isActiveWindow()):
            QTimer.singleShot(0, self._hide_if_inactive)

    def _hide_if_inactive(self) -> None:
        if self.isVisible() and not self.isActiveWindow():
            self.hide()

    def eventFilter(self, obj, event) -> bool:
        # a click in another ST window (the main window, a desktop widget, …)
        if (event.type() == QEvent.MouseButtonPress and self.isVisible()
                and isinstance(obj, QWidget) and obj.window() is not self):
            self.hide()
        return False

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_backdrop()
        QApplication.instance().installEventFilter(self)
        self._refresh_details()
        self._details_timer.start()

    def hideEvent(self, event) -> None:
        self.closed_at = time.monotonic()
        self._outside.stop()
        self._hand_back_focus()
        QApplication.instance().removeEventFilter(self)
        self._details_timer.stop()
        super().hideEvent(event)
        self.closed.emit()

    def _refresh_details(self) -> None:
        if self._details_busy:
            return
        self._details_busy = True
        from core import sysinfo

        def done(snap):
            self._details_busy = False
            self.details.set_snapshot(snap)
            self.adjustSize()
        call_async(self, sysinfo.snapshot, done)

    # ── look ──────────────────────────────────────────────────────────────────

    def _apply_style(self) -> None:
        from ui import panel_theme
        pal = self._pal = panel_theme.palette(self._theme_key)
        text, sub = pal['text'].name(), pal['sub']
        sub = f'rgba({sub.red()},{sub.green()},{sub.blue()},{sub.alphaF():.2f})'
        radius = 0 if pal['bevel'] else pal.get('btn_radius', 7)
        self.setStyleSheet(
            f'QLabel, QCheckBox {{ color: {text}; background: transparent; font-size: 12px; }}'
            f'QPushButton {{ color: {text}; background: {pal["btn"]}; border: {pal["btn_border"]};'
            f'  border-radius: {radius}px; padding: 5px 12px; font-size: 12px; }}'
            f'QPushButton:hover {{ background: {pal["btn_hover"]}; }}'
            f'QPushButton:pressed {{ border-style: {"inset" if pal["bevel"] else "solid"}; }}'
            f'QPushButton:disabled {{ color: {sub}; }}')
        self._version.setStyleSheet(f'color: {sub}; font-size: 10px;')
        self.panel.set_theme(pal)
        self.details.set_theme(pal)
        self.update()

    def paintEvent(self, _event) -> None:
        pal = self._pal
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, not pal['bevel'])
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        shape = QPainterPath()
        shape.addRoundedRect(rect, pal['radius'], pal['radius'])
        if pal['blur']:
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.fillPath(shape, QColor(0, 0, 0, 0))            # the blur shows through
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.fillPath(shape, pal['bg'])
        if pal['gloss']:
            g, dark, h = pal['gloss'], pal['dark'], float(self.height())
            sheen = QLinearGradient(0, 0, 0, min(h, 260.0))
            sheen.setColorAt(0.0, QColor(255, 255, 255, round((70 if dark else 160) * g)))
            sheen.setColorAt(0.5, QColor(255, 255, 255, round((14 if dark else 45) * g)))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillPath(shape, sheen)
            rim = QLinearGradient(0, 0, 0, h)
            rim.setColorAt(0.0, QColor(255, 255, 255, round(70 + 150 * g)))
            rim.setColorAt(0.3, QColor(255, 255, 255, round(26 + 30 * g) if dark else round(60 * g)))
            rim.setColorAt(1.0, QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 30))
            p.setPen(QPen(rim, 1.0))
            p.drawPath(shape)
        elif pal['bevel']:
            # Classic: raised 3-D frame (white top-left, grey / black bottom-right)
            r = self.rect().adjusted(0, 0, -1, -1)
            for inset, light, darkc in ((0, '#ffffff', '#000000'), (1, '#dfdfdf', '#808080')):
                q = r.adjusted(inset, inset, -inset, -inset)
                p.setPen(QColor(light))
                p.drawLine(q.topLeft(), q.topRight())
                p.drawLine(q.topLeft(), q.bottomLeft())
                p.setPen(QColor(darkc))
                p.drawLine(q.bottomLeft(), q.bottomRight())
                p.drawLine(q.topRight(), q.bottomRight())
        else:
            p.setPen(pal['border'])
            p.drawPath(shape)
        p.end()
