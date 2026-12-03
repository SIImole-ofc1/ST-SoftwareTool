import os
import time
from PySide6.QtWidgets import (
    QMainWindow, QStackedWidget, QMessageBox,
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QDialogButtonBox,
    QSystemTrayIcon, QMenu, QApplication,
)
from PySide6.QtGui import QAction, QKeySequence, QIcon, QFont, QPixmap, QCursor
from PySide6.QtCore import Qt, QTimer, QEvent
from core import mac_appkit
from . import glass
from .terminal_widget import TerminalWidget
from .gui_view import GUIView
from .async_call import call_async
from core.privacy_monitor import PrivacyMonitor
from core.background_tasks import BackgroundScanner
from core.updater import APP_VERSION, check_for_update
from core.osinfo import IS_MAC, IS_WINDOWS


class MainWindow(QMainWindow):
    def __init__(self, manager, processor):
        super().__init__()
        self.manager      = manager
        self.processor    = processor
        self._force_quit  = False   # set True to bypass minimize-to-tray
        self.setWindowTitle(f"ST-SoftwareTool  v{APP_VERSION}")
        self.setMinimumSize(820, 580)
        self.resize(960, 660)

        from core import vault                     # the app's pictures are sealed in the app
        self._app_icon = vault.icon("STsoftwareterminalLOGO.png.png")
        self.setWindowIcon(self._app_icon)

        # Glass theme (macOS): the window must be translucent before its native window
        # exists. Opaque themes paint a solid background, so they look the same.
        self._backdrop = glass.MacBackdrop(self, on_radius_ready=self._glass_radius_ready)
        self._win_glass = False          # Windows: Glass paints the frosted wallpaper itself
        self._mac_glass = False          # macOS: the system's blur is behind the see-through window
        self._glass_native = glass.native_blur_supported()
        if self._glass_native:
            self.setAttribute(Qt.WA_TranslucentBackground)
        try:
            QApplication.styleHints().colorSchemeChanged.connect(self._on_color_scheme_changed)
        except AttributeError:
            pass

        # Instantiate scanner/privacy before building menu (menu references them)
        self._privacy = PrivacyMonitor(self)
        self._scanner = BackgroundScanner(self)
        self._widgets: dict = {}   # macOS desktop widgets that are shown, by kind

        self._build_menu()
        self._build_central()
        self._build_tray()
        self._apply_theme()

        # Wire up privacy monitor
        self._privacy.camera_started.connect(self._on_camera_on)
        self._privacy.camera_stopped.connect(self._on_camera_off)
        self._privacy.mic_started.connect(self._on_mic_on)
        self._privacy.mic_stopped.connect(self._on_mic_off)
        self._privacy.set_enabled(
            self.manager.settings.get('monitor_privacy', True)
        )
        self._privacy.start()

        # Wire up hourly background scanner
        self._scanner.scan_started.connect(self._on_auto_scan_started)
        self._scanner.scan_done.connect(self._on_auto_scan_done)
        self._scanner.threat_blocked.connect(self._on_auto_blocked)
        self._scanner.set_auto_block(
            self.manager.settings.get('auto_block_threats', True)
        )
        # The hourly scan skips the locations ignored in the AntiVirus tab, and its findings
        # (with what it quarantined automatically) show up in that tab
        av_view = self.gui._antivirus_view
        self._scanner.set_ignored(av_view.ignored_locations())
        av_view.ignored_changed.connect(self._scanner.set_ignored)
        self._scanner.results.connect(av_view.show_background_results)
        if self.manager.settings.get('hourly_scan', True):
            self._scanner.start()

        # Temperature warning: CPU / GPU temperatures arrive every ~15 s with the GPU details
        self._temp_warned_at = None
        self._temp_warned_limit = None
        self.gui._gpu_worker.details_ready.connect(self._check_temperature)

        # VPN auto-connect (delayed so the window has time to finish painting)
        if manager.settings.get('auto_vpn_startup', False):
            QTimer.singleShot(2500, self._auto_vpn_connect)

        if manager.settings.get("default_view", "terminal") == "gui":
            self._go_gui()
        else:
            self._go_terminal()

        # Bring back the desktop widgets that were on when the app last ran
        from ui import usage_colors
        usage_colors.load(self.manager.settings)
        if IS_MAC or IS_WINDOWS:
            QTimer.singleShot(800, self._restore_widgets)

        if IS_MAC:
            # Reopening the app (Dock, Launchpad, Finder) shows the window again
            QApplication.instance().applicationStateChanged.connect(self._on_app_state)
            self._reopen_block_until = time.monotonic() + 3.0   # ignore the launch itself
            # Rounded light / dark app icon (Settings › App Icon); Automatic follows the Mac
            self._apply_app_icon()
            QApplication.styleHints().colorSchemeChanged.connect(
                lambda *_: self._apply_app_icon(only_auto=True))

    # ── system tray ───────────────────────────────────────────────────────────

    def _build_tray(self):
        self._tray = QSystemTrayIcon(self._app_icon, self)
        self._tray.setToolTip("ST-SoftwareTool")
        self._popup = None

        if IS_MAC:
            # macOS: the ST logo in the menu bar opens a Stats-style popup instead of a menu
            self._tray.activated.connect(self._on_tray_activated)
            self._tray.setVisible(bool(self.manager.settings.get('menubar_icon', True)))
            self._popup_timer = QTimer(self)
            from ui import perf_mode
            self._popup_timer.setInterval(perf_mode.interval(1000))
            self._popup_timer.timeout.connect(self._refresh_popup)
            return

        menu = QMenu()
        a_open  = QAction("Open ST-SoftwareTool", self)
        a_scan  = QAction("Quick Scan Now", self)
        a_exit  = QAction("Exit", self)
        a_open.triggered.connect(self._tray_open)
        a_scan.triggered.connect(self._scanner.trigger_now)
        a_exit.triggered.connect(self._quit_app)
        menu.addAction(a_open)
        menu.addSeparator()
        menu.addAction(a_scan)
        menu.addSeparator()
        menu.addAction(a_exit)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    def _tray_open(self):
        if IS_MAC:
            mac_appkit.set_activation_policy(mac_appkit.REGULAR)   # Dock icon back
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if IS_MAC:
            mac_appkit.activate_app()

    def _on_tray_activated(self, reason):
        if IS_MAC:
            self._toggle_popup()
            return
        if reason == QSystemTrayIcon.DoubleClick:
            self._tray_open()

    # ── macOS menu-bar popup ──────────────────────────────────────────────────

    def _get_popup(self):
        if self._popup is None:
            from ui.menubar_popup import MenuBarPopup
            p = MenuBarPopup(APP_VERSION)
            p.open_app.connect(self._tray_open)
            p.quit_app.connect(self._quit_app)
            p.widget_toggled.connect(self._set_perf_widget)
            p.vpn_clicked.connect(self._popup_vpn_clicked)
            p.closed.connect(self._popup_closed)
            self.gui._perf_worker.perf_ready.connect(p.panel.set_perf)
            self.gui._perf_worker.perf_ready.connect(p.details.set_perf)
            p.apply_sections(self.manager.settings)
            p.set_theme(self.manager.settings.get('popup_theme', 'auto'))
            p.panel.set_logo(self._logo_pixmap())
            self.gui._gpu_worker.gpu_ready.connect(p.panel.set_gpu)
            self._seed_perf(p.panel)
            self._popup = p
        return self._popup

    def _toggle_popup(self):
        popup = self._get_popup()
        self._popup_pending = False
        if popup.isVisible():
            popup.hide()
            return
        if time.monotonic() - popup.closed_at < 0.3:
            return   # this click on the icon is what just closed it
        if QApplication.applicationState() != Qt.ApplicationActive and not self._popup_native_ok():
            # Another app is in front: opening the panel makes macOS switch to ST, and that
            # switch closes the panel again at once (so it took a second click). Switch to ST
            # first and open the panel as soon as ST is in front.
            self._popup_pending = True
            mac_appkit.activate_app()
            QTimer.singleShot(500, self._open_pending_popup)    # if the switch isn't reported
            return
        self._open_popup()

    def _popup_native_ok(self) -> bool:
        """The panel can open over the app in front without making ST active (macOS: then it
        also opens over a full-screen app, instead of switching to ST's Space)."""
        return IS_MAC and QApplication.platformName() == 'cocoa'

    def _popup_closed(self):
        # With no ST window open, macOS hands the front back to the previous app on its own a
        # few seconds later — and closes the panel if it was just opened again by then. Step
        # back right away instead, so every click on the icon starts the same way.
        if IS_MAC and self.isHidden():
            QTimer.singleShot(0, mac_appkit.deactivate_app)

    def _open_pending_popup(self):
        if getattr(self, '_popup_pending', False):
            self._popup_pending = False
            self._open_popup()

    def _open_popup(self):
        popup = self._get_popup()
        if popup.isVisible():
            return
        self._refresh_popup()
        popup.show_below(self._tray.geometry())
        self._popup_timer.start()

    def _refresh_popup(self):
        popup = self._popup
        if popup is None or not popup.isVisible():
            if hasattr(self, '_popup_timer'):
                self._popup_timer.stop()
            if popup is None:
                return
        popup.set_widget_checked(bool(self.manager.settings.get('perf_widget', False)))
        view = getattr(self.gui, '_vpn_view', None)
        if view is None:
            popup.set_vpn(False)
        else:
            popup.set_vpn(True, view.is_connected(), view.is_busy())

    def _popup_vpn_clicked(self):
        view = getattr(self.gui, '_vpn_view', None)
        if view is not None:
            view.toggle_from_menu_bar()
            self._refresh_popup()

    def _set_menubar_icon(self, on: bool):
        self.manager.settings['menubar_icon'] = bool(on)
        self._save_settings_quietly()
        self._tray.setVisible(bool(on))
        if not on and self._popup is not None:
            self._popup.hide()

    # ── macOS: running in the menu bar while the window is closed ────────────

    def _keeps_running_when_closed(self) -> bool:
        s = self.manager.settings
        if s.get('run_in_background', False):
            return True
        # macOS: like Stats, closing the window leaves the app in the menu bar (and keeps the
        # desktop widget); ⌘Q or Quit in the popup really quits.
        if IS_WINDOWS and self._any_widget_enabled():
            return True                    # the desktop widgets stay; the tray icon reopens ST
        return IS_MAC and (s.get('menubar_icon', True) or self._any_widget_enabled())

    def enter_background(self):
        """Hide the window and (macOS) the Dock icon; keep running in the menu bar."""
        self.hide()
        if IS_MAC:
            mac_appkit.set_activation_policy(mac_appkit.ACCESSORY)

    def _on_app_state(self, state):
        if state == Qt.ApplicationActive and getattr(self, '_popup_pending', False):
            QTimer.singleShot(0, self._open_pending_popup)   # a menu-bar click switched to ST
        if state == Qt.ApplicationActive:
            # the Mac's icon style may have changed while ST was in the background
            self._apply_app_icon(only_auto=True)
        # Opening the app again (Dock, Launchpad, Finder) while only the menu bar part runs
        # makes macOS re-activate this instance: show the window again.
        if state == Qt.ApplicationActive and self.isHidden():
            QTimer.singleShot(250, self._maybe_reopen)

    def _apply_app_icon(self, only_auto: bool = False):
        """macOS: show the light or dark rounded icon chosen in Settings › App Icon."""
        if not IS_MAC:
            return
        if only_auto and self.manager.settings.get('app_icon', 'auto') != 'auto':
            return
        from ui import app_icon
        before = self.manager.settings.get('app_icon_bundle')
        self._icon_style = app_icon.apply(self.manager.settings)
        if self.manager.settings.get('app_icon_bundle') != before:
            self._save_settings_quietly()
        self._apply_icon_everywhere()

    def _logo_pixmap(self):
        """The header logo of the menu-bar panel and the Performance widget: the app icon
        chosen in Settings › App Icon (macOS); None elsewhere (they keep the ST logo)."""
        if not IS_MAC:
            return None
        from ui import app_icon
        return app_icon.logo_pixmap(self.manager.settings)

    def _apply_icon_everywhere(self):
        """macOS: the menu-bar icon, the panel's and the Performance widget's logo follow the
        app icon chosen in Settings › App Icon."""
        if not IS_MAC:
            return
        from ui import app_icon
        icon = app_icon.menubar_icon(self.manager.settings)
        if not icon.isNull() and hasattr(self, '_tray'):
            self._tray.setIcon(icon)
        logo = self._logo_pixmap()
        if self._popup is not None:
            self._popup.panel.set_logo(logo)
        w = self._widgets.get('performance')
        if w is not None:
            w.set_logo(logo)

    def _maybe_reopen(self):
        if not self.isHidden() or time.monotonic() < self._reopen_block_until:
            return
        popup = self._popup
        if popup is not None and (popup.isVisible() or time.monotonic() - popup.closed_at < 1.0):
            return   # activated by the menu-bar popup
        if QApplication.activePopupWidget() is not None:
            return   # e.g. the widget's right-click menu
        if any(w.frameGeometry().contains(QCursor.pos()) for w in self._widgets.values()):
            return   # a click on a desktop widget
        self._tray_open()


    # Settings › Notifications: which kinds of popup are on (all on by default)
    NOTIFY_KEYS = {'scan': 'notify_scan', 'vpn': 'notify_vpn', 'temp': 'notify_temp'}
    TEMP_LIMIT_DEFAULT = 90      # °C
    TEMP_REMIND_S = 10 * 60      # still too hot: remind every 10 minutes
    TEMP_REARM_C = 5             # warn again once it has cooled this far below the limit

    def notify_event(self, kind: str, title: str, msg: str,
                     icon=QSystemTrayIcon.Information, ms: int = 5000,
                     open_tab: str = None) -> bool:
        """A popup the user can turn off in Settings › Notifications. kind: scan / vpn / temp.
        open_tab: what a click on it opens (see _open_tab)."""
        key = self.NOTIFY_KEYS.get(kind)
        if key and not self.manager.settings.get(key, True):
            return False
        self._notify(title, msg, icon, ms, open_tab)
        return True

    def _notify(self, title: str, msg: str,
                icon=QSystemTrayIcon.Information, ms: int = 5000, open_tab: str = None):
        """Every ST notification is ST's own popup card (ui/toast.py), on macOS and Windows.
        Not the system notification through the tray icon: macOS drops those silently
        (QSystemTrayIcon.showMessage uses the old NSUserNotification API), so on a Mac no
        alert ever appeared."""
        from ui import toast
        level = {QSystemTrayIcon.Warning: toast.WARNING,
                 QSystemTrayIcon.Critical: toast.CRITICAL}.get(icon, toast.INFO)
        toast.show(title, msg, level, ms, on_click=lambda: self._open_tab(open_tab),
                   icon=self._notification_icon())

    def _notification_icon(self) -> QIcon:
        """The icon on ST's popups: the app's icon as the Dock / taskbar shows it. On macOS
        that's the one chosen in Settings › App Icon (Automatic, Light, Dark, Special,
        Special 2 — app_icon.apply() sets it as the application icon), on Windows the ST
        logo. Falls back to the ST logo."""
        icon = QApplication.windowIcon()
        return self._app_icon if icon.isNull() else icon

    def _open_tab(self, tab: str = None):
        """A click on a popup: bring ST to the front, on the tab it is about
        ('antivirus', 'vpn', 'performance'), or as it was (None)."""
        self._tray_open()
        if not tab:
            return
        gui = self.gui
        view = {'antivirus': getattr(gui, '_antivirus_view', None),
                'vpn': getattr(gui, '_vpn_view', None)}.get(tab)
        if tab == 'performance':
            inner = getattr(gui, '_device_inner', None)
            view = inner.parentWidget() if inner is not None else None
            while view is not None and gui.tabs.indexOf(view) < 0:
                view = view.parentWidget()
            if inner is not None:
                inner.setCurrentIndex(1)              # Device Manager › Performance
        if view is None or gui.tabs.indexOf(view) < 0:
            return
        self._go_gui()
        gui.tabs.setCurrentWidget(view)

    # ── Automation tab: steps that control ST itself ─────────────────────────

    def automation_st_action(self, step: dict):
        """Do an 'ST-SoftwareTool action' step (ui/automation_view.py). Returns (ok, message)."""
        action = step.get('action')
        gui = self.gui
        if action == 'show_window':
            self._tray_open()
            return True, 'ST window shown'
        if action == 'hide_window':
            self.enter_background() if self._keeps_running_when_closed() else self.showMinimized()
            return True, 'ST window hidden'
        if action == 'terminal':
            self._tray_open()
            self._go_terminal()
            return True, 'Terminal mode'
        if action == 'gui':
            self._tray_open()
            self._go_gui()
            name = step.get('tab', 'App Manager')
            for i in range(gui.tabs.count()):
                if gui.tabs.tabText(i) == name:
                    gui.tabs.setCurrentIndex(i)
                    return True, f'Showing {name.replace("  ★", "")}'
            return False, f'There is no "{name}" tab here'
        if action == 'quick_scan':
            av = gui._antivirus_view
            if av._worker is not None and av._worker.isRunning():
                return True, 'A scan is already running'
            av._start_scan('quick')
            return True, 'Quick scan started'
        if action in ('vpn_on', 'vpn_off'):
            vpn = getattr(gui, '_vpn_view', None)
            if vpn is None:
                return False, 'The VPN is not available here'
            want = action == 'vpn_on'
            if vpn.is_busy():
                return True, 'The VPN is busy — try again in a moment'
            if vpn.is_connected() == want:
                return True, 'The VPN is already ' + ('connected' if want else 'off')
            vpn.toggle_from_menu_bar()
            return True, 'Connecting the VPN…' if want else 'Disconnecting the VPN…'
        return False, f'Unknown ST action: {action}'

    # ── temperature warning ───────────────────────────────────────────────────

    def _check_temperature(self, details: dict):
        """Every ~15 s (GPU worker): warn when the CPU or GPU is above the user's limit."""
        s = self.manager.settings
        try:
            limit = float(s.get('temp_limit_c', self.TEMP_LIMIT_DEFAULT))
        except (TypeError, ValueError):
            limit = float(self.TEMP_LIMIT_DEFAULT)
        readings = {}
        for name, value in (('CPU', details.get('cpu_temp')), ('GPU', details.get('temp_c'))):
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if 0 < value < 150:                       # 0 / None = no reading
                readings[name] = value
        if not readings:
            return
        if self._temp_warned_at is not None and limit != self._temp_warned_limit:
            self._temp_warned_at = None               # a new limit in Settings counts at once
        hot = {k: v for k, v in readings.items() if v >= limit}
        now = time.monotonic()
        if not hot:
            if max(readings.values()) <= limit - self.TEMP_REARM_C:
                self._temp_warned_at = None           # cooled down: the next rise warns again
            return
        last = self._temp_warned_at
        if last is not None and now - last < self.TEMP_REMIND_S:
            return
        parts = '  ·  '.join(f'{k} {v:.0f} °C' for k, v in hot.items())
        if self.notify_event(
                'temp', 'ST-SoftwareTool  —  High Temperature',
                f'{parts}\nAbove your limit of {limit:.0f} °C. Close heavy apps or let your '
                f'computer cool down.',
                QSystemTrayIcon.Warning, 8000, open_tab='performance'):
            self._temp_warned_at = now
            self._temp_warned_limit = limit

    def test_notification(self):
        """Settings › Notifications › Show a test notification."""
        self._notify('ST-SoftwareTool  —  Test',
                     'Notifications are working. This is how ST-SoftwareTool alerts look.',
                     QSystemTrayIcon.Information, 6000)

    # ── privacy monitor callbacks ─────────────────────────────────────────────

    def _on_camera_on(self, apps: str):
        self._notify(
            "ST-SoftwareTool  —  Camera Alert",
            f"Camera is now ON\nUsed by: {apps}",
            QSystemTrayIcon.Warning, 6000,
        )

    def _on_camera_off(self):
        self._notify(
            "ST-SoftwareTool  —  Camera",
            "Camera turned OFF",
            QSystemTrayIcon.Information, 3000,
        )

    def _on_mic_on(self, apps: str):
        self._notify(
            "ST-SoftwareTool  —  Microphone Alert",
            f"Microphone is now ON\nUsed by: {apps}",
            QSystemTrayIcon.Warning, 6000,
        )

    def _on_mic_off(self):
        self._notify(
            "ST-SoftwareTool  —  Microphone",
            "Microphone turned OFF",
            QSystemTrayIcon.Information, 3000,
        )

    # ── background scanner callbacks ──────────────────────────────────────────

    def _auto_vpn_connect(self):
        try:
            if self.gui._vpn_view is not None:
                self.gui._vpn_view.request_auto_connect()
        except Exception:
            pass

    def _on_auto_scan_started(self):
        self.notify_event(
            'scan', "ST-AntiVirus  —  Hourly Scan Started",
            "The automatic quick scan is running. You will get a notification when it finishes.",
            QSystemTrayIcon.Information, 5000, open_tab='antivirus',
        )

    def _on_auto_scan_done(self, total: int, blocked: int):
        if total == 0:
            self.notify_event(
                'scan', "ST-AntiVirus  —  All Clear",
                "Hourly scan finished.  No threats found.  Your system is clean.",
                QSystemTrayIcon.Information, 6000, open_tab='antivirus',
            )
        elif blocked > 0:
            self.notify_event(
                'scan', "ST-AntiVirus  —  Threats Blocked!",
                f"Scan complete: {total} threat(s) found.\n"
                f"{blocked} critical threat(s) were automatically blocked.",
                QSystemTrayIcon.Critical, 8000, open_tab='antivirus',
            )
            QMessageBox.warning(
                self,
                "ST-AntiVirus — Threats Blocked",
                f"Hourly scan complete.\n\n"
                f"{total} threat(s) were detected.\n"
                f"{blocked} critical threat(s) were automatically blocked.\n\n"
                f"Open the AntiVirus tab to review all findings.",
            )
        else:
            self.notify_event(
                'scan', "ST-AntiVirus  —  Threats Detected",
                f"Scan complete: {total} threat(s) found.\n"
                f"Open ST-AntiVirus to review and block them.",
                QSystemTrayIcon.Warning, 8000, open_tab='antivirus',
            )
            QMessageBox.warning(
                self,
                "ST-AntiVirus — Threats Detected",
                f"Hourly scan complete.\n\n"
                f"{total} threat(s) were detected on your system.\n\n"
                f"Open the AntiVirus tab to review and block them.",
            )

    def _on_auto_blocked(self, threat):
        self._notify(
            "ST-AntiVirus  —  Threat Blocked",
            f"Automatically blocked: {threat.category}\n{threat.path}",
            QSystemTrayIcon.Critical, 5000, open_tab='antivirus',
        )

    # ── settings changed (from gui) ───────────────────────────────────────────

    def _on_settings_changed(self):
        s = self.manager.settings
        self._apply_app_icon()
        self._privacy.set_enabled(s.get('monitor_privacy', True))
        self._scanner.set_auto_block(s.get('auto_block_threats', True))
        if s.get('hourly_scan', True):
            self._scanner.start()
        else:
            self._scanner.stop()

    # ── menu ──────────────────────────────────────────────────────────────────

    def _build_menu(self):
        mb = self.menuBar()

        # File
        file_m = mb.addMenu("File")

        a_add = QAction("Add App…", self)
        a_add.setShortcut("Ctrl+N")
        a_add.triggered.connect(self._menu_add_app)
        file_m.addAction(a_add)

        file_m.addSeparator()

        a_exit = QAction("Exit", self)
        a_exit.setShortcut("Alt+F4")
        a_exit.triggered.connect(self._quit_app)   # always fully quit
        file_m.addAction(a_exit)

        # View
        view_m = mb.addMenu("View")

        a_term = QAction("Terminal Mode", self)
        a_term.setShortcut("Ctrl+1")
        a_term.triggered.connect(self._go_terminal)
        view_m.addAction(a_term)

        a_gui = QAction("GUI Mode", self)
        a_gui.setShortcut("Ctrl+2")
        a_gui.triggered.connect(self._go_gui)
        view_m.addAction(a_gui)

        a_toggle = QAction("Toggle View", self)
        a_toggle.setShortcut("Ctrl+Tab")
        a_toggle.triggered.connect(self._toggle)
        view_m.addAction(a_toggle)

        view_m.addSeparator()

        self._fs_action = QAction("Full Screen", self)
        self._fs_action.setShortcut("F11")
        self._fs_action.setCheckable(True)
        self._fs_action.triggered.connect(self._toggle_fullscreen)
        view_m.addAction(self._fs_action)

        if IS_MAC or IS_WINDOWS:
            view_m.addSeparator()
            self._widget_action = QAction("Performance Widget on Desktop", self)
            self._widget_action.setCheckable(True)
            self._widget_action.setChecked(bool(self.manager.settings.get('perf_widget', False)))
            self._widget_action.triggered.connect(self._set_perf_widget)
            view_m.addAction(self._widget_action)
        if IS_MAC:
            self._menubar_action = QAction("Show ST-SoftwareTool in Menu Bar", self)
            self._menubar_action.setCheckable(True)
            self._menubar_action.setChecked(bool(self.manager.settings.get('menubar_icon', True)))
            self._menubar_action.triggered.connect(self._set_menubar_icon)
            view_m.addAction(self._menubar_action)

        # Tools
        tools_m = mb.addMenu("Tools")

        a_scan = QAction("Scan System for Apps", self)
        a_scan.triggered.connect(self._menu_scan)
        tools_m.addAction(a_scan)

        a_av_scan = QAction("Quick AntiVirus Scan", self)
        a_av_scan.triggered.connect(self._scanner.trigger_now)
        tools_m.addAction(a_av_scan)

        tools_m.addSeparator()

        theme_sub = tools_m.addMenu("Themes")
        for label, key in (
            ("Dark  —  Black && Green", "dark"),
            ("Dark  —  Black && White", "dark_bw"),
            ("Light  —  Black && White", "light"),
            ("High Contrast", "hc"),
            ("Classic", "win95"),
            ("Glass", "glass"),
            ("Liquid Glass", "liquid"),
        ):
            a = QAction(label, self)
            a.triggered.connect(lambda _=False, k=key: self._set_theme(k))
            theme_sub.addAction(a)

        # Help
        help_m = mb.addMenu("Help")

        a_update = QAction("Check for Updates", self)
        a_update.triggered.connect(lambda: check_for_update(self, force=True))
        help_m.addAction(a_update)

        help_m.addSeparator()

        a_about = QAction("About ST-SoftwareTool", self)
        a_about.triggered.connect(self._about)
        help_m.addAction(a_about)

    # ── central widget ────────────────────────────────────────────────────────

    def _build_central(self):
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)

        self.terminal = TerminalWidget(self.manager, self.processor)
        self.terminal.switch_to_gui.connect(self._go_gui)
        self.terminal.exit_app.connect(self._quit_app)
        self.terminal.theme_changed.connect(self._set_theme)
        self.stack.addWidget(self.terminal)   # index 0

        self.gui = GUIView(self.manager)
        self.gui.switch_to_terminal.connect(self._go_terminal)
        self.gui.settings_applied.connect(self._on_settings_applied)
        self.gui.settings_changed.connect(self._on_settings_changed)
        self.gui.perf_widget_toggled.connect(self._set_perf_widget)
        self.gui.glass_changed.connect(self._on_glass_changed)
        self.gui.widget_glass_changed.connect(self._apply_widget_glass)
        self.gui.widgets_changed.connect(self._apply_widget_settings)
        self.gui.speed_test_done.connect(self._on_speed_test)
        self.gui.performance_changed.connect(self._apply_performance)
        self.gui.terminal_rays_changed.connect(self.terminal.reload_background)
        self.gui.uninstall_requested.connect(self.uninstall_app)
        self.gui.files_open_terminal.connect(self._open_terminal_at)
        self.stack.addWidget(self.gui)         # index 1

    # ── switching ─────────────────────────────────────────────────────────────

    def _go_terminal(self):
        self.stack.setCurrentIndex(0)
        self.statusBar().showMessage(f"Terminal Mode  |  ST-SoftwareTool v{APP_VERSION}")
        self.terminal.focus_input()

    def _go_gui(self):
        self.gui.refresh()
        self.stack.setCurrentIndex(1)
        self.statusBar().showMessage(f"GUI Mode  |  ST-SoftwareTool v{APP_VERSION}")

    def _toggle(self):
        if self.stack.currentIndex() == 0:
            self._go_gui()
        else:
            self._go_terminal()

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self._fs_action.setChecked(False)
        else:
            self.showFullScreen()
            self._fs_action.setChecked(True)

    # ── theme ─────────────────────────────────────────────────────────────────

    def _on_settings_applied(self, theme: str, suggestions: bool):
        self._set_theme(theme)
        self.terminal.set_suggestions_enabled(suggestions)

    def _set_theme(self, theme: str):
        self.manager.settings["theme"] = theme
        try:
            self.manager.save()
        except Exception:
            pass
        self.terminal.set_theme(theme)
        self.gui.set_perf_theme(theme)
        self.gui.sync_theme_choice(theme)
        self._apply_theme()

    def _glass_theme(self) -> str:
        """The glass theme in use (Glass or Liquid Glass), else ''."""
        theme = self.manager.settings.get("theme")
        return theme if glass.is_glass(theme) else ''

    def _on_glass_changed(self):
        """Glass Look changed in Settings — restyle live if a glass theme is active."""
        theme = self._glass_theme()
        if theme:
            self._apply_theme()
            # the terminal's prompt is in the button colour: restyle it only when that changed
            # (not on every slider step — it rebuilds its light rays)
            accent = glass.look_accent(glass.look(self.manager.settings, theme), glass.is_dark())
            if accent != getattr(self, '_terminal_accent', None):
                self._terminal_accent = accent
                self.terminal.set_theme(theme, keep_output=True)

    def _on_color_scheme_changed(self, *_):
        # The glass themes follow the system's Light / Dark mode.
        theme = self._glass_theme()
        if theme:
            self._apply_theme()
            self.terminal.set_theme(theme, keep_output=True)
            self.gui.set_perf_theme(theme)

    def _glass_radius_ready(self):
        """macOS: the Blur slider now sets the real blur — restyle with the matching tint."""
        if self._glass_theme():
            self._apply_theme()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ActivationChange, QEvent.WindowStateChange) \
                and self._glass_theme():
            self._backdrop.refresh_radius()      # macOS may have rebuilt the blur

    def paint_glass_backdrop(self, p, widget) -> bool:
        """Glass themes: paint the window's backdrop for the area of `widget` (this window or
        something inside it), in its own coordinates — on Windows the desktop wallpaper,
        frosted, then the tint; on macOS the tint (the system's blur is behind the see-through
        window: Qt never paints a see-through window's own stylesheet background, so the tint
        is painted here). Used by the window itself and by anything drawn over it that must look
        the same (the tab switch animation). False when no glass backdrop is painted."""
        if not (self._win_glass or self._mac_glass):
            return False
        from PySide6.QtCore import QPoint, QRect, QRectF
        from PySide6.QtGui import QLinearGradient
        from ui import win_glass
        lk = glass.look(self.manager.settings, self._glass_theme() or glass.THEME_KEY)
        rect = QRectF(widget.rect())
        if self._win_glass:
            win_glass.paint(p, QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size()), rect,
                            glass.frost(lk['blur']), lk['saturation'] / 100.0)
        top, bottom = glass.window_tint(lk['gloss'], lk['blur'], lk=lk,
                                        radius_control=self._win_glass or self._backdrop.radius_control)
        off = widget.mapTo(self, QPoint(0, 0)) if widget is not self else QPoint(0, 0)
        grad = QLinearGradient(0, -off.y(), 0, self.height() - off.y())   # the window's gradient
        grad.setColorAt(0, top)
        grad.setColorAt(1, bottom)
        p.fillRect(rect, grad)
        return True

    def paintEvent(self, event):
        if self._win_glass or self._mac_glass:
            # Windows: the desktop wallpaper behind the window, frosted, then the tint;
            # macOS: the tint over the system's blur
            from PySide6.QtGui import QPainter
            p = QPainter(self)
            self.paint_glass_backdrop(p, self)
            p.end()
        super().paintEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if self._win_glass:
            self.update()                # the wallpaper behind the window changed

    def showEvent(self, event):
        super().showEvent(event)
        if self._glass_theme() and not self._backdrop.attached:
            self._apply_theme()   # the native backdrop needs an on-screen window

    def _set_glass_qss(self, qss: str) -> None:
        """Restyle only when the stylesheet really changed (restyling every widget is slow;
        Tint, Blur and Saturation are painted / set natively), then repaint the backdrop."""
        if qss != self.styleSheet():
            self.setStyleSheet(qss)
        self.update()

    def _glass_qss(self, lk: dict, native: bool, dark: bool, painted: bool) -> str:
        if lk['theme'] == glass.LIQUID_KEY:
            from . import liquid_glass
            return liquid_glass.build_qss(lk, native, dark, painted_backdrop=painted,
                                          radius_control=self._backdrop.radius_control)
        return glass.build_qss(lk['gloss'], lk['blur'], native, dark, painted_backdrop=painted,
                               radius_control=self._backdrop.radius_control, lk=lk)

    def _apply_theme(self):
        theme = self.manager.settings.get("theme", "win95")
        from . import nav_fx
        # the tab row's glass bubble (Liquid Glass), with its size and zoom from Glass Look
        bubble, zoom = glass.lens_params(glass.look(self.manager.settings, glass.LIQUID_KEY))
        nav_fx.set_liquid(theme == glass.LIQUID_KEY, bubble, zoom)
        QTimer.singleShot(0, self.gui.refit_tabs)       # tab padding may have changed

        if glass.is_glass(theme):
            lk = glass.look(self.manager.settings, theme)
            dark = glass.is_dark()
            if IS_WINDOWS:
                # the frosted wallpaper + tint are painted in paintEvent()
                self._win_glass = True
                self._set_glass_qss(self._glass_qss(lk, True, dark, painted=True))
                return
            native = self._backdrop.apply(True, lk['blur'], dark, glass.native_saturation(lk)) \
                if self.isVisible() else self._glass_native
            # macOS: the tint is painted in paintEvent() over the system's blur
            self._mac_glass = bool(native) and self.testAttribute(Qt.WA_TranslucentBackground)
            self._set_glass_qss(self._glass_qss(lk, native, dark, painted=self._mac_glass))
            return
        self._win_glass = self._mac_glass = False
        self._backdrop.apply(False, 0, True)

        if theme == "dark":
            qss = """
                * { outline: 0; }
                QMainWindow, QDialog, QWidget { background-color: #000000; color: #00ff41; }
                QMenuBar              { background: #0a0a0a; color: #00ff41; border-bottom: 1px solid #1a3a1a; }
                QMenuBar::item:selected { background: #1a3a1a; }
                QMenu                 { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; }
                QMenu::item:selected  { background: #1a3a1a; }
                QStatusBar            { background: #0a0a0a; color: #4a7a4a; font-size: 11px; border-top: 1px solid #1a3a1a; }
                QTabWidget::pane      { background: #000000; border: 1px solid #1a3a1a; }
                QTabBar::tab          { background: #0a0a0a; color: #4a7a4a; border: 1px solid #1a3a1a; padding: 5px 14px; margin-right: 2px; }
                QTabBar::tab:selected { background: #000000; color: #00ff41; border-bottom: 2px solid #00ff41; }
                QTabBar::tab:hover    { color: #00cc33; }
                QGroupBox             { background: #000000; border: 1px solid #1a3a1a; border-radius: 4px; margin-top: 8px; padding-top: 6px; color: #00ff41; font-weight: bold; }
                QGroupBox::title      { subcontrol-origin: margin; left: 8px; color: #00ff41; }
                QListWidget           { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; }
                QListWidget::item:selected { background: #1a3a1a; color: #00ff41; }
                QListWidget::item:hover    { background: #0d1f0d; }
                QTreeWidget           { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; alternate-background-color: #0d0d0d; }
                QTreeWidget::item:selected { background: #1a3a1a; color: #00ff41; }
                QTreeWidget::item:hover    { background: #0d1f0d; }
                QTableView            { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; alternate-background-color: #0d0d0d; gridline-color: #0a0a0a; }
                QTableView::item:selected  { background: #1a3a1a; color: #00ff41; }
                QTableView::item:hover     { background: #0d1f0d; }
                QHeaderView::section  { background: #0d0d0d; color: #4a7a4a; border: 1px solid #1a3a1a; padding: 3px 6px; }
                QTextEdit             { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; }
                QLineEdit             { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; border-radius: 3px; padding: 3px 6px; }
                QLineEdit:focus       { border-color: #00ff41; }
                QLineEdit::placeholder-text { color: #2a5a2a; }
                QPushButton           { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; border-radius: 3px; padding: 4px 12px; }
                QPushButton:hover     { background: #1a3a1a; }
                QPushButton:pressed   { background: #2a4a2a; }
                QPushButton:disabled  { color: #1a2a1a; border-color: #0a1a0a; }
                QComboBox             { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; padding: 3px 6px; }
                QComboBox::drop-down  { border: none; width: 18px; }
                QComboBox QAbstractItemView { background: #0a0a0a; color: #00ff41; border: 1px solid #1a3a1a; selection-background-color: #1a3a1a; }
                QRadioButton          { color: #00ff41; spacing: 6px; background: transparent; }
                QRadioButton::indicator { width: 13px; height: 13px; border: 2px solid #00ff41; border-radius: 7px; background: #0a0a0a; }
                QRadioButton::indicator:checked { background: #00ff41; border-color: #00ff41; }
                QCheckBox             { color: #00ff41; spacing: 6px; background: transparent; }
                QCheckBox::indicator  { width: 14px; height: 14px; border: 2px solid #00ff41; background: #0a0a0a; }
                QCheckBox::indicator:checked { background: #00ff41; border: 2px solid #00cc33; }
                QCheckBox::indicator:disabled { border-color: #1a3a1a; }
                QLabel                { color: #00ff41; background: transparent; }
                QSlider::groove:horizontal { height: 4px; background: #1a3a1a; border-radius: 2px; margin: 5px 0; }
                QSlider::handle:horizontal { background: #00ff41; border: 1px solid #00cc33; width: 14px; height: 14px; border-radius: 7px; margin: -5px 0; }
                QSlider::sub-page:horizontal { background: #00ff41; border-radius: 2px; }
                QSlider::add-page:horizontal { background: #1a3a1a; border-radius: 2px; }
                QSlider::groove:vertical { width: 4px; background: #1a3a1a; border-radius: 2px; margin: 0 5px; }
                QSlider::handle:vertical { background: #00ff41; border: 1px solid #00cc33; width: 14px; height: 14px; border-radius: 7px; margin: 0 -5px; }
                QSlider:disabled { opacity: 0.35; }
                QProgressBar          { background: #0a0a0a; border: 1px solid #1a3a1a; color: #00ff41; text-align: center; border-radius: 2px; }
                QProgressBar::chunk   { background: #00ff41; border-radius: 2px; }
                QSplitter::handle     { background: #1a3a1a; }
                QScrollBar:vertical   { background: #0a0a0a; width: 8px; border: none; }
                QScrollBar::handle:vertical { background: #1a3a1a; border-radius: 4px; min-height: 20px; }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
                QScrollBar:horizontal { background: #0a0a0a; height: 8px; border: none; }
                QScrollBar::handle:horizontal { background: #1a3a1a; border-radius: 4px; }
                QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
                QDialogButtonBox QPushButton { min-width: 70px; }
            """
        elif theme == "dark_bw":
            qss = """
                * { outline: 0; }
                QMainWindow, QDialog, QWidget { background-color: #000000; color: #ffffff; }
                QMenuBar              { background: #0d0d0d; color: #ffffff; border-bottom: 1px solid #333333; }
                QMenuBar::item:selected { background: #333333; }
                QMenu                 { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; }
                QMenu::item:selected  { background: #333333; }
                QStatusBar            { background: #0d0d0d; color: #888888; font-size: 11px; border-top: 1px solid #333333; }
                QTabWidget::pane      { background: #000000; border: 1px solid #333333; }
                QTabBar::tab          { background: #0d0d0d; color: #888888; border: 1px solid #333333; padding: 5px 14px; margin-right: 2px; }
                QTabBar::tab:selected { background: #000000; color: #ffffff; border-bottom: 2px solid #ffffff; }
                QTabBar::tab:hover    { color: #cccccc; }
                QGroupBox             { background: #000000; border: 1px solid #333333; border-radius: 4px; margin-top: 8px; padding-top: 6px; color: #ffffff; font-weight: bold; }
                QGroupBox::title      { subcontrol-origin: margin; left: 8px; color: #ffffff; }
                QListWidget           { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; }
                QListWidget::item:selected { background: #333333; color: #ffffff; }
                QListWidget::item:hover    { background: #1a1a1a; }
                QTreeWidget           { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; alternate-background-color: #111111; }
                QTreeWidget::item:selected { background: #333333; color: #ffffff; }
                QTreeWidget::item:hover    { background: #1a1a1a; }
                QTableView            { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; alternate-background-color: #111111; gridline-color: #0d0d0d; }
                QTableView::item:selected  { background: #333333; color: #ffffff; }
                QTableView::item:hover     { background: #1a1a1a; }
                QHeaderView::section  { background: #111111; color: #888888; border: 1px solid #333333; padding: 3px 6px; }
                QTextEdit             { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; }
                QLineEdit             { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; border-radius: 3px; padding: 3px 6px; }
                QLineEdit:focus       { border-color: #ffffff; }
                QLineEdit::placeholder-text { color: #555555; }
                QPushButton           { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; border-radius: 3px; padding: 4px 12px; }
                QPushButton:hover     { background: #333333; }
                QPushButton:pressed   { background: #444444; }
                QPushButton:disabled  { color: #333333; border-color: #1a1a1a; }
                QComboBox             { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; padding: 3px 6px; }
                QComboBox::drop-down  { border: none; width: 18px; }
                QComboBox QAbstractItemView { background: #0d0d0d; color: #ffffff; border: 1px solid #333333; selection-background-color: #333333; }
                QRadioButton          { color: #ffffff; spacing: 6px; background: transparent; }
                QRadioButton::indicator { width: 13px; height: 13px; border: 2px solid #888888; border-radius: 7px; background: #0d0d0d; }
                QRadioButton::indicator:checked { background: #ffffff; border-color: #ffffff; }
                QCheckBox             { color: #ffffff; spacing: 6px; background: transparent; }
                QCheckBox::indicator  { width: 14px; height: 14px; border: 2px solid #888888; background: #0d0d0d; }
                QCheckBox::indicator:checked { background: #ffffff; border: 2px solid #aaaaaa; }
                QCheckBox::indicator:disabled { border-color: #333333; }
                QLabel                { color: #ffffff; background: transparent; }
                QSlider::groove:horizontal { height: 4px; background: #333333; border-radius: 2px; margin: 5px 0; }
                QSlider::handle:horizontal { background: #888888; border: 1px solid #ffffff; width: 14px; height: 14px; border-radius: 7px; margin: -5px 0; }
                QSlider::sub-page:horizontal { background: #ffffff; border-radius: 2px; }
                QSlider::add-page:horizontal { background: #333333; border-radius: 2px; }
                QSlider::groove:vertical { width: 4px; background: #333333; border-radius: 2px; margin: 0 5px; }
                QSlider::handle:vertical { background: #888888; border: 1px solid #ffffff; width: 14px; height: 14px; border-radius: 7px; margin: 0 -5px; }
                QSlider:disabled { opacity: 0.35; }
                QProgressBar          { background: #0d0d0d; border: 1px solid #333333; color: #ffffff; text-align: center; border-radius: 2px; }
                QProgressBar::chunk   { background: #888888; border-radius: 2px; }
                QSplitter::handle     { background: #333333; }
                QScrollBar:vertical   { background: #0d0d0d; width: 8px; border: none; }
                QScrollBar::handle:vertical { background: #333333; border-radius: 4px; min-height: 20px; }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
                QScrollBar:horizontal { background: #0d0d0d; height: 8px; border: none; }
                QScrollBar::handle:horizontal { background: #333333; border-radius: 4px; }
                QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
                QDialogButtonBox QPushButton { min-width: 70px; }
            """
        elif theme == "light":
            qss = """
                * { outline: 0; }
                QMainWindow, QDialog, QWidget { background-color: #c0c0c0; color: #000000; }
                QMenuBar              { background: #b0b0b0; color: #000000; border-bottom: 1px solid #808080; }
                QMenuBar::item:selected { background: #909090; }
                QMenu                 { background: #b8b8b8; color: #000000; border: 1px solid #808080; }
                QMenu::item:selected  { background: #909090; }
                QStatusBar            { background: #b0b0b0; color: #333333; font-size: 11px; border-top: 1px solid #808080; }
                QTabWidget::pane      { background: #c0c0c0; border: 1px solid #808080; }
                QTabBar::tab          { background: #b0b0b0; color: #444444; border: 1px solid #808080; padding: 5px 14px; margin-right: 2px; }
                QTabBar::tab:selected { background: #c0c0c0; color: #000000; border-bottom: 2px solid #000000; }
                QTabBar::tab:hover    { background: #aaaaaa; }
                QGroupBox             { background: #c0c0c0; border: 1px solid #808080; border-radius: 4px; margin-top: 8px; padding-top: 6px; color: #000000; font-weight: bold; }
                QGroupBox::title      { subcontrol-origin: margin; left: 8px; color: #000000; }
                QListWidget           { background: #d0d0d0; color: #000000; border: 1px solid #808080; }
                QListWidget::item:selected { background: #909090; color: #000000; }
                QListWidget::item:hover    { background: #aaaaaa; }
                QTreeWidget           { background: #d0d0d0; color: #000000; border: 1px solid #808080; }
                QTreeWidget::item:selected { background: #909090; color: #000000; }
                QTreeWidget::item:hover    { background: #aaaaaa; }
                QTableView            { background: #d0d0d0; color: #000000; border: 1px solid #808080; alternate-background-color: #c8c8c8; gridline-color: #b0b0b0; }
                QTableView::item:selected  { background: #909090; color: #000000; }
                QTableView::item:hover     { background: #aaaaaa; }
                QHeaderView::section  { background: #b8b8b8; color: #333333; border: 1px solid #808080; padding: 3px 6px; }
                QTextEdit             { background: #d0d0d0; color: #000000; border: 1px solid #808080; }
                QLineEdit             { background: #d0d0d0; color: #000000; border: 1px solid #808080; border-radius: 3px; padding: 3px 6px; }
                QLineEdit:focus       { border-color: #000000; }
                QPushButton           { background: #b8b8b8; color: #000000; border: 1px solid #808080; border-radius: 3px; padding: 4px 12px; }
                QPushButton:hover     { background: #a8a8a8; }
                QPushButton:pressed   { background: #989898; }
                QPushButton:disabled  { color: #888888; border-color: #aaaaaa; }
                QComboBox             { background: #d0d0d0; color: #000000; border: 1px solid #808080; padding: 3px 6px; }
                QComboBox::drop-down  { border: none; width: 18px; }
                QComboBox QAbstractItemView { background: #d0d0d0; color: #000000; border: 1px solid #808080; selection-background-color: #909090; }
                QRadioButton          { color: #000000; spacing: 6px; background: transparent; }
                QRadioButton::indicator { width: 13px; height: 13px; border: 1px solid #808080; border-radius: 7px; background: #d0d0d0; }
                QRadioButton::indicator:checked { background: #000000; border-color: #000000; }
                QCheckBox             { color: #000000; spacing: 6px; background: transparent; }
                QCheckBox::indicator  { width: 13px; height: 13px; border: 1px solid #808080; background: #d0d0d0; }
                QCheckBox::indicator:checked { background: #000000; }
                QLabel                { color: #000000; background: transparent; }
                QSplitter::handle     { background: #909090; }
                QScrollBar:vertical   { background: #b8b8b8; width: 8px; border: none; }
                QScrollBar::handle:vertical { background: #888888; border-radius: 4px; min-height: 20px; }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
                QScrollBar:horizontal { background: #b8b8b8; height: 8px; border: none; }
                QScrollBar::handle:horizontal { background: #888888; border-radius: 4px; }
                QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
                QDialogButtonBox QPushButton { min-width: 70px; }
            """
        elif theme == "hc":
            qss = """
                * { outline: 0; }
                QMainWindow, QDialog, QWidget { background-color: #000000; color: #ffffff; }
                QMenuBar              { background: #000000; color: #ffff00; border-bottom: 2px solid #ffffff; }
                QMenuBar::item:selected { background: #ffffff; color: #000000; }
                QMenu                 { background: #000000; color: #ffffff; border: 2px solid #ffffff; }
                QMenu::item:selected  { background: #ffffff; color: #000000; }
                QStatusBar            { background: #000000; color: #ffffff; font-size: 11px; border-top: 2px solid #ffffff; }
                QTabWidget::pane      { background: #000000; border: 2px solid #ffffff; }
                QTabBar::tab          { background: #000000; color: #888888; border: 1px solid #ffffff; padding: 5px 14px; margin-right: 2px; }
                QTabBar::tab:selected { background: #000000; color: #ffff00; border-bottom: 3px solid #ffff00; }
                QTabBar::tab:hover    { color: #ffffff; }
                QGroupBox             { background: #000000; border: 2px solid #ffffff; margin-top: 8px; padding-top: 6px; color: #ffff00; font-weight: bold; }
                QGroupBox::title      { subcontrol-origin: margin; left: 8px; color: #ffff00; }
                QListWidget           { background: #000000; color: #ffffff; border: 2px solid #ffffff; }
                QListWidget::item:selected { background: #ffffff; color: #000000; }
                QListWidget::item:hover    { background: #222222; }
                QTreeWidget           { background: #000000; color: #ffffff; border: 2px solid #ffffff; }
                QTreeWidget::item:selected { background: #ffffff; color: #000000; }
                QTreeWidget::item:hover    { background: #222222; }
                QTableView            { background: #000000; color: #ffffff; border: 2px solid #ffffff; alternate-background-color: #111111; gridline-color: #000000; }
                QTableView::item:selected  { background: #ffffff; color: #000000; }
                QTableView::item:hover     { background: #222222; }
                QHeaderView::section  { background: #000000; color: #ffff00; border: 1px solid #ffffff; padding: 3px 6px; }
                QTextEdit             { background: #000000; color: #ffffff; border: 2px solid #ffffff; }
                QLineEdit             { background: #000000; color: #ffffff; border: 2px solid #ffffff; padding: 3px 6px; }
                QLineEdit:focus       { border-color: #ffff00; }
                QPushButton           { background: #000000; color: #ffff00; border: 2px solid #ffffff; padding: 4px 12px; }
                QPushButton:hover     { background: #ffffff; color: #000000; }
                QPushButton:pressed   { background: #ffff00; color: #000000; }
                QPushButton:disabled  { color: #444444; border-color: #444444; }
                QComboBox             { background: #000000; color: #ffffff; border: 2px solid #ffffff; padding: 3px 6px; }
                QComboBox::drop-down  { border: none; width: 18px; }
                QComboBox QAbstractItemView { background: #000000; color: #ffffff; border: 2px solid #ffffff; selection-background-color: #ffffff; selection-color: #000000; }
                QRadioButton          { color: #ffffff; spacing: 6px; background: transparent; }
                QRadioButton::indicator { width: 13px; height: 13px; border: 2px solid #ffffff; border-radius: 7px; background: #000000; }
                QRadioButton::indicator:checked { background: #ffff00; border-color: #ffff00; }
                QCheckBox             { color: #ffffff; spacing: 6px; background: transparent; }
                QCheckBox::indicator  { width: 14px; height: 14px; border: 2px solid #ffffff; background: #000000; }
                QCheckBox::indicator:checked { background: #ffff00; border: 2px solid #ffff00; }
                QCheckBox::indicator:disabled { border-color: #444444; }
                QLabel                { color: #ffffff; background: transparent; }
                QSlider::groove:horizontal { height: 4px; background: #444444; border: 1px solid #ffffff; border-radius: 0; margin: 6px 0; }
                QSlider::handle:horizontal { background: #ffff00; border: 2px solid #ffffff; width: 16px; height: 16px; border-radius: 0; margin: -7px 0; }
                QSlider::sub-page:horizontal { background: #ffffff; }
                QSlider::add-page:horizontal { background: #000000; border: 1px solid #ffffff; }
                QSlider::groove:vertical { width: 4px; background: #444444; border: 1px solid #ffffff; margin: 0 6px; }
                QSlider::handle:vertical { background: #ffff00; border: 2px solid #ffffff; width: 16px; height: 16px; border-radius: 0; margin: 0 -7px; }
                QSlider:disabled { opacity: 0.35; }
                QProgressBar          { background: #000000; border: 2px solid #ffffff; color: #ffffff; text-align: center; }
                QProgressBar::chunk   { background: #ffff00; }
                QSplitter::handle     { background: #ffffff; width: 2px; height: 2px; }
                QScrollBar:vertical   { background: #000000; width: 10px; border: 1px solid #ffffff; }
                QScrollBar::handle:vertical { background: #ffffff; min-height: 20px; }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
                QScrollBar:horizontal { background: #000000; height: 10px; border: 1px solid #ffffff; }
                QScrollBar::handle:horizontal { background: #ffffff; }
                QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
                QDialogButtonBox QPushButton { min-width: 70px; }
            """
        elif theme == "win95":
            qss = """
                * { outline: 0; }
                QMainWindow, QDialog, QWidget { background-color: #c0c0c0; color: #000000; }
                QMenuBar              { background: #c0c0c0; color: #000000; border-bottom: 1px solid #808080; }
                QMenuBar::item:selected { background: #000080; color: #ffffff; }
                QMenu                 { background: #c0c0c0; color: #000000;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #000000; border-bottom: 2px solid #000000; }
                QMenu::item:selected  { background: #000080; color: #ffffff; }
                QMenu::separator      { height: 1px; background: #808080; margin: 2px 6px; }
                QStatusBar            { background: #c0c0c0; color: #000000; border-top: 2px solid #808080; font-size: 11px; }
                QTabWidget::pane      { background: #c0c0c0;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QTabBar::tab          { background: #c0c0c0; color: #000000; padding: 4px 12px; margin-right: 2px;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #808080; border-bottom: none; }
                QTabBar::tab:selected { background: #c0c0c0; color: #000000; margin-bottom: -1px;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #808080; border-bottom: 2px solid #c0c0c0; }
                QTabBar::tab:!selected { margin-top: 2px; background: #b8b8b8; }
                QGroupBox             { background: #c0c0c0; color: #000000; font-weight: bold;
                                        margin-top: 10px; padding-top: 8px;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QGroupBox::title      { subcontrol-origin: margin; left: 8px; background: #c0c0c0; color: #000000; }
                QListWidget           { background: #ffffff; color: #000000;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QListWidget::item:selected { background: #000080; color: #ffffff; }
                QListWidget::item:hover    { background: #dde0ff; }
                QTreeWidget           { background: #ffffff; color: #000000;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QTreeWidget::item:selected { background: #000080; color: #ffffff; }
                QTreeWidget::item:hover    { background: #dde0ff; }
                QTableView            { background: #ffffff; color: #000000;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff;
                                        alternate-background-color: #f0f0f0; gridline-color: #c0c0c0; }
                QTableView::item:selected  { background: #000080; color: #ffffff; }
                QTableView::item:hover     { background: #dde0ff; }
                QHeaderView::section  { background: #c0c0c0; color: #000000; padding: 2px 6px;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QTextEdit             { background: #ffffff; color: #000000;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QLineEdit             { background: #ffffff; color: #000000; padding: 2px 4px;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QLineEdit:focus       { border-color: #000080; }
                QPushButton           { background: #c0c0c0; color: #000000; padding: 3px 10px; min-width: 60px;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QPushButton:hover     { background: #d0d0d0; }
                QPushButton:pressed   { border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QPushButton:disabled  { color: #808080; }
                QComboBox             { background: #ffffff; color: #000000; padding: 2px 4px;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QComboBox::drop-down  { background: #c0c0c0; width: 18px;
                                        border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                        border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QComboBox QAbstractItemView { background: #ffffff; color: #000000; border: 2px solid #808080;
                                             selection-background-color: #000080; selection-color: #ffffff; }
                QRadioButton          { color: #000000; spacing: 6px; background: transparent; }
                QRadioButton::indicator { width: 13px; height: 13px; border: 2px solid #808080; border-radius: 7px; background: #ffffff; }
                QRadioButton::indicator:checked { background: #000000; border-color: #808080; }
                QCheckBox             { color: #000000; spacing: 6px; background: transparent; }
                QCheckBox::indicator  { width: 13px; height: 13px; background: #ffffff;
                                        border-top: 2px solid #808080; border-left: 2px solid #808080;
                                        border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; }
                QCheckBox::indicator:checked { background: #000000; }
                QLabel                { color: #000000; background: transparent; }
                QSplitter::handle     { background: #c0c0c0; border: 1px solid #808080; width: 4px; height: 4px; }
                QScrollBar:vertical   { background: #c0c0c0; width: 16px; border: none; }
                QScrollBar::handle:vertical { background: #c0c0c0; min-height: 20px;
                                             border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                             border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 16px; background: #c0c0c0;
                    border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                    border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: #b0b0b0; }
                QScrollBar:horizontal { background: #c0c0c0; height: 16px; border: none; }
                QScrollBar::handle:horizontal { background: #c0c0c0;
                                               border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                                               border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 16px; background: #c0c0c0;
                    border-top: 2px solid #ffffff; border-left: 2px solid #ffffff;
                    border-right: 2px solid #808080; border-bottom: 2px solid #808080; }
                QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: #b0b0b0; }
                QDialogButtonBox QPushButton { min-width: 70px; }
            """
        else:
            qss = ""

        self.setStyleSheet(qss)

    # ── close / quit ──────────────────────────────────────────────────────────

    def _quit_app(self):
        """Unconditionally quit — bypasses minimize-to-tray."""
        self._force_quit = True
        self.close()

    def closeEvent(self, event):
        # macOS: the red close button sends a spontaneous close; ⌘Q, Dock › Quit and logout
        # ask every window to close programmatically — those must really quit.
        quitting = IS_MAC and not event.spontaneous()
        if not self._force_quit and not quitting and self._keeps_running_when_closed():
            event.ignore()
            self.enter_background()
            if not IS_MAC:
                self._notify(
                    "ST-SoftwareTool",
                    "Running in the background.\n"
                    "Right-click the tray icon to open or exit.",
                    QSystemTrayIcon.Information, 4000,
                )
            elif not self.manager.settings.get('menubar_hint_shown', False):
                self.manager.settings['menubar_hint_shown'] = True
                self._save_settings_quietly()
                self._notify(
                    "ST-SoftwareTool is still running",
                    "It stays in the menu bar (and keeps the desktop widget). Click the ST logo "
                    "at the top for quick stats, or press ⌘Q to quit.",
                    QSystemTrayIcon.Information, 6000,
                )
        else:
            self._do_cleanup()
            event.accept()

    # ── desktop widgets (macOS) ──────────────────────────────────────────────

    @property
    def _perf_widget(self):
        return self._widgets.get('performance')

    def widget_enabled(self, kind: str) -> bool:
        s = self.manager.settings
        if kind == 'performance':
            return bool(s.get('perf_widget', False))
        return bool((s.get('widgets_on') or {}).get(kind, False))

    def _set_perf_widget(self, on: bool):
        """Show or remove the desktop Performance widget and remember the choice."""
        self._set_widget('performance', on)

    def _set_widget(self, kind: str, on: bool):
        """Show or remove one desktop widget and remember the choice."""
        on = bool(on)
        s = self.manager.settings
        if self.widget_enabled(kind) != on:
            if kind == 'performance':
                s['perf_widget'] = on
            else:
                s.setdefault('widgets_on', {})[kind] = on
            self._save_settings_quietly()
        if kind == 'performance':
            if hasattr(self, '_widget_action'):
                self._widget_action.setChecked(on)
            self.gui.set_perf_widget_checked(on)
            if self._popup is not None:
                self._popup.set_widget_checked(on)
        self.gui.set_widget_checked(kind, on)
        if IS_MAC and s.get('start_with_windows', False):
            # At login, start quietly in the menu bar when a widget is on (no window)
            GUIView._set_startup_mac(True, background=self._any_widget_enabled())

        w = self._widgets.get(kind)
        if on and w is None:
            from ui.desktop_widgets import WIDGET_CLASSES
            w = WIDGET_CLASSES[kind]()
            w.open_requested.connect(self._tray_open)
            w.remove_requested.connect(lambda k: self._set_widget(k, False))
            w.edit_requested.connect(self._edit_widgets)
            w.lock_toggled.connect(self._set_widgets_locked)
            w.moved.connect(self._on_widget_moved)
            w.occupied = lambda me=w: [o.home_rect() for o in self._widgets.values()
                                       if o is not me and o.isVisible()]
            if kind in ('performance', 'network'):
                self.gui._perf_worker.perf_ready.connect(w.set_perf)
                if self.gui.last_perf is not None:
                    w.set_perf(self.gui.last_perf)
            if kind == 'performance':
                self.gui._gpu_worker.gpu_ready.connect(w.set_gpu)
                w.set_gpu(self.gui.last_gpu)
            if kind == 'music':
                w.control_requested.connect(self._media_control)
                w.volume_requested.connect(self._media_volume)
            self._widgets[kind] = w
            self._configure_widget(w)
            positions = s.get('widget_pos') or {}
            w.place(positions.get(kind) or (s.get('perf_widget_pos') if kind == 'performance' else None))
            # A saved place on the grid is used exactly as it was left. Only places saved
            # before widgets snapped are moved onto the grid (avoiding Apple's widgets too).
            from ui.desktop_widgets import apple_widget_rects, on_grid, snap
            size = (w.width(), w.height())
            if w.snap_enabled and not on_grid(w.home_rect().topLeft(), size):
                w.move(snap(w.home_rect().topLeft(), size, w.occupied() + apple_widget_rects()))
            w.set_glass(*glass.widget_values(s))
            w.show()
            self._widget_feeds()
        elif not on and w is not None:
            w.dispose()
            w.deleteLater()
            del self._widgets[kind]
            self._widget_feeds()

    def _any_widget_enabled(self) -> bool:
        from ui.desktop_widgets import KINDS
        return any(self.widget_enabled(k) for k in KINDS)

    def _restore_widgets(self):
        from ui.desktop_widgets import KINDS
        for kind in KINDS:
            if self.widget_enabled(kind):
                self._set_widget(kind, True)

    def _configure_widget(self, w):
        """Apply Settings › Widgets & Menu Bar to one widget."""
        s = self.manager.settings
        w.snap_enabled = bool(s.get('widget_snap', True))
        w.set_locked(bool(s.get('widgets_locked', False)))
        if w.kind == 'performance':
            w.configure(s.get('widget_perf_rows', ['cpu', 'ram', 'gpu', 'ssd']),
                        s.get('widget_perf_net', True))
            w.set_logo(self._logo_pixmap())
            w.update()                                   # usage colours may have changed
        elif w.kind == 'clock':
            w.configure(s.get('widget_clock_style', 'digital'), bool(s.get('widget_clock_seconds', False)),
                        bool(s.get('widget_clock_24h', True)), face=s.get('widget_clock_face', 'ticks'),
                        weekday=bool(s.get('widget_clock_weekday', True)),
                        date=bool(s.get('widget_clock_date', True)),
                        tz_id=s.get('widget_clock_tz', '') or '', city=s.get('widget_clock_city', '') or '',
                        time_color=s.get('widget_clock_color', '') or '',
                        accent=s.get('widget_clock_accent', '') or '')
        elif w.kind == 'music':
            w.set_cover(self._music_cover())
        elif w.kind == 'network':
            hist = s.get('speedtest_history') or []
            w.set_speed_test(hist[0] if hist else None)

    def _music_cover(self):
        """Settings › Widgets & Menu Bar › Music & Audio cover: an app icon instead of the
        song's cover, or None (the song's own cover)."""
        from ui import app_icon
        s = self.manager.settings
        choice = s.get('widget_music_cover', 'artwork')
        if choice in app_icon.SPECIALS and not app_icon.special_unlocked(s, choice):
            return None
        if choice not in app_icon.PLAIN + app_icon.SPECIALS:
            return None
        return app_icon.cover_pixmap(choice, s)

    def _apply_widget_settings(self):
        """Settings › Widgets & Menu Bar changed."""
        from ui import usage_colors
        usage_colors.load(self.manager.settings)
        from ui.desktop_widgets import KINDS, snap
        for kind in KINDS:
            if self.widget_enabled(kind) != (kind in self._widgets):
                self._set_widget(kind, self.widget_enabled(kind))
        for w in self._widgets.values():
            was_snapping = w.snap_enabled
            self._configure_widget(w)
            if w.snap_enabled and not was_snapping:
                from ui.desktop_widgets import apple_widget_rects
                w.move(snap(w.home_rect().topLeft(), (w.width(), w.height()),
                            w.occupied() + apple_widget_rects()))
        if self._popup is not None:
            self._popup.apply_sections(self.manager.settings)
            self._popup.set_theme(self.manager.settings.get('popup_theme', 'auto'))
            self._popup.panel.update()

    def _widget_feeds(self):
        """Start / stop the slow updates only the shown widgets need."""
        if not hasattr(self, '_ip_timer'):
            self._ip_timer = QTimer(self)
            self._ip_timer.setInterval(5 * 60 * 1000)
            self._ip_timer.timeout.connect(self._refresh_widget_ips)
            self._music_timer = QTimer(self)
            from ui import perf_mode
            self._music_timer.setInterval(perf_mode.interval(2000))
            self._music_timer.timeout.connect(self._refresh_music)
            self._music_busy = False
        if 'network' in self._widgets:
            if not self._ip_timer.isActive():
                self._ip_timer.start()
                self._refresh_widget_ips()
        else:
            self._ip_timer.stop()
        if 'music' in self._widgets:
            if not self._music_timer.isActive():
                self._music_timer.start()
                self._refresh_music()
        else:
            self._music_timer.stop()

    def _refresh_widget_ips(self):
        from core import sysinfo

        def work():
            sysinfo.snapshot()                 # also refreshes the public IP in the background
            return sysinfo._local_ip(), sysinfo._cache.get('public_ip', (0, None))[1]

        def done(r):
            w = self._widgets.get('network')
            if w is not None and isinstance(r, tuple) and len(r) == 2:
                w.set_ips(*r)
                if not r[1]:
                    QTimer.singleShot(4000, self._refresh_widget_ips)   # public IP still coming
        call_async(self, work, done)

    def _refresh_music(self):
        if self._music_busy or 'music' not in self._widgets:
            return
        self._music_busy = True
        from core import media

        def work():
            asked = time.monotonic()
            return asked, media.now_playing(), media.volume()

        def done(r):
            self._music_busy = False
            w = self._widgets.get('music')
            if w is not None and isinstance(r, tuple) and len(r) == 3:
                asked, np, vol = r
                w.set_now_playing(np, vol, asked)
        call_async(self, work, done)

    def _music_settled(self):
        """A play / pause / next / mute from the widget went through: show the player's state."""
        w = self._widgets.get('music')
        if w is not None:
            w.settled()
        QTimer.singleShot(80, self._refresh_music)

    def _media_control(self, action: str, app: str):
        from core import media

        def done(ok):
            if ok is False and not app and not media.accessibility_allowed():
                self._notify("ST-SoftwareTool — Music & Audio",
                             "To control players like SoundCloud in your browser, allow "
                             "ST-SoftwareTool in System Settings › Privacy & Security › Accessibility.")
            self._music_settled()
        call_async(self, lambda: media.control(action, app or None), done)

    def _media_volume(self, level: int):
        """-1: mute / unmute. 0–100: set the volume — while the slider is dragged only the
        newest level is sent, one at a time, so they arrive in order."""
        from core import media
        if level < 0:
            call_async(self, media.toggle_mute, lambda _r: self._music_settled())
            return
        self._vol_next = level
        if not getattr(self, '_vol_busy', False):
            self._send_volume()

    def _send_volume(self):
        from core import media
        level, self._vol_next = getattr(self, '_vol_next', None), None
        self._vol_busy = level is not None
        if level is not None:
            call_async(self, lambda: media.set_volume(level), lambda _r: self._send_volume())

    def _set_widgets_locked(self, locked: bool):
        """A widget's "Lock Widgets in Place": applies to all of them."""
        self.manager.settings['widgets_locked'] = bool(locked)
        try:
            self.manager.save()
        except Exception:
            pass
        for w in self._widgets.values():
            w.set_locked(locked)
        self.gui.sync_widget_lock(locked)

    def _edit_widgets(self):
        """A widget's "Edit Widgets…": open Settings at the widgets section."""
        self._tray_open()
        self._go_gui()
        self.gui.show_widget_settings()

    def _apply_performance(self, _on: bool = False):
        """Settings › Theme › Performance mode changed: refresh live numbers at its pace."""
        from ui import perf_mode
        self.terminal.refresh_light_rays()         # the rays move only with animations on
        if getattr(self, '_popup_timer', None) is not None:
            self._popup_timer.setInterval(perf_mode.interval(1000))
        if getattr(self, '_music_timer', None) is not None:
            self._music_timer.setInterval(perf_mode.interval(2000))
        if self._popup is not None:
            self._popup._details_timer.setInterval(perf_mode.interval(2000))
        w = self._widgets.get('music')
        if w is not None:
            w._sync_anim()
            w.update()

    def _on_speed_test(self, result: dict):
        w = self._widgets.get('network')
        if w is not None:
            w.set_speed_test(result)

    def _seed_perf(self, panel):
        """Show the latest numbers immediately instead of '—' until the next sample."""
        if self.gui.last_perf is not None:
            panel.set_perf(self.gui.last_perf)
        panel.set_gpu(self.gui.last_gpu)

    def _open_terminal_at(self, folder: str):
        """File Manager › Open in ST Terminal: switch to the terminal, already in that folder."""
        self.terminal.open_folder(folder)
        self._go_terminal()

    def uninstall_app(self):
        """Settings › Delete ST-SoftwareTool (already confirmed): stop everything (the VPN
        restores the network settings), remove the app and its data, and exit without
        writing anything back."""
        from core import uninstall
        self.statusBar().showMessage("Deleting ST-SoftwareTool…")
        QApplication.processEvents()
        try:
            self._do_cleanup()
        except Exception:
            pass
        ok, msg = uninstall.uninstall()
        if not ok:
            QMessageBox.warning(self, "Delete ST-SoftwareTool",
                                msg + "\n\nPlease restart ST-SoftwareTool.")
            return
        if not os.environ.get("ST_SMOKE_UNINSTALL"):
            QMessageBox.information(self, "ST-SoftwareTool deleted", msg + "\n\nGoodbye!")
        os._exit(0)   # no saving on the way out: the data folder is gone on purpose

    def _apply_widget_glass(self):
        """Settings › Glass Look widget sliders moved — restyle the widgets live."""
        for w in self._widgets.values():
            w.set_glass(*glass.widget_values(self.manager.settings))

    def _on_widget_moved(self, kind: str, x: int, y: int):
        self.manager.settings.setdefault('widget_pos', {})[kind] = [x, y]
        self._save_settings_quietly()

    def _save_settings_quietly(self):
        try:
            self.manager.save()
        except Exception:
            pass

    def _do_cleanup(self):
        for w in list(self._widgets.values()):
            w.dispose()
        self._widgets.clear()
        if self._popup is not None:
            self._popup.hide()
        self.gui.cleanup()
        self._scanner.stop()
        self._privacy.shutdown()
        self._tray.hide()

    # ── menu actions ──────────────────────────────────────────────────────────

    def _menu_add_app(self):
        self._go_gui()
        self.gui.tabs.setCurrentIndex(0)
        self.gui._add_app()

    def _menu_scan(self):
        self._go_gui()
        self.gui._scan()

    def _about(self):
        _SHORT = (
            "Built for Windows and macOS, ST-SoftwareTool is a "
            "professional management utility."
        )
        _FULL = (
            "Built for Windows and macOS, ST-SoftwareTool is a professional "
            "management utility. Monitor active hardware via our advanced terminal "
            "or an intuitive GUI. Protect your privacy by blocking unwanted "
            "background app installations. Take complete control of your PC system "
            "and easily uncover hidden files. Secure your data and experience "
            "full control now."
        )

        dlg = QDialog(self)
        dlg.setWindowTitle("About ST-SoftwareTool")
        dlg.setMinimumWidth(460)

        root = QVBoxLayout(dlg)
        root.setSpacing(10)
        root.setContentsMargins(16, 16, 16, 12)

        hdr = QHBoxLayout()
        from core import vault
        _logo = vault.pixmap('STsoftwareterminalLOGO.png.png')
        if not _logo.isNull():
            ico = QLabel()
            ico.setPixmap(_logo.scaled(56, 56, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            hdr.addWidget(ico)
            hdr.addSpacing(10)
        title = QLabel(f"<b>ST-SoftwareTool  v{APP_VERSION}</b>")
        title.setFont(QFont("Segoe UI", 13))
        hdr.addWidget(title)
        hdr.addStretch()
        root.addLayout(hdr)

        short_lbl = QLabel(_SHORT)
        short_lbl.setWordWrap(True)
        root.addWidget(short_lbl)

        full_lbl = QLabel(_FULL)
        full_lbl.setWordWrap(True)
        full_lbl.setVisible(False)
        root.addWidget(full_lbl)

        toggle_btn = QPushButton("See full description")
        toggle_btn.setMinimumWidth(160)

        def _toggle():
            vis = not full_lbl.isVisible()
            full_lbl.setVisible(vis)
            toggle_btn.setText("Hide description" if vis else "See full description")
            dlg.adjustSize()

        toggle_btn.clicked.connect(_toggle)
        root.addWidget(toggle_btn)

        shortcuts = QLabel(
            "<b>Keyboard shortcuts:</b><br>"
            "Ctrl+1  —  Terminal mode<br>"
            "Ctrl+2  —  GUI mode<br>"
            "Ctrl+Tab  —  Toggle mode<br>"
            "Ctrl+N  —  Add app (GUI)<br>"
            "&#8593; / &#8595;  —  Command history (terminal)"
        )
        shortcuts.setTextFormat(Qt.RichText)
        root.addWidget(shortcuts)

        btns = QDialogButtonBox(QDialogButtonBox.Ok)
        btns.accepted.connect(dlg.accept)
        root.addWidget(btns)

        dlg.exec()
