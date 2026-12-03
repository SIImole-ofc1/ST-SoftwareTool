import os
import sys
import subprocess
import threading
try:
    import winreg
except ImportError:          # macOS / Linux
    winreg = None
from typing import Optional
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTabWidget,
    QListWidget, QListWidgetItem, QPushButton, QLabel,
    QLineEdit, QGroupBox, QSplitter, QTextEdit,
    QComboBox, QRadioButton, QButtonGroup, QCheckBox,
    QDialog, QDialogButtonBox, QFormLayout,
    QFileDialog, QMessageBox,
    QTreeWidget, QTreeWidgetItem, QApplication,
    QScrollArea, QTableView, QAbstractItemView, QHeaderView,
    QGridLayout, QSlider, QSpinBox,
)
from PySide6.QtCore import Qt, Signal, QTimer, QThread, QSize
from PySide6.QtGui import QFont, QColor, QBrush, QIcon
from core.device_manager import DeviceManager
from core.performance_monitor import PerformanceMonitor
from core.task_manager import TaskManagerBackend
from ui.async_call import call_async
from ui.graph_widget import UsageGraph
from ui import glass
from ui.task_table import ProcessTableModel, HistoryTableModel, TaskSortProxy
from ui.antivirus_view import AntivirusView
from core.osinfo import IS_MAC, IS_WINDOWS

# Windows-only screens (Windows services, registry tweaks)
if IS_WINDOWS:
    from ui.services_view import ServicesView
    from ui.device_settings_view import DeviceSettingsView
# Advanced Startup and the Tor VPN have a Windows and a macOS backend
if IS_WINDOWS or IS_MAC:
    from ui.startup_view import StartupView
    from ui.vpn_view import VpnView

# (column_index, Qt.SortOrder) pairs used by the sort combo
_TASK_SORT_PROXY = [
    ("Most CPU Usage",  2, Qt.DescendingOrder),
    ("Least CPU Usage", 2, Qt.AscendingOrder),
    ("Most RAM Usage",  3, Qt.DescendingOrder),
    ("Least RAM Usage", 3, Qt.AscendingOrder),
    ("First Started",   6, Qt.AscendingOrder),
    ("Last Started",    6, Qt.DescendingOrder),
    ("Name  A → Z",     0, Qt.AscendingOrder),
    ("By PID",          1, Qt.AscendingOrder),
]


# ── background GPU polling thread ─────────────────────────────────────────────

class _GpuWorker(QThread):
    """Polls GPU utilization in a background thread every 3 s."""
    gpu_ready     = Signal(float)   # -1.0 = not available
    details_ready = Signal(dict)    # GPU details + cpu_temp key, refreshed every 15 s

    def __init__(self, monitor: PerformanceMonitor, parent=None):
        super().__init__(parent)
        self._mon = monitor

    def run(self):
        tick = 0
        while not self.isInterruptionRequested():
            val = self._mon.gpu_percent()
            self.gpu_ready.emit(val if val is not None else -1.0)
            # Every 5 ticks (≈15 s) refresh full details and CPU temp
            if tick % 5 == 0:
                details = self._mon.gpu_details() if val is not None else {}
                details['cpu_temp'] = self._mon.cpu_temp()
                self.details_ready.emit(details)
            tick += 1
            self.msleep(3000)


# ── background task-list polling thread ──────────────────────────────────────

class _TaskWorker(QThread):
    data_ready = Signal(list, list)

    def __init__(self, backend: TaskManagerBackend, parent=None):
        super().__init__(parent)
        self._backend = backend
        self._wake    = threading.Event()
        self._active  = threading.Event()

    def activate(self):
        """Tab became visible — start subprocess and begin streaming data."""
        self._active.set()
        self._wake.set()

    def deactivate(self):
        """Tab hidden — kill subprocess so readline() unblocks immediately."""
        self._active.clear()
        self._backend.stop_monitor()
        self._wake.set()

    def wake_now(self):
        """Refresh button — next line arrives in ≤1.8 s from the subprocess."""
        self._wake.set()

    def run(self):
        while not self.isInterruptionRequested():
            if not self._active.is_set():
                # Parked: wait until activated or interrupted
                self._wake.wait(timeout=60.0)
                self._wake.clear()
                continue

            # Ensure proc_monitor subprocess is running; without one, read_procs() collects
            # in this thread instead (slower, but the list is never left empty)
            if not self._backend.is_alive():
                if not self._backend.start_monitor() and not self._backend.can_read_inline:
                    self._wake.wait(timeout=5.0)
                    self._wake.clear()
                    continue

            # Block here ~1.8 s while proc_monitor collects data.
            # No GIL impact on the main thread — psutil runs in a separate process.
            procs = self._backend.read_procs()
            if procs is not None:
                self.data_ready.emit(procs, self._backend.history())


# ── background perf polling thread (keeps disk/net off the main thread) ───────

class _PerfWorker(QThread):
    perf_ready = Signal(object)   # emits a plain dict

    def __init__(self, monitor: PerformanceMonitor, parent=None):
        super().__init__(parent)
        self._mon = monitor

    def run(self):
        # Warm up rate-based counters on THIS thread so the first real
        # sample has a valid baseline interval
        self._mon.cpu_percent()
        self._mon.network()
        self._mon.disk_io()
        self.msleep(1000)
        while not self.isInterruptionRequested():
            self.perf_ready.emit({
                'cpu':  self._mon.cpu_percent(),
                'freq': self._mon.cpu_freq(),
                'ram':  self._mon.ram(),
                'disk': self._mon.disk_io(),
                'net':  self._mon.network(),
            })
            from ui import perf_mode
            self.msleep(perf_mode.interval(1000))     # Performance mode: every 2 s


# ── background device-load thread ─────────────────────────────────────────────

class _DevWorker(QThread):
    done  = Signal(list)
    error = Signal(str)

    def __init__(self, backend: DeviceManager, parent=None):
        super().__init__(parent)
        self._backend = backend

    def run(self):
        try:
            self.done.emit(self._backend.get_devices())
        except Exception as exc:
            self.error.emit(str(exc))


# ── background app-scan thread ────────────────────────────────────────────────

class _ScanWorker(QThread):
    done  = Signal(list)
    error = Signal(str)

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self._manager = manager

    def run(self):
        try:
            self.done.emit(self._manager.scan_all())
        except Exception as exc:
            self.error.emit(str(exc))


# ── Add-app dialog ────────────────────────────────────────────────────────────

class AddAppDialog(QDialog):
    def __init__(self, categories: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add Application")
        self.setFixedSize(460, 220)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(10)

        self.name_edit = QLineEdit()
        self.path_edit = QLineEdit()
        self.cat_combo = QComboBox()
        self.cat_combo.addItems(sorted(categories))
        self.desc_edit = QLineEdit()

        browse = QPushButton("Browse…")
        browse.setMinimumWidth(80)
        browse.clicked.connect(self._browse)

        path_row = QHBoxLayout()
        path_row.addWidget(self.path_edit)
        path_row.addWidget(browse)

        form.addRow("Name:", self.name_edit)
        form.addRow("Path:", path_row)
        form.addRow("Category:", self.cat_combo)
        form.addRow("Description:", self.desc_edit)
        layout.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Application", "", "Executables (*.exe *.bat *.cmd);;All Files (*)"
        )
        if path:
            self.path_edit.setText(path)
            if not self.name_edit.text():
                self.name_edit.setText(os.path.splitext(os.path.basename(path))[0])

    def values(self) -> dict:
        return {
            "name": self.name_edit.text().strip(),
            "path": self.path_edit.text().strip(),
            "category": self.cat_combo.currentText(),
            "description": self.desc_edit.text().strip(),
        }


# ── Rename dialog ─────────────────────────────────────────────────────────────

class RenameDialog(QDialog):
    def __init__(self, current_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Rename App")
        self.setFixedSize(320, 100)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit(current_name)
        form.addRow("New name:", self.name_edit)
        layout.addLayout(form)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def new_name(self) -> str:
        return self.name_edit.text().strip()


# ── Main GUI view ─────────────────────────────────────────────────────────────

class GUIView(QWidget):
    switch_to_terminal = Signal()
    settings_applied   = Signal(str, bool)  # (theme_key, suggestions_enabled)
    settings_changed   = Signal()            # protection / privacy settings changed
    perf_widget_toggled = Signal(bool)       # macOS: desktop Performance widget on / off
    glass_changed      = Signal()            # gloss / blur slider moved (live preview)
    widget_glass_changed = Signal()          # desktop widget gloss / blur slider moved
    uninstall_requested = Signal()           # Settings › Delete ST-SoftwareTool (confirmed)
    files_open_terminal = Signal(str)        # File Manager › Open in ST Terminal (a folder)
    widgets_changed     = Signal()           # Settings › Widgets & Menu Bar changed
    speed_test_done     = Signal(dict)       # Device Manager › Speed Test finished
    performance_changed = Signal(bool)       # Settings › Theme › Performance mode
    terminal_rays_changed = Signal(str)      # Settings › Terminal › background / movement changed

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.manager          = manager
        self._current_category = "All"
        self._dev_manager     = DeviceManager()
        self._all_devices     = []

        # Task manager
        self._task_backend = TaskManagerBackend()
        self._task_worker  = _TaskWorker(self._task_backend, self)
        self._task_worker.data_ready.connect(self._on_tasks_ready)
        self._task_sorts_pending = 2   # see _on_tasks_ready

        # Performance monitoring
        self._perf      = PerformanceMonitor()
        self._cpu_info  = {}
        self._gpu_info  = {}
        self._gpu_ok    = None   # None=unknown, True/False after first poll

        # Graph widget refs (set by _sub_performance)
        self._g_cpu = self._g_gpu = self._g_ram = None
        self._g_disk = self._g_net_up = self._g_net_down = None

        # Background perf worker — ALL disk/net/cpu calls stay off the main thread
        self._perf_worker = _PerfWorker(self._perf, self)
        self._perf_worker.perf_ready.connect(self._on_perf_ready)

        self._cpu_temp: Optional[float] = None

        # GPU worker thread
        self._gpu_worker = _GpuWorker(self._perf, self)
        self._gpu_worker.gpu_ready.connect(self._on_gpu_ready)
        self._gpu_worker.details_ready.connect(self._on_gpu_details)

        # Latest samples, so the desktop widget and menu-bar popup show numbers right away
        self.last_perf: Optional[dict] = None
        self.last_gpu = -1.0
        self._perf_worker.perf_ready.connect(lambda d: setattr(self, 'last_perf', d))
        self._gpu_worker.gpu_ready.connect(lambda v: setattr(self, 'last_gpu', v))

        # Lazy-loaded tab widgets (created once, reused)
        self._svc_view        = ServicesView(self)       if IS_WINDOWS else None
        self._startup_view    = StartupView(self)        if (IS_WINDOWS or IS_MAC) else None
        self._dev_settings    = DeviceSettingsView(self) if IS_WINDOWS else None
        self._antivirus_view  = AntivirusView(self, settings=self.manager.settings,
                                              save=self._save_settings_quietly)
        self._vpn_view        = VpnView(self)            if (IS_WINDOWS or IS_MAC) else None
        from ui.automation_view import AutomationView
        self._automation_view = AutomationView(self, settings=self.manager.settings,
                                               save=self._save_settings_quietly)
        self._forget_claude()

        self._build_ui()
        self.refresh()

        # Apply saved theme to sidebar immediately
        _saved_theme = self.manager.settings.get("theme", "win95")
        if self._dev_settings is not None:
            self._dev_settings.set_theme(_saved_theme)
        for view in (self._vpn_view, self._antivirus_view):     # their coloured buttons
            if view is not None:
                view.set_theme(_saved_theme)

        if self._perf.available:
            self._cpu_info = self._perf.cpu_info()
            self._perf_worker.start()
            self._gpu_worker.start()

        if self._task_backend.available:
            self._task_worker.start()

        # Animations: sections glide (ui/nav_fx.py), lists scroll (ui/scroll_fx.py) — unless
        # Performance mode is on (ui/perf_mode.py)
        from ui import nav_fx, perf_mode, scroll_fx
        perf_mode.load(self.manager.settings)
        on = perf_mode.animations_on(self.manager.settings)
        scroll_fx.set_enabled(on)
        nav_fx.set_enabled(on)
        QTimer.singleShot(0, self._install_animations)

    def cleanup(self):
        # Stop subprocess first so the background thread unblocks from readline()
        self._task_backend.cleanup()
        for w in (self._perf_worker, self._gpu_worker, self._task_worker):
            if w.isRunning():
                w.requestInterruption()
                if hasattr(w, 'wake_now'):
                    w.wake_now()
                w.wait(5000)
        for view in (self._svc_view, self._startup_view, self._antivirus_view, self._vpn_view,
                     self._automation_view,
                     self._files_view, getattr(self, '_speed_view', None)):
            if view is not None:
                view.cleanup()

    # ── construction ──────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.tabs = QTabWidget()
        # Every tab stays visible however narrow the window is: names are shortened with "…"
        # (the full name shows on hover) instead of scroll arrows hiding tabs
        self.tabs.setUsesScrollButtons(False)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.tabBar().setExpanding(False)
        root.addWidget(self.tabs)

        self.tabs.addTab(self._tab_apps(),        "App Manager")
        self.tabs.addTab(self._tab_pinned(),      "Pinned  ★")
        self.tabs.addTab(self._tab_devices(),     "Device Manager")
        # File Manager: built the first time its tab is opened (keeps start-up fast)
        self._files_page = QWidget()
        _fl = QVBoxLayout(self._files_page)
        _fl.setContentsMargins(0, 0, 0, 0)
        self._files_view = None
        self._files_tab_idx = self.tabs.addTab(self._files_page, "File Manager")
        self._task_tab_idx    = self.tabs.addTab(self._tab_tasks(),    "Task Manager")
        self._svc_tab_idx = self._devsettings_tab_idx = self._startup_tab_idx = -1
        if self._svc_view is not None:
            self._svc_tab_idx = self.tabs.addTab(self._svc_view, "Services")
        self.tabs.addTab(self._tab_settings(),    "Settings")
        self._automation_tab_idx = self.tabs.addTab(self._automation_view, "Automation")
        if self._dev_settings is not None:
            self._devsettings_tab_idx = self.tabs.addTab(self._dev_settings, "Device Settings")
        if self._startup_view is not None:
            self._startup_tab_idx = self.tabs.addTab(self._startup_view, "Advanced Startup")
        self._antivirus_tab_idx = self.tabs.addTab(self._antivirus_view, "AntiVirus")
        if self._vpn_view is not None:
            self.tabs.addTab(self._vpn_view, "VPN")
        self.tabs.currentChanged.connect(self._on_main_tab_changed)
        for i in range(self.tabs.count()):           # the full name, when it's shortened with "…"
            self.tabs.setTabToolTip(i, self.tabs.tabText(i).replace('  ★', ''))
        self._tabs_compact = False
        self._tabs_natural = 0

    # only the padding: a font set here would be drawn at a different size than Qt measures
    # the tab with, and the name would be cut off after all
    def _fit_tabs(self) -> None:
        """When the tab names don't fit the window, the tabs get just as much less padding as
        needed (the same on every tab), so the full names still fit — and Liquid Glass's
        bubble keeps what room there is (only when even the least padding is too wide are
        names shortened with "…"); with room again, the normal look comes back."""
        bar = self.tabs.tabBar()
        room = self.tabs.width() - 6
        if room <= 0:
            return
        if not self._tabs_compact:
            natural = bar.sizeHint().width()
            if natural <= room:
                return
            self._tabs_natural = natural
            self._tabs_compact = True
        elif room >= self._tabs_natural:
            self._tabs_compact = False
            bar.setStyleSheet("")
            self._fit_tabs()                          # the theme may have changed meanwhile
            return
        fm = bar.fontMetrics()
        n = max(1, bar.count())
        names = sum(fm.horizontalAdvance(bar.tabText(i))
                    + (bar.iconSize().width() + 4 if not bar.tabIcon(i).isNull() else 0)
                    for i in range(bar.count()))
        pad = max(3, min(14, (room - names - 4 * n - 4) // (2 * n)))
        for _ in range(8):                            # the theme's own extras: check, shrink
            qss = (f"QTabBar::tab {{ padding-left: {pad}px; padding-right: {pad}px; "
                   f"margin-right: 0px; }}")
            if bar.styleSheet() != qss:
                bar.setStyleSheet(qss)
            if bar.sizeHint().width() <= room or pad <= 3:
                break
            pad -= 1

    def refit_tabs(self) -> None:
        """The theme (or the Liquid Glass bubble size) changed the tabs' padding: measure the
        tab row again and make it compact only if it no longer fits."""
        if not hasattr(self, '_tabs_compact'):
            return
        if self._tabs_compact:
            self._tabs_compact = False
            self.tabs.tabBar().setStyleSheet("")
        self._fit_tabs()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_tabs_compact'):
            self._fit_tabs()

    # ── tab: App Manager ──────────────────────────────────────────────────────

    def _tab_apps(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(6)

        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search:"))
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search applications…")
        self.search_input.textChanged.connect(self._on_search)
        search_row.addWidget(self.search_input)
        layout.addLayout(search_row)

        splitter = QSplitter(Qt.Horizontal)

        left = QGroupBox("Categories")
        ll = QVBoxLayout(left)
        self.cat_list = QListWidget()
        self.cat_list.currentTextChanged.connect(self._on_cat_changed)
        ll.addWidget(self.cat_list)
        splitter.addWidget(left)

        center = QGroupBox("Applications")
        cl = QVBoxLayout(center)
        self.app_list = QListWidget()
        self.app_list.currentItemChanged.connect(self._on_app_sel)
        self.app_list.itemDoubleClicked.connect(self._launch_sel)
        cl.addWidget(self.app_list)
        splitter.addWidget(center)

        right = QGroupBox("Details")
        rl = QVBoxLayout(right)
        self.detail_box = QTextEdit(readOnly=True)
        self.detail_box.setFont(QFont("Consolas", 9))
        rl.addWidget(self.detail_box)
        splitter.addWidget(right)

        splitter.setSizes([150, 320, 200])
        layout.addWidget(splitter, 1)

        bar = QHBoxLayout()
        self.btn_launch = QPushButton("Launch")
        self.btn_add    = QPushButton("Add App…")
        self.btn_remove = QPushButton("Remove")
        self.btn_pin    = QPushButton("Pin  ★")
        self.btn_rename = QPushButton("Rename…")
        self.btn_scan   = QPushButton("Scan System")
        self.btn_term   = QPushButton("Terminal Mode")

        self.btn_launch.clicked.connect(self._launch_sel)
        self.btn_add.clicked.connect(self._add_app)
        self.btn_remove.clicked.connect(self._remove_sel)
        self.btn_pin.clicked.connect(self._toggle_pin)
        self.btn_rename.clicked.connect(self._rename_sel)
        self.btn_scan.clicked.connect(self._scan)
        self.btn_term.clicked.connect(self.switch_to_terminal.emit)

        for b in (self.btn_launch, self.btn_add, self.btn_remove,
                  self.btn_pin, self.btn_rename, self.btn_scan):
            bar.addWidget(b)
        bar.addStretch()
        bar.addWidget(self.btn_term)
        layout.addLayout(bar)
        return tab

    # ── tab: Pinned ───────────────────────────────────────────────────────────

    def _tab_pinned(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(6)

        layout.addWidget(QLabel("Favourite / Pinned Applications"))

        splitter = QSplitter(Qt.Horizontal)

        left = QGroupBox("Pinned Apps")
        ll = QVBoxLayout(left)
        self.pinned_list = QListWidget()
        self.pinned_list.currentItemChanged.connect(self._on_pinned_sel)
        self.pinned_list.itemDoubleClicked.connect(self._launch_pinned)
        ll.addWidget(self.pinned_list)
        splitter.addWidget(left)

        right = QGroupBox("Details")
        rl = QVBoxLayout(right)
        self.pinned_detail = QTextEdit(readOnly=True)
        self.pinned_detail.setFont(QFont("Consolas", 9))
        rl.addWidget(self.pinned_detail)
        right.setFixedWidth(240)
        splitter.addWidget(right)

        layout.addWidget(splitter, 1)

        bar = QHBoxLayout()
        self.btn_launch_pin = QPushButton("Launch")
        self.btn_unpin      = QPushButton("Unpin")
        self.btn_launch_pin.clicked.connect(self._launch_pinned)
        self.btn_unpin.clicked.connect(self._unpin_sel)
        bar.addWidget(self.btn_launch_pin)
        bar.addWidget(self.btn_unpin)
        bar.addStretch()
        layout.addLayout(bar)
        return tab

    # ── tab: Device Manager (outer shell with sub-tabs) ───────────────────────

    def _tab_devices(self) -> QWidget:
        outer = QWidget()
        ol = QVBoxLayout(outer)
        ol.setContentsMargins(4, 4, 4, 4)
        ol.setSpacing(0)

        self._device_inner = QTabWidget()
        self._device_inner.addTab(self._sub_devices(),     "Devices")
        self._device_inner.addTab(self._sub_performance(), "Performance")
        from ui.speedtest_view import SpeedTestView
        self._speed_view = SpeedTestView(self.manager)
        self._speed_view.result_ready.connect(self.speed_test_done.emit)
        self._device_inner.addTab(self._speed_view, "Speed Test")
        ol.addWidget(self._device_inner)
        return outer

    # ── sub-tab: Devices ──────────────────────────────────────────────────────

    def _sub_devices(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # Filter row
        top = QHBoxLayout()
        top.addWidget(QLabel("Filter:"))
        self.dev_filter = QLineEdit()
        self.dev_filter.setPlaceholderText("Filter by name…")
        self.dev_filter.textChanged.connect(self._filter_devices)
        top.addWidget(self.dev_filter)
        self.dev_load_btn = QPushButton("Load Devices")
        self.dev_load_btn.clicked.connect(self._load_devices)
        top.addWidget(self.dev_load_btn)
        layout.addLayout(top)

        # Splitter: tree | details
        splitter = QSplitter(Qt.Horizontal)

        left = QGroupBox("Devices")
        ll = QVBoxLayout(left)
        self.dev_tree = QTreeWidget()
        self.dev_tree.setHeaderLabels(["Device", "Status"])
        self.dev_tree.setColumnWidth(0, 300)
        # Alternating rows disabled — Fusion default turns them bright blue
        # Disable built-in double-click expand so our handler doesn't double-toggle
        self.dev_tree.setExpandsOnDoubleClick(False)
        self.dev_tree.currentItemChanged.connect(self._on_dev_sel)
        self.dev_tree.itemDoubleClicked.connect(self._on_dev_double_click)
        ll.addWidget(self.dev_tree)
        splitter.addWidget(left)

        right = QGroupBox("Details")
        rl = QVBoxLayout(right)
        self.dev_detail = QTextEdit(readOnly=True)
        self.dev_detail.setFont(QFont("Consolas", 9))
        rl.addWidget(self.dev_detail)
        right.setFixedWidth(310)
        splitter.addWidget(right)

        layout.addWidget(splitter, 1)   # stretch=1 → fills all vertical space

        # Bottom bar — always anchored to the very bottom
        bar = QHBoxLayout()
        self.dev_disable_btn = QPushButton("Disable Device")
        self.dev_enable_btn  = QPushButton("Enable Device")
        self.dev_disable_btn.clicked.connect(self._dev_disable)
        self.dev_enable_btn.clicked.connect(self._dev_enable)
        self.dev_disable_btn.setEnabled(False)
        self.dev_enable_btn.setEnabled(False)
        notice = QLabel(
            "Protected devices (CPU, GPU, Monitor, System, Disk) cannot be disabled."
        )
        notice.setStyleSheet("font-size: 10px;")
        notice.setWordWrap(True)                     # wraps instead of forcing the window wide
        bar.addWidget(self.dev_disable_btn)
        bar.addWidget(self.dev_enable_btn)
        bar.addStretch()
        bar.addWidget(notice)
        layout.addLayout(bar)

        return tab

    # ── sub-tab: Performance ──────────────────────────────────────────────────

    def _sub_performance(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(8)

        if not self._perf.available:
            msg = QLabel("Performance monitor is unavailable.\n\nReinstall ST-SoftwareTool to fix this.")
            msg.setAlignment(Qt.AlignCenter)
            msg.setFont(QFont("Consolas", 10))
            layout.addWidget(msg)
            return tab

        if IS_MAC or IS_WINDOWS:
            top = QHBoxLayout()
            self._widget_check = QCheckBox("Show as a widget on the desktop")
            self._widget_check.setToolTip(
                "A live Performance widget that sits on your desktop behind your windows"
                + (", on every Space" if IS_MAC else "") + ".\nIt stays while ST-SoftwareTool "
                "runs — also after you close this window" + (" (ST keeps running in the menu bar)."
                                                              if IS_MAC else " (ST keeps running in the tray)."))
            self._widget_check.setChecked(bool(self.manager.settings.get('perf_widget', False)))
            self._widget_check.toggled.connect(self.perf_widget_toggled.emit)
            top.addWidget(self._widget_check)
            top.addStretch()
            layout.addLayout(top)

        # Row 1: CPU  +  GPU
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        _, self._g_cpu, _ = self._make_perf_card("CPU  Utilization", "#00ff41", row1)
        _, self._g_gpu, _ = self._make_perf_card("GPU  Utilization", "#4488ff", row1)

        # Row 2: RAM  +  Disk I/O
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        _, self._g_ram,  _ = self._make_perf_card("RAM  Usage",  "#ff8844", row2)
        _, self._g_disk, _ = self._make_perf_card("Disk  I/O",   "#ffcc00", row2)

        # Row 3: Network Up  +  Network Down
        row3 = QHBoxLayout()
        row3.setSpacing(8)
        _, self._g_net_up,   _ = self._make_perf_card("Network  Upload",   "#00ccff", row3)
        _, self._g_net_down, _ = self._make_perf_card("Network  Download", "#ff44aa", row3)

        for row in (row1, row2, row3):
            layout.addLayout(row, 1)

        # Apply current theme to freshly created graphs
        current_theme = self.manager.settings.get("theme", "win95")
        self.set_perf_theme(current_theme)

        note = QLabel(
            "Disk scale: 400 MB/s = 100%.  "
            "Network scale: 10 MB/s = 100%.  "
            "GPU updates every ~3 s."
        )
        note.setStyleSheet("font-size: 9px;")
        layout.addWidget(note)
        return tab

    def _make_perf_card(self, title: str, color: str, parent_layout):
        """Adds a metric card (graph + More button) to parent_layout."""
        card = QWidget()
        card.setMinimumHeight(140)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(0, 0, 0, 2)
        cl.setSpacing(2)

        graph = UsageGraph(title, color, card)
        cl.addWidget(graph, 1)

        row = QHBoxLayout()
        row.setContentsMargins(2, 0, 2, 0)
        more_btn = QPushButton("More")
        more_btn.setFixedSize(52, 18)
        more_btn.setStyleSheet("font-size:8px; padding:1px 4px;")
        more_btn.clicked.connect(graph.open_detail)
        row.addStretch()
        row.addWidget(more_btn)
        cl.addLayout(row)

        parent_layout.addWidget(card)
        return card, graph, None

    # ── performance update callbacks ──────────────────────────────────────────

    def _on_perf_ready(self, data: dict):
        """Slot — receives perf data from _PerfWorker (background thread → main thread via Qt signal)."""
        if not self._g_cpu:
            return
        cpu       = data['cpu']
        freq      = data['freq']
        ru, rt, rp = data['ram']
        rd, wd    = data['disk']
        ku, kd    = data['net']

        name = (self._cpu_info.get("name") or "CPU")[:28]
        pc   = self._cpu_info.get("physical", 0)
        lc   = self._cpu_info.get("logical", 0)
        temp_str = f"  |  {self._cpu_temp:.0f}°C" if self._cpu_temp else ""
        self._g_cpu.push(cpu, f"{name}  |  {freq[0]:.1f} GHz  |  {pc}P/{lc}L cores{temp_str}")

        self._g_ram.push(rp, f"{ru:.1f} / {rt:.1f} GB used")

        dpct = min(100.0, (rd + wd) / 4.0)
        self._g_disk.push(dpct, f"R: {self._fmt_mb(rd)}  |  W: {self._fmt_mb(wd)}")

        self._g_net_up.push(min(100.0, ku / 102.4), f"Up:  {self._fmt_kb(ku)}")
        self._g_net_down.push(min(100.0, kd / 102.4), f"Down: {self._fmt_kb(kd)}")

        if self._gpu_ok is False and self._g_gpu.subtitle == "":
            self._g_gpu.subtitle = "GPU data not available on this system"
            self._g_gpu.update()

    def _on_gpu_details(self, d: dict):
        self._gpu_info = d
        self._cpu_temp = d.get('cpu_temp')
        self._show_temp_now(d, self._cpu_temp)

    def _show_temp_now(self, details: dict, cpu_temp) -> None:
        """Settings › Notifications: the temperatures the warning compares with its limit."""
        lbl = getattr(self, 'lbl_temp_now', None)
        if lbl is None:
            return
        parts = []
        for name, value in (('CPU', cpu_temp), ('GPU', (details or {}).get('temp_c'))):
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if 0 < value < 150:
                parts.append(f"{name} {value:.0f} °C")
        if parts:
            lbl.setText("Now: " + "  ·  ".join(parts))
        elif details or cpu_temp is not None:
            lbl.setText("Now: no temperature reading on this computer")
        else:
            lbl.setText("Now: reading…")

    def _on_gpu_ready(self, val: float):
        if not self._g_gpu:
            return
        if val < 0:
            self._gpu_ok = False
            if self._g_gpu.subtitle == "":
                self._g_gpu.subtitle = "GPU data not available"
                self._g_gpu.update()
        else:
            self._gpu_ok = True
            name  = (self._gpu_info.get("name") or "GPU")[:32]
            vram  = self._gpu_info.get("vram_total_gb", 0)
            temp  = self._gpu_info.get("temp_c", 0)
            parts = [name]
            if vram:
                parts.append(f"{vram:.0f} GB VRAM")
            if temp:
                parts.append(f"{temp}°C")
            self._g_gpu.push(val, "  |  ".join(parts))

    def set_perf_widget_checked(self, on: bool):
        """Keep the Performance tab's widget checkbox in step with the View menu / widget."""
        check = getattr(self, '_widget_check', None)
        if check is not None and check.isChecked() != on:
            check.blockSignals(True)
            check.setChecked(on)
            check.blockSignals(False)

    def set_perf_theme(self, theme: str):
        """Propagate a theme change to all live graph widgets and themed sub-views."""
        for g in (self._g_cpu, self._g_gpu, self._g_ram,
                  self._g_disk, self._g_net_up, self._g_net_down):
            if g:
                g.set_theme(theme)
        if self._dev_settings is not None:
            self._dev_settings.set_theme(theme)
        for view in (getattr(self, '_vpn_view', None), getattr(self, '_antivirus_view', None)):
            if view is not None:
                view.set_theme(theme)

    @staticmethod
    def _fmt_mb(mb: float) -> str:
        if mb < 1.0:
            return f"{mb * 1024:.0f} KB/s"
        return f"{mb:.1f} MB/s"

    @staticmethod
    def _fmt_kb(kb: float) -> str:
        from core.performance_monitor import fmt_rate
        return fmt_rate(kb)

    # ── device manager helpers ────────────────────────────────────────────────

    def _load_devices(self):
        if getattr(self, '_dev_worker_active', False):
            return
        self.dev_load_btn.setEnabled(False)
        self.dev_load_btn.setText("Loading…")
        self.dev_filter.setEnabled(False)
        self._dev_worker_active = True
        w = _DevWorker(self._dev_manager, self)
        self._dev_worker_ref = w
        w.done.connect(self._on_devices_loaded)
        w.error.connect(self._on_devices_error)
        w.start()

    def _on_devices_loaded(self, devices: list):
        self._dev_worker_active = False
        self._all_devices = devices
        self._populate_dev_tree(devices)
        self.dev_load_btn.setEnabled(True)
        self.dev_load_btn.setText("Refresh")
        self.dev_filter.setEnabled(True)

    def _on_devices_error(self, msg: str):
        self._dev_worker_active = False
        QMessageBox.critical(self, "Device Manager", msg)
        self.dev_load_btn.setEnabled(True)
        self.dev_load_btn.setText("Refresh")
        self.dev_filter.setEnabled(True)

    def _populate_dev_tree(self, devices):
        self.dev_tree.clear()
        self.dev_detail.clear()
        self.dev_disable_btn.setEnabled(False)
        self.dev_enable_btn.setEnabled(False)

        groups = self._dev_manager.grouped(devices)
        for class_label, devs in groups.items():
            parent = QTreeWidgetItem(self.dev_tree)
            parent.setText(0, f"{class_label}  ({len(devs)})")
            parent.setData(0, Qt.UserRole, None)
            f = parent.font(0)
            f.setBold(True)
            parent.setFont(0, f)

            for dev in devs:
                child = QTreeWidgetItem(parent)
                child.setText(0, dev.name)
                child.setText(1, dev.status_display)
                child.setData(0, Qt.UserRole, dev)
                if dev.protected:
                    child.setForeground(0, QBrush(QColor("#888888")))
                    child.setForeground(1, QBrush(QColor("#888888")))
                elif dev.is_working:
                    child.setForeground(1, QBrush(QColor("#00cc33")))
                elif dev.status == "Error":
                    child.setForeground(1, QBrush(QColor("#ff4444")))
                else:
                    child.setForeground(1, QBrush(QColor("#ffcc00")))

            parent.setExpanded(False)

    def _filter_devices(self, text: str):
        if not self._all_devices:
            return
        q = text.strip().lower()
        filtered = (
            [d for d in self._all_devices if q in d.name.lower()] if q
            else self._all_devices
        )
        self._populate_dev_tree(filtered)

    def _on_dev_double_click(self, item, _col):
        if item.data(0, Qt.UserRole) is None:
            item.setExpanded(not item.isExpanded())

    def _on_dev_sel(self, current, _prev):
        if not current:
            return
        dev = current.data(0, Qt.UserRole)
        if dev is None:
            self.dev_detail.clear()
            self.dev_disable_btn.setEnabled(False)
            self.dev_enable_btn.setEnabled(False)
            return
        self.dev_detail.setPlainText(dev.detail_text())
        can_act = not dev.protected and dev.present
        self.dev_disable_btn.setEnabled(can_act and dev.is_working)
        self.dev_enable_btn.setEnabled(can_act and not dev.is_working)

    def _dev_disable(self):
        item = self.dev_tree.currentItem()
        if not item:
            return
        dev = item.data(0, Qt.UserRole)
        if not dev or dev.protected:
            return
        reply = QMessageBox.warning(
            self, "Disable Device",
            f"Disable '{dev.name}'?\n\nThis may cause the device to stop working immediately.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        ok, msg = self._dev_manager.disable_device(dev.instance_id)
        if ok:
            dev.status = "Unknown"
            item.setText(1, dev.status_display)
            item.setForeground(1, QBrush(QColor("#ffcc00")))
            self.dev_detail.setPlainText(dev.detail_text())
            self.dev_disable_btn.setEnabled(False)
            self.dev_enable_btn.setEnabled(True)
        else:
            QMessageBox.critical(
                self, "Error",
                f"Could not disable device:\n{msg}\n\nTry running as Administrator."
            )

    def _dev_enable(self):
        item = self.dev_tree.currentItem()
        if not item:
            return
        dev = item.data(0, Qt.UserRole)
        if not dev or dev.protected:
            return
        ok, msg = self._dev_manager.enable_device(dev.instance_id)
        if ok:
            dev.status = "OK"
            item.setText(1, dev.status_display)
            item.setForeground(1, QBrush(QColor("#00cc33")))
            self.dev_detail.setPlainText(dev.detail_text())
            self.dev_disable_btn.setEnabled(True)
            self.dev_enable_btn.setEnabled(False)
        else:
            QMessageBox.critical(
                self, "Error",
                f"Could not enable device:\n{msg}\n\nTry running as Administrator."
            )

    # ── tab: Task Manager ─────────────────────────────────────────────────────

    def _tab_tasks(self) -> QWidget:
        outer = QWidget()
        ol = QVBoxLayout(outer)
        ol.setContentsMargins(4, 4, 4, 4)
        ol.setSpacing(0)
        self._task_inner = QTabWidget()
        self._task_inner.addTab(self._sub_task_procs(), "Processes")
        self._task_inner.addTab(self._sub_task_hist(),  "History")
        ol.addWidget(self._task_inner)
        return outer

    def _sub_task_procs(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        if not self._task_backend.available:
            msg = QLabel("Task Manager is unavailable.\n\npsutil could not be loaded.\nTry reinstalling ST-SoftwareTool.")
            msg.setAlignment(Qt.AlignCenter)
            msg.setFont(QFont("Consolas", 10))
            layout.addWidget(msg)
            return tab

        top = QHBoxLayout()
        top.addWidget(QLabel("Filter:"))
        self._task_filter = QLineEdit()
        self._task_filter.setPlaceholderText("Filter by name…")
        self._task_filter.textChanged.connect(self._apply_task_filter)
        top.addWidget(self._task_filter)
        top.addWidget(QLabel("Sort:"))
        self._task_sort_combo = QComboBox()
        for label, _col, _order in _TASK_SORT_PROXY:
            self._task_sort_combo.addItem(label)
        self._task_sort_combo.currentIndexChanged.connect(self._apply_task_sort)
        top.addWidget(self._task_sort_combo)
        self._task_refresh_btn = QPushButton("Refresh")
        self._task_refresh_btn.setMinimumWidth(72)    # (grows to fit the theme: never cut off)
        self._task_refresh_btn.clicked.connect(self._force_refresh_tasks)
        top.addWidget(self._task_refresh_btn)
        layout.addLayout(top)

        # MVC: source model → sort/filter proxy → view
        self._proc_model = ProcessTableModel(self)
        self._proc_proxy = TaskSortProxy(self)
        self._proc_proxy.setDynamicSortFilter(False)   # re-sort only on header click, not on every dataChanged
        self._proc_proxy.setSourceModel(self._proc_model)

        self._proc_view = QTableView()
        self._proc_view.setModel(self._proc_proxy)
        self._proc_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._proc_view.setSelectionMode(QAbstractItemView.SingleSelection)
        self._proc_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._proc_view.setAlternatingRowColors(True)
        self._proc_view.setSortingEnabled(True)
        self._proc_view.setShowGrid(False)
        self._proc_view.verticalHeader().setVisible(False)
        self._proc_view.verticalHeader().setDefaultSectionSize(22)
        hdr = self._proc_view.horizontalHeader()
        hdr.setStretchLastSection(True)
        for col in range(6):
            hdr.setSectionResizeMode(col, QHeaderView.Interactive)
        self._proc_view.setColumnWidth(0, 220)
        self._proc_view.setColumnWidth(1,  60)
        self._proc_view.setColumnWidth(2,  65)
        self._proc_view.setColumnWidth(3,  65)
        self._proc_view.setColumnWidth(4,  80)
        self._proc_view.setColumnWidth(5,  80)
        self._proc_view.selectionModel().selectionChanged.connect(self._on_proc_selection)
        layout.addWidget(self._proc_view, 1)

        self._task_kill_btn  = QPushButton("End Task")
        self._task_kill_btn.setEnabled(False)
        self._task_kill_btn.clicked.connect(self._kill_task)
        self._task_count_lbl = QLabel("Processes: 0")
        bar = QHBoxLayout()
        bar.addWidget(self._task_kill_btn)
        bar.addStretch()
        bar.addWidget(self._task_count_lbl)
        layout.addLayout(bar)

        self._apply_task_sort(0)
        return tab

    def _sub_task_hist(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        if not self._task_backend.available:
            layout.addWidget(QLabel("psutil not available."))
            return tab

        self._hist_model = HistoryTableModel(self)

        self._hist_view = QTableView()
        self._hist_view.setModel(self._hist_model)
        self._hist_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._hist_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._hist_view.setAlternatingRowColors(True)
        self._hist_view.setShowGrid(False)
        self._hist_view.verticalHeader().setVisible(False)
        self._hist_view.verticalHeader().setDefaultSectionSize(22)
        hdr = self._hist_view.horizontalHeader()
        hdr.setStretchLastSection(True)
        for col in range(3):
            hdr.setSectionResizeMode(col, QHeaderView.Interactive)
        self._hist_view.setColumnWidth(0, 240)
        self._hist_view.setColumnWidth(1,  60)
        self._hist_view.setColumnWidth(2,  80)
        layout.addWidget(self._hist_view, 1)

        bar = QHBoxLayout()
        clear_btn = QPushButton("Clear History")
        clear_btn.clicked.connect(self._clear_task_history)
        self._hist_count_lbl = QLabel("Entries: 0")
        bar.addWidget(clear_btn)
        bar.addStretch()
        bar.addWidget(self._hist_count_lbl)
        layout.addLayout(bar)
        return tab

    # ── task manager callbacks ─────────────────────────────────────────────────

    def _on_tasks_ready(self, procs: list, hist: list):
        if hasattr(self, '_proc_model') and hasattr(self, '_task_count_lbl'):
            self._proc_model.set_procs(procs)
            if self._task_sorts_pending > 0 and procs:
                # The proxy doesn't re-sort on its own (rows would jump around), so apply the
                # chosen sort to the first two lists after the tab opens: the first one has
                # 0 % CPU everywhere because CPU use needs two samples.
                self._task_sorts_pending -= 1
                self._apply_task_sort(self._task_sort_combo.currentIndex())
            self._task_count_lbl.setText(f"Processes: {self._proc_proxy.rowCount()}")
        if hasattr(self, '_hist_model') and hasattr(self, '_hist_count_lbl'):
            self._hist_model.set_entries(hist)
            self._hist_count_lbl.setText(f"Entries: {len(hist)}")

    def _on_main_tab_changed(self, idx: int):
        if idx == self._files_tab_idx and self._files_view is None:
            from ui.file_manager import FileManagerView
            self._files_view = FileManagerView(self._files_page)
            self._files_view.open_in_terminal.connect(self.files_open_terminal.emit)
            self._files_page.layout().addWidget(self._files_view)
        if idx == self._task_tab_idx:
            self._task_sorts_pending = 2
            self._task_worker.activate()
        else:
            self._task_worker.deactivate()
        if idx == self._svc_tab_idx and self._svc_view is not None:
            self._svc_view.load_once()
        if idx == self._startup_tab_idx and self._startup_view is not None:
            self._startup_view.scan_once()
        QTimer.singleShot(0, self._install_animations)   # views built since (e.g. File Manager)

    def _on_proc_selection(self, selected, _deselected):
        self._task_kill_btn.setEnabled(bool(selected.indexes()))

    def _apply_task_filter(self):
        if hasattr(self, '_proc_proxy'):
            self._proc_proxy.setFilterFixedString(self._task_filter.text().strip())
            self._task_count_lbl.setText(f"Processes: {self._proc_proxy.rowCount()}")

    def _apply_task_sort(self, idx: int):
        if hasattr(self, '_proc_proxy'):
            _label, col, order = _TASK_SORT_PROXY[idx]
            self._proc_proxy.sort(col, order)

    def _force_refresh_tasks(self):
        self._task_worker.wake_now()

    def _kill_task(self):
        proxy_idx = self._proc_view.currentIndex()
        if not proxy_idx.isValid():
            return
        source_idx = self._proc_proxy.mapToSource(proxy_idx)
        p = self._proc_model.proc_at(source_idx.row())
        if p is None:
            return
        if QMessageBox.warning(
            self, "End Task",
            f"End task '{p.name}'  (PID {p.pid})?\n\nUnsaved work in that process will be lost.",
            QMessageBox.Yes | QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        # Ending can take a few seconds (the process is given time to quit cleanly first),
        # so it runs in the background and the button stays off meanwhile.
        self._task_kill_btn.setEnabled(False)
        call_async(self, lambda: self._task_backend.kill_process(p.pid),
                   lambda res: self._on_task_ended(p.name, p.pid, res, as_admin=False))

    def _on_task_ended(self, name: str, pid: int, res, as_admin: bool):
        ok, err = res
        self._task_kill_btn.setEnabled(bool(self._proc_view.selectionModel().selectedRows()))
        if ok:
            self._task_worker.wake_now()
            return
        if err == "already_gone":
            QMessageBox.information(self, "End Task", "Process has already ended.")
        elif err == "protected":
            QMessageBox.warning(self, "End Task",
                f"'{name}' is a core part of the operating system and can't be ended here.\n\n"
                "Ending it would crash or log out the computer.")
        elif err == "cancelled":
            pass
        elif err == "access_denied" and IS_MAC and not as_admin:
            if QMessageBox.question(
                self, "End Task",
                f"'{name}' belongs to macOS or another user.\n\n"
                "End it with an administrator password?",
                QMessageBox.Yes | QMessageBox.No,
            ) == QMessageBox.Yes:
                self._task_kill_btn.setEnabled(False)
                call_async(self, lambda: self._task_backend.kill_process_as_admin(pid),
                           lambda r: self._on_task_ended(name, pid, r, as_admin=True))
        elif err == "access_denied":
            QMessageBox.critical(self, "End Task",
                "Access denied.\nTry running ST-SoftwareTool as Administrator.")
        else:
            QMessageBox.critical(self, "End Task", f"Could not end '{name}'.\n\n{err}")

    def _clear_task_history(self):
        self._task_backend.clear_history()
        if hasattr(self, '_hist_model'):
            self._hist_model.clear_all()
            self._hist_count_lbl.setText("Entries: 0")

    # ── tab: Settings ─────────────────────────────────────────────────────────

    # Settings sections: (key, name in the sidebar)
    SETTINGS_SECTIONS = (
        ('appearance', 'Appearance'),
        ('widgets', 'Widgets && Menu Bar' if IS_MAC else 'Desktop Widgets'),
        ('notifications', 'Notifications'),
        ('protection', 'Protection && Privacy'),
        ('startup', 'Startup && Terminal'),
        ('categories', 'App Categories'),
        ('homebrew', 'Homebrew'),
        ('delete', 'Delete ST-SoftwareTool'),
    )

    def _tab_settings(self) -> QWidget:
        """Settings: sections in a sidebar on the left (with a search box), the chosen
        section's settings on the right, and Apply Changes always at the bottom."""
        from PySide6.QtWidgets import QStackedWidget
        outer = QWidget()
        root = QVBoxLayout(outer)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        body = QHBoxLayout()
        body.setContentsMargins(10, 10, 10, 6)
        body.setSpacing(10)
        root.addLayout(body, 1)

        side = QVBoxLayout()
        self._settings_search = QLineEdit()
        self._settings_search.setPlaceholderText("Search settings…")
        self._settings_search.setClearButtonEnabled(True)
        self._settings_search.setFixedWidth(210)
        side.addWidget(self._settings_search)
        self._settings_nav = QListWidget()
        self._settings_nav.setFixedWidth(210)
        self._settings_nav.setObjectName("settingsNav")
        side.addWidget(self._settings_nav, 1)
        self._settings_found = QLabel("")
        self._settings_found.setWordWrap(True)
        self._settings_found.setFixedWidth(210)
        self._settings_found.setStyleSheet("font-size: 10px; color: #888888;")
        side.addWidget(self._settings_found)
        body.addLayout(side)

        self._settings_stack = QStackedWidget()
        body.addWidget(self._settings_stack, 1)
        self._settings_pages = {}            # key -> (scroll area, layout of its page)

        def page(key):
            if key not in self._settings_pages:
                scroll = QScrollArea()
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QScrollArea.NoFrame)
                scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)   # fits the width
                inner = QWidget()
                lay = QVBoxLayout(inner)
                lay.setContentsMargins(4, 4, 8, 4)
                lay.setSpacing(14)
                scroll.setWidget(inner)
                self._settings_pages[key] = (scroll, lay)
            return self._settings_pages[key][1]

        def add(key, widget):
            page(key).addWidget(widget)

        # ── Theme ─────────────────────────────────────────────────────────────
        theme_box = QGroupBox("Theme")
        tl = QVBoxLayout(theme_box)
        self.rb_dark    = QRadioButton("Dark  —  Black && Green")
        self.rb_dark_bw = QRadioButton("Dark  —  Black && White")
        self.rb_light   = QRadioButton("Light  —  Black && White")
        self.rb_hc      = QRadioButton("High Contrast")
        self.rb_win95   = QRadioButton("Classic")
        self.rb_glass   = QRadioButton("Glass  —  frosted && glossy, follows Light / Dark mode")
        self.rb_liquid  = QRadioButton(
            "Liquid Glass  —  clear liquid glass: pill buttons, a lens over the tabs, follows "
            "Light / Dark mode")
        bg_theme = QButtonGroup(self)
        for rb in (self.rb_dark, self.rb_dark_bw, self.rb_light, self.rb_hc, self.rb_win95,
                   self.rb_glass, self.rb_liquid):
            bg_theme.addButton(rb)
            tl.addWidget(rb)
        current = self.manager.settings.get("theme", "win95")
        {
            "dark": self.rb_dark, "dark_bw": self.rb_dark_bw,
            "light": self.rb_light, "hc": self.rb_hc, "win95": self.rb_win95,
            glass.THEME_KEY: self.rb_glass, glass.LIQUID_KEY: self.rb_liquid,
        }.get(current, self.rb_dark).setChecked(True)
        # The two go together: Performance mode turns animations off; ticking Animations
        # again leaves Performance mode. Both can always be clicked.
        self.chk_animations = QCheckBox(
            "Animations  —  sections glide in, rows pop in as you scroll, smooth wheel")
        self.chk_animations.setChecked(bool(self.manager.settings.get("animations", True))
                                       and not self.manager.settings.get("performance_mode", False))
        self.chk_animations.toggled.connect(self._toggle_animations)
        tl.addWidget(self.chk_animations)
        self.chk_performance = QCheckBox(
            "Performance mode  —  no animations, live numbers refresh half as often "
            "(smoother on older or busy computers)")
        self.chk_performance.setChecked(bool(self.manager.settings.get("performance_mode", False)))
        self.chk_performance.toggled.connect(self._toggle_performance)
        tl.addWidget(self.chk_performance)
        add('appearance', theme_box)

        # ── App Icon (macOS) ──────────────────────────────────────────────────
        if IS_MAC:
            from ui.app_icon import qicon
            icon_box = QGroupBox("App Icon")
            il = QVBoxLayout(icon_box)
            self.rb_icon_auto  = QRadioButton(
                "Automatic  —  dark when your Mac uses dark icons or Dark Mode")
            self.rb_icon_light = QRadioButton("Light")
            self.rb_icon_dark  = QRadioButton("Dark")
            self.rb_icon_siimole = QRadioButton("SIImole Icon")
            bg_icon = QButtonGroup(self)
            for rb, key in ((self.rb_icon_auto, None), (self.rb_icon_light, 'light'),
                            (self.rb_icon_dark, 'dark'), (self.rb_icon_siimole, 'siimole')):
                bg_icon.addButton(rb)
                row = QHBoxLayout()
                row.setSpacing(8)
                row.addWidget(rb)
                if key:
                    preview = QLabel()
                    preview.setPixmap(qicon(key).pixmap(28, 28))
                    row.addWidget(preview)
                row.addStretch()
                il.addLayout(row)
            # Special icons: locked until their code is typed (Special: the code from the
            # website's Download button; Special 2 and 3: codes handed out elsewhere)
            self.rb_icon_special = QRadioButton("Special")
            self.rb_icon_special2 = QRadioButton("Special 2")
            self.rb_icon_special3 = QRadioButton("Special 3")
            self._special_rows = {}
            for key, rb in (("special", self.rb_icon_special), ("special2", self.rb_icon_special2),
                            ("special3", self.rb_icon_special3)):
                bg_icon.addButton(rb)
                row = QHBoxLayout()
                row.setSpacing(8)
                row.addWidget(rb)
                preview = QLabel()
                row.addWidget(preview)
                row.addStretch()
                il.addLayout(row)
                self._special_rows[key] = (rb, preview)
            self._special_unlock_btn = QPushButton("Unlock a special icon…")
            self._special_unlock_btn.setToolTip("Type a special code to unlock a special icon.")
            self._special_unlock_btn.clicked.connect(self._unlock_special_icon)
            unlock_row = QHBoxLayout()
            unlock_row.addWidget(self._special_unlock_btn)
            unlock_row.addStretch()
            il.addLayout(unlock_row)
            self._refresh_special_icon_row()

            {"light": self.rb_icon_light, "dark": self.rb_icon_dark,
             "siimole": self.rb_icon_siimole,
             "special": self.rb_icon_special, "special2": self.rb_icon_special2,
             "special3": self.rb_icon_special3}.get(
                self.manager.settings.get("app_icon", "auto"), self.rb_icon_auto).setChecked(True)
            for rb, _preview in self._special_rows.values():
                if rb.isChecked() and not rb.isEnabled():
                    self.rb_icon_auto.setChecked(True)
            hint = QLabel("Shown in the Dock, Finder and Launchpad.")
            hint.setStyleSheet("font-size: 10px; color: #888888;")
            il.addWidget(hint)
            add('appearance', icon_box)
        # ── Glass look (Glass theme) ──────────────────────────────────────────
        add('appearance', self._glass_settings_box())

        # ── Widgets & Menu Bar (macOS) / Desktop Widgets (Windows) ────────────
        if IS_MAC or IS_WINDOWS:
            self._widgets_group = self._widgets_box()
            add('widgets', self._widgets_group)

        # ── Homebrew (macOS) ──────────────────────────────────────────────────
        if IS_MAC:
            add('homebrew', self._homebrew_box())

        # ── Default View ──────────────────────────────────────────────────────
        view_box = QGroupBox("Default View on Startup")
        vl = QVBoxLayout(view_box)
        self.rb_term = QRadioButton("Terminal")
        self.rb_gui  = QRadioButton("GUI")
        bg_view = QButtonGroup(self)
        bg_view.addButton(self.rb_term)
        bg_view.addButton(self.rb_gui)
        (self.rb_term if self.manager.settings.get("default_view", "terminal") == "terminal"
         else self.rb_gui).setChecked(True)
        vl.addWidget(self.rb_term)
        vl.addWidget(self.rb_gui)
        add('startup', view_box)

        # ── Terminal ──────────────────────────────────────────────────────────
        terminal_box = QGroupBox("Terminal")
        tbox_l = QVBoxLayout(terminal_box)
        self.chk_suggestions = QCheckBox("Show command suggestions while typing")
        self.chk_suggestions.setChecked(
            self.manager.settings.get("terminal_suggestions", True)
        )
        tbox_l.addWidget(self.chk_suggestions)
        from ui.terminal_widget import background_choice
        kind, motion = background_choice(self.manager.settings)
        bg_grid = QGridLayout()
        bg_grid.setHorizontalSpacing(8)
        bg_grid.addWidget(QLabel("Background behind the terminal:"), 0, 0)
        self.cmb_terminal_bg = QComboBox()
        for label, key in (("Light rays", "light_rays"), ("Prism", "prism"),
                           ("Side rays", "side_rays"), ("None", "none")):
            self.cmb_terminal_bg.addItem(label, key)
        self.cmb_terminal_bg.setCurrentIndex(max(0, self.cmb_terminal_bg.findData(kind)))
        self.cmb_terminal_bg.setToolTip(
            "Light rays: soft light falling from the top.\n"
            "Prism: a glowing prism of rainbow light that slowly turns.\n"
            "Side rays: warm and cool beams shining in from the top-right.\n"
            "None: a plain background.\n"
            "Prism and Side rays are drawn by the graphics chip; without it, the light rays "
            "are shown.")
        bg_grid.addWidget(self.cmb_terminal_bg, 0, 1)
        bg_grid.addWidget(QLabel("Movement:"), 1, 0)
        self.cmb_terminal_motion = QComboBox()
        self.cmb_terminal_motion.addItem("Animated", "animated")
        self.cmb_terminal_motion.addItem("Still (no movement)", "still")
        self.cmb_terminal_motion.setCurrentIndex(max(0, self.cmb_terminal_motion.findData(motion)))
        self.cmb_terminal_motion.setToolTip(
            "Animated: it moves smoothly on its own (it holds still in Performance mode).\n"
            "Still: the same picture without movement — no CPU use.")
        self.cmb_terminal_motion.setEnabled(kind != "none")
        bg_grid.addWidget(self.cmb_terminal_motion, 1, 1)
        bg_grid.setColumnStretch(2, 1)

        def background_changed(_index=None):
            kind = self.cmb_terminal_bg.currentData()
            s = self.manager.settings
            s["terminal_background"] = kind
            s["terminal_bg_motion"] = self.cmb_terminal_motion.currentData()
            s["terminal_rays"] = kind != "none"          # what older versions read
            s.pop("terminal_rays_mode", None)
            self.cmb_terminal_motion.setEnabled(kind != "none")
            self._save_settings_quietly()
            self.terminal_rays_changed.emit(kind)
        self.cmb_terminal_bg.currentIndexChanged.connect(background_changed)
        self.cmb_terminal_motion.currentIndexChanged.connect(background_changed)
        tbox_l.addLayout(bg_grid)
        add('startup', terminal_box)

        # ── Protection & Privacy ──────────────────────────────────────────────
        prot_box = QGroupBox("Protection && Privacy")
        pl = QVBoxLayout(prot_box)

        self.chk_run_background = QCheckBox(
            "Keep ST-SoftwareTool running in the background when window is closed"
        )
        self.chk_run_background.setChecked(
            self.manager.settings.get('run_in_background', False)
        )

        self.chk_start_windows = QCheckBox(
            "Open ST-SoftwareTool automatically when you log in" if IS_MAC
            else "Start ST-SoftwareTool automatically with Windows"
        )
        self.chk_start_windows.setChecked(
            self.manager.settings.get('start_with_windows', False)
        )

        self.chk_auto_block = QCheckBox(
            "Automatically block critical threats detected during scans"
        )
        self.chk_auto_block.setChecked(
            self.manager.settings.get('auto_block_threats', True)
        )

        self.chk_privacy_monitor = QCheckBox(
            "Show popup notification when camera or microphone is turned on"
        )
        self.chk_privacy_monitor.setChecked(
            self.manager.settings.get('monitor_privacy', True)
        )

        self.chk_hourly_scan = QCheckBox(
            "Run automatic virus scan every hour"
        )
        self.chk_hourly_scan.setChecked(
            self.manager.settings.get('hourly_scan', True)
        )

        self.chk_auto_vpn = QCheckBox(
            "Auto-connect VPN (Tor) when ST-SoftwareTool starts"
        )
        self.chk_auto_vpn.setChecked(
            self.manager.settings.get('auto_vpn_startup', False)
        )

        for chk in (self.chk_run_background, self.chk_start_windows,
                    self.chk_auto_block, self.chk_privacy_monitor,
                    self.chk_hourly_scan, self.chk_auto_vpn):
            pl.addWidget(chk)

        add('protection', prot_box)

        # ── Notifications ─────────────────────────────────────────────────────
        add('notifications', self._notifications_box())

        # ── Manage Categories ─────────────────────────────────────────────────
        cat_box = QGroupBox("Manage Categories")
        kal = QVBoxLayout(cat_box)
        self.settings_cat_list = QListWidget()
        kal.addWidget(self.settings_cat_list)
        cat_row = QHBoxLayout()
        self.cat_name_edit = QLineEdit()
        self.cat_name_edit.setPlaceholderText("Category name…")
        btn_add_cat = QPushButton("Add")
        btn_rm_cat  = QPushButton("Remove")
        btn_add_cat.clicked.connect(self._add_category)
        btn_rm_cat.clicked.connect(self._remove_category)
        cat_row.addWidget(self.cat_name_edit)
        cat_row.addWidget(btn_add_cat)
        cat_row.addWidget(btn_rm_cat)
        kal.addLayout(cat_row)
        add('categories', cat_box)

        # ── Delete ST-SoftwareTool ────────────────────────────────────────────
        add('delete', self._uninstall_box())

        for key, label in self.SETTINGS_SECTIONS:
            if key not in self._settings_pages:
                continue                          # nothing in it on this system (e.g. Homebrew)
            scroll, lay = self._settings_pages[key]
            self._fit_settings_page(scroll.widget())
            lay.addStretch()
            self._settings_stack.addWidget(scroll)
            item = QListWidgetItem(label.replace('&&', '&'))
            item.setData(Qt.UserRole, key)
            item.setSizeHint(QSize(200, 34))
            self._settings_nav.addItem(item)
        self._settings_nav.currentRowChanged.connect(self._settings_stack.setCurrentIndex)
        self._settings_nav.setCurrentRow(0)
        self._settings_search.textChanged.connect(self._search_settings)

        bar = QHBoxLayout()
        bar.setContentsMargins(10, 4, 10, 10)
        hint = QLabel("Most settings apply right away; Theme, Startup and Protection settings "
                      "apply with this button.")
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 10px; color: #888888;")
        bar.addWidget(hint, 1)
        btn_apply = QPushButton("Apply Changes")
        btn_apply.setObjectName("primaryButton")   # accent-coloured in the glass theme
        btn_apply.setMinimumHeight(32)
        btn_apply.setMinimumWidth(160)
        btn_apply.clicked.connect(self._apply_settings_btn)
        bar.addWidget(btn_apply)
        root.addLayout(bar)
        return outer

    @staticmethod
    def _fit_settings_page(page: QWidget) -> None:
        """Let a Settings page shrink to the window's width: an option written as
        "Title  —  what it does" keeps the title and gets the explanation as a wrapping line
        under it (a checkbox's own text can't wrap), and long notes wrap."""
        from PySide6.QtWidgets import QAbstractButton, QBoxLayout, QCheckBox, QRadioButton

        def where(widget):
            """(vertical layout, index) of the line that holds `widget`."""
            parent = widget.parentWidget()
            if parent is None or parent.layout() is None:
                return None
            stack = [(parent.layout(), None, None)]
            while stack:
                lay, outer, outer_index = stack.pop()
                for i in range(lay.count()):
                    item = lay.itemAt(i)
                    if item.widget() is widget:
                        if isinstance(lay, QBoxLayout) and lay.direction() in (
                                QBoxLayout.TopToBottom, QBoxLayout.BottomToTop):
                            return lay, i
                        if outer is not None and isinstance(outer, QBoxLayout) and \
                                outer.direction() in (QBoxLayout.TopToBottom, QBoxLayout.BottomToTop):
                            return outer, outer_index
                        return None
                    if item.layout() is not None:
                        stack.append((item.layout(), lay, i))
            return None

        for button in page.findChildren(QAbstractButton):
            if not isinstance(button, (QCheckBox, QRadioButton)):
                continue
            text = button.text()
            if '  —  ' not in text or len(text) < 40:
                continue
            title, desc = text.split('  —  ', 1)
            spot = where(button)
            if spot is None:
                continue
            lay, index = spot
            button.setText(title)
            note = QLabel(desc.replace('&&', '&'))
            note.setWordWrap(True)
            note.setStyleSheet("font-size: 10px; color: #888888;")
            note.setContentsMargins(24, 0, 0, 2)
            lay.insertWidget(index + 1, note)
            button.setToolTip(desc.replace('&&', '&'))
        for label in page.findChildren(QLabel):
            if not label.wordWrap() and len(label.text()) > 45 and '<' not in label.text():
                label.setWordWrap(True)

    def show_settings_section(self, key: str) -> None:
        """Open Settings at a section ('appearance', 'widgets', …)."""
        for i in range(self._settings_nav.count()):
            if self._settings_nav.item(i).data(Qt.UserRole) == key:
                self._settings_nav.setCurrentRow(i)
                return

    def _search_settings(self, text: str) -> None:
        """Search box: the sections whose settings mention the words stay in the list; the
        first one is shown."""
        from PySide6.QtWidgets import QAbstractButton, QGroupBox as _GB
        words = [w for w in text.lower().split() if w]
        first = None
        hits = 0
        for i in range(self._settings_nav.count()):
            item = self._settings_nav.item(i)
            scroll, _lay = self._settings_pages[item.data(Qt.UserRole)]
            if words:
                texts = [item.text()]
                for w in scroll.widget().findChildren(QWidget):
                    if isinstance(w, _GB):
                        texts.append(w.title())
                    elif isinstance(w, (QLabel, QAbstractButton)):
                        texts.append(w.text())
                    elif isinstance(w, QComboBox):
                        texts += [w.itemText(k) for k in range(min(w.count(), 40))]
                blob = ' '.join(texts).replace('&&', '&').lower()
                match = all(word in blob for word in words)
            else:
                match = True
            item.setHidden(not match)
            if match:
                hits += 1
                if first is None:
                    first = i
        if first is not None and (self._settings_nav.currentItem() is None
                                  or self._settings_nav.currentItem().isHidden()):
            self._settings_nav.setCurrentRow(first)
        elif first is not None and words:
            self._settings_nav.setCurrentRow(first)
        self._settings_found.setText('' if not words else
                                     (f"Found in {hits} section{'s' if hits != 1 else ''}" if hits
                                      else "Nothing found — try another word"))

    # Glass Look sliders: (name, title, left end, right end, tooltip). Liquid strength is for
    # Liquid Glass only; Saturation goes to 200%.
    GLASS_LOOK_SLIDERS = (
        ('tint', "Tint", "Clear", "Milky",
         "How strongly the glass is tinted with its colour"),
        ('blur', "Blur", "Clear glass", "Fully frosted",
         "How strongly the desktop behind the window is blurred"),
        ('saturation', "Saturation", "Grey", "Vivid",
         "How colourful the desktop behind the glass looks (100% = as it is)"),
        ('gloss', "Gloss", "Matte", "High shine",
         "How shiny buttons, tabs and panels look"),
        ('round', "Roundness", "Square", "Round",
         "How round buttons, fields and panels are"),
        ('strength', "Liquid strength", "Subtle", "Thick glass",
         "How thick the liquid glass looks: brighter rims, more light and depth"),
        ('bubble', "Bubble size", "Snug", "Roomy",
         "How big the glass bubble on the current tab is (the tabs make room for it)"),
        ('zoom', "Bubble zoom", "None", "Big",
         "How much the bubble magnifies the tab name under it (always within the bubble)"),
    )
    GLASS_LOOK_NAMES = {glass.THEME_KEY: "Glass", glass.LIQUID_KEY: "Liquid Glass"}

    def _glass_settings_box(self) -> QGroupBox:
        """Glass Look: how the Glass and Liquid Glass themes look (button colour, glass colour,
        tint, blur, saturation, gloss, roundness, liquid strength) and the desktop widgets'
        gloss / blur. Everything updates live and is saved right away."""
        from ui.widget_settings import ColorButton
        box = QGroupBox("Glass Look")
        grid = QGridLayout(box)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        native = glass.native_blur_supported()
        blur_works = native or IS_WINDOWS           # a real frosted backdrop behind the window

        # Restyling the whole window is heavy, so slider drags are coalesced.
        def _timer(signal):
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(40)
            t.timeout.connect(signal.emit)
            return t
        self._glass_timer = _timer(self.glass_changed)
        self._widget_glass_timer = _timer(self.widget_glass_changed)
        # Saved shortly after any change — dragging, clicking the track, the keyboard or the
        # scroll wheel (only a drag ends with "released")
        self._look_save_timer = QTimer(self)
        self._look_save_timer.setSingleShot(True)
        self._look_save_timer.setInterval(700)
        self._look_save_timer.timeout.connect(self._save_settings_quietly)

        row = [0]

        def _heading(text: str, reset):
            lbl = QLabel(text)
            lbl.setStyleSheet("font-weight: 600;")
            grid.addWidget(lbl, row[0], 0, 1, 3)
            btn = QPushButton("Reset")
            btn.setToolTip("Back to the default gloss and blur")
            btn.clicked.connect(reset)
            grid.addWidget(btn, row[0], 3)
            row[0] += 1

        def _ends(left, right):
            ends = QHBoxLayout()
            labels = []
            for text, align in ((left, Qt.AlignLeft), (right, Qt.AlignRight)):
                lbl = QLabel(text)
                lbl.setStyleSheet("font-size: 10px;")
                ends.addWidget(lbl, 1, align)
                labels.append(lbl)
            return ends, labels

        def _slider(title, key, value, left, right, tip, timer):
            r = row[0]
            slider = QSlider(Qt.Horizontal)
            slider.setRange(0, 100)
            slider.setSingleStep(5)
            slider.setPageStep(10)
            slider.setValue(value)
            slider.setToolTip(tip)
            pct = QLabel(f"{value}%")
            pct.setMinimumWidth(38)
            pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            ends, _labels = _ends(left, right)

            def _changed(v, k=key, label=pct):
                label.setText(f"{v}%")
                self.manager.settings[k] = v
                timer.start()
                self._look_save_timer.start()

            slider.valueChanged.connect(_changed)
            slider.sliderReleased.connect(self._save_settings_quietly)
            grid.addWidget(QLabel(title), r, 0)
            grid.addWidget(slider, r, 1)
            grid.addWidget(pct, r, 2)
            grid.addLayout(ends, r + 1, 1)
            row[0] += 2
            return slider

        def _hint(text: str):
            lbl = QLabel(text)
            lbl.setWordWrap(True)
            lbl.setStyleSheet("font-size: 10px;")
            grid.addWidget(lbl, row[0], 0, 1, 4)
            row[0] += 1
            return lbl

        # Which theme is being customised: the glass theme in use, else Glass
        theme = self.manager.settings.get("theme")
        self._look_theme = theme if glass.is_glass(theme) else glass.THEME_KEY
        pick = QHBoxLayout()
        pick.setSpacing(6)
        pick.addWidget(QLabel("Customise"))
        group = QButtonGroup(box)
        group.setExclusive(True)
        self._look_buttons = {}
        for key, name in self.GLASS_LOOK_NAMES.items():
            b = QPushButton(name)
            b.setCheckable(True)
            b.setToolTip(f"Change how the {name} theme looks")
            b.clicked.connect(lambda _=False, k=key: self._show_glass_look(k))
            group.addButton(b)
            pick.addWidget(b)
            self._look_buttons[key] = b
        pick.addStretch(1)
        reset = QPushButton("Reset")
        reset.setToolTip("Back to this theme's default look")
        reset.clicked.connect(self._reset_glass)
        pick.addWidget(reset)
        grid.addLayout(pick, row[0], 0, 1, 4)
        row[0] += 1

        # Colours ('' = automatic: the system's accent / the light or dark glass)
        self._look_colors = {}
        for name, title, tip, auto_tip in (
                ('accent', "Button colour",
                 "The colour of the main buttons, the current tab, switches and sliders",
                 "Use the system's accent colour"),
                ('tint_color', "Glass colour",
                 "The colour of the glass itself (the tint over the blurred desktop)",
                 "Clear glass that follows Light / Dark mode")):
            btn = ColorButton('', lambda v, n=name: self._set_look(n, v, save=True), title,
                              allow_auto=True)
            btn.setToolTip(tip)
            auto = QPushButton("Reset")
            auto.setToolTip(f"Back to automatic: {auto_tip[0].lower()}{auto_tip[1:]}")
            auto.clicked.connect(lambda _=False, b=btn: b.set_value('', notify=True))
            line = QHBoxLayout()
            line.addWidget(btn)
            line.addWidget(auto)
            line.addStretch(1)
            grid.addWidget(QLabel(title), row[0], 0)
            grid.addLayout(line, row[0], 1, 1, 3)
            row[0] += 1
            self._look_colors[name] = btn

        # Sliders
        self._look_sliders = {}
        for name, title, left, right, tip in self.GLASS_LOOK_SLIDERS:
            r = row[0]
            slider = QSlider(Qt.Horizontal)
            slider.setRange(0, glass._LOOK_RANGE.get(name, 100))
            slider.setSingleStep(5)
            slider.setPageStep(10)
            slider.setToolTip(tip)
            pct = QLabel()
            pct.setMinimumWidth(38)
            pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            ends, end_labels = _ends(left, right)
            label = QLabel(title)

            def _changed(v, n=name, lbl=pct):
                lbl.setText(f"{v}%")
                self._set_look(n, v)

            slider.valueChanged.connect(_changed)
            slider.sliderReleased.connect(self._save_settings_quietly)
            if name in ('blur', 'saturation') and not blur_works:
                slider.setEnabled(False)       # no frosted desktop behind the window here
            grid.addWidget(label, r, 0)
            grid.addWidget(slider, r, 1)
            grid.addWidget(pct, r, 2)
            grid.addLayout(ends, r + 1, 1)
            row[0] += 2
            self._look_sliders[name] = (slider, pct, [label, slider, pct] + end_labels)
        self._look_hint = _hint("")
        self._show_glass_look(self._look_theme)

        # Desktop widgets (macOS and Windows)
        self.sl_widget_gloss = self.sl_widget_blur = None
        if IS_MAC or IS_WINDOWS:
            grid.setRowMinimumHeight(row[0], 8)
            row[0] += 1
            wg, wb = glass.widget_values(self.manager.settings)
            _heading("Desktop widgets", self._reset_widget_glass)
            self.sl_widget_gloss = _slider(
                "Gloss", "widget_gloss", wg, "Matte", "High shine",
                "How shiny the desktop widget's card and bars look", self._widget_glass_timer)
            self.sl_widget_blur = _slider(
                "Blur", "widget_blur", wb, "Clear glass", "Fully frosted",
                "How strongly the wallpaper behind the widget is blurred",
                self._widget_glass_timer)
            _hint("Turn widgets on in Settings › Widgets. They follow "
                  + ("your Mac's" if IS_MAC else "Windows'") + " Light / Dark mode.")
        return box

    def _show_glass_look(self, theme: str) -> None:
        """Glass Look: show (and edit) the look of `theme` (Glass or Liquid Glass)."""
        self._look_theme = theme if glass.is_glass(theme) else glass.THEME_KEY
        lk = glass.look(self.manager.settings, self._look_theme)
        button = self._look_buttons.get(self._look_theme)
        if button is not None and not button.isChecked():
            button.setChecked(True)
        for name, btn in self._look_colors.items():
            btn.set_value(lk.get(name, ''))
        liquid = self._look_theme == glass.LIQUID_KEY
        for name, (slider, pct, widgets) in self._look_sliders.items():
            value = lk.get(name, 50)
            slider.blockSignals(True)
            slider.setValue(value)
            slider.blockSignals(False)
            pct.setText(f"{value}%")
            for w in widgets:
                w.setVisible(liquid or name not in glass.LIQUID_ONLY)   # Liquid Glass only
        self._update_look_hint()

    def _update_look_hint(self) -> None:
        name = self.GLASS_LOOK_NAMES.get(self._look_theme, "Glass")
        if self.manager.settings.get("theme") == self._look_theme:
            text = "Changes show instantly."
        else:
            text = (f"{name} is not your theme right now: choose it under Theme above (or in "
                    f"View › Themes) to see these changes.")
        if IS_WINDOWS:
            text += (" On Windows the glass shows your desktop wallpaper, frosted, like "
                     "Windows 11's Mica.")
        elif not glass.native_blur_supported():
            text += " Blur and Saturation need macOS or Windows."
        self._look_hint.setText(text)

    def _set_look(self, name: str, value, save: bool = False) -> None:
        """A Glass Look control changed: keep it for the theme being customised and restyle."""
        self.manager.settings[f"{self._look_theme}_{name}"] = value
        if self.manager.settings.get("theme") == self._look_theme:
            self._glass_timer.start()          # (another theme's look shows when it is chosen)
        if save:
            self._save_settings_quietly()
        else:
            self._look_save_timer.start()

    def sync_theme_choice(self, theme: str):
        """Check the Settings radio for a theme chosen elsewhere (menu, terminal), so
        Apply Changes doesn't switch it back."""
        rb = {
            "dark": self.rb_dark, "dark_bw": self.rb_dark_bw, "light": self.rb_light,
            "hc": self.rb_hc, "win95": self.rb_win95, glass.THEME_KEY: self.rb_glass,
            glass.LIQUID_KEY: self.rb_liquid,
        }.get(theme)
        if rb is not None and not rb.isChecked():
            rb.setChecked(True)
        if getattr(self, '_look_hint', None) is not None:
            # Glass Look: customise the glass theme just chosen
            if glass.is_glass(theme):
                self._show_glass_look(theme)
            else:
                self._update_look_hint()

    def _install_animations(self):
        from ui import nav_fx, scroll_fx
        scroll_fx.install_all(self)
        nav_fx.install_all(self)

    def _apply_motion(self):
        from ui import nav_fx, perf_mode, scroll_fx
        perf_mode.load(self.manager.settings)
        effective = perf_mode.animations_on(self.manager.settings)
        scroll_fx.set_enabled(effective)
        nav_fx.set_enabled(effective)
        self._save_settings_quietly()
        self.performance_changed.emit(perf_mode.ON)

    @staticmethod
    def _set_quietly(box, on: bool):
        box.blockSignals(True)
        box.setChecked(on)
        box.blockSignals(False)

    def _toggle_animations(self, on: bool):
        self.manager.settings["animations"] = bool(on)
        if on and self.manager.settings.get("performance_mode"):
            self.manager.settings["performance_mode"] = False      # animations back: no longer
            self._set_quietly(self.chk_performance, False)          # in Performance mode
        self._apply_motion()

    def _toggle_performance(self, on: bool):
        self.manager.settings["performance_mode"] = bool(on)
        # the Animations box shows what you get: off in Performance mode, your choice otherwise
        self._set_quietly(self.chk_animations,
                          False if on else bool(self.manager.settings.get("animations", True)))
        self._apply_motion()

    SPECIAL_ICON_NAMES = {"special": "Special", "special2": "Special 2", "special3": "Special 3"}

    def _refresh_special_icon_row(self):
        from ui.app_icon import needs_code_again, qicon, special_unlocked
        names = self.SPECIAL_ICON_NAMES
        locked_hint = {"special": "Locked — get the code from the Download button on the website",
                       "special2": "Locked — needs its own special code",
                       "special3": "Locked — needs its own special code"}
        any_locked = False
        for key, (rb, preview) in self._special_rows.items():
            unlocked = special_unlocked(self.manager.settings, key)
            any_locked |= not unlocked
            rb.setEnabled(unlocked)
            preview.setEnabled(unlocked)
            if unlocked:
                rb.setText(names[key])
                preview.setStyleSheet("")
                preview.setPixmap(qicon(key, self.manager.settings).pixmap(28, 28))
            else:
                rb.setText(f"{names[key]}  🔒")
                preview.setText("Type your code once more to use it again"
                                if needs_code_again(self.manager.settings, key) else locked_hint[key])
                preview.setStyleSheet("font-size: 10px;")
        self._special_unlock_btn.setVisible(any_locked)

    def _unlock_special_icon(self):
        from PySide6.QtWidgets import QInputDialog, QLineEdit
        from ui.app_icon import unlock
        code, ok = QInputDialog.getText(
            self, "Unlock a special icon",
            "Type your special code (for example the one you get when you\n"
            "press Download on st-softwaretool.pages.dev):", QLineEdit.Normal, "")
        if not ok or not code.strip():
            return
        which = unlock(self.manager.settings, code)
        if not which:
            QMessageBox.warning(self, "Unlock a special icon",
                                "That code isn't right. Check it and try again.")
            return
        self._refresh_special_icon_row()
        self._special_rows[which][0].setChecked(True)
        self.manager.settings["app_icon"] = which
        self._save_settings_quietly()
        self.settings_changed.emit()          # shows the special icon right away
        name = self.SPECIAL_ICON_NAMES.get(which, "Special")
        QMessageBox.information(self, f"{name} icon unlocked",
                                f"🎉  Gift claimed! The {name} icon is now your app icon.\n"
                                "You can switch icons any time in Settings › App Icon.")

    # ── Settings › Widgets & Menu Bar ─────────────────────────────────────────

    POPUP_SECTIONS = (('bars', 'Usage bars (CPU, RAM, GPU, SSD)'), ('netline', 'Network speed line'),
                      ('cores', 'CPU cores & load'), ('memory', 'Memory'), ('disk', 'Disk'),
                      ('network', 'Network addresses'), ('battery', 'Battery'),
                      ('top', 'Busiest apps'), ('system', 'macOS version & uptime'),
                      ('vpn', 'VPN'), ('widgets', 'Widget switch'))

    def _widgets_box(self) -> QWidget:
        """Settings › Widgets: one box per part — the desktop widgets, the Performance, Clock
        and Music & Audio widgets, and (macOS) the menu-bar panel. Every change is saved and
        applied right away."""
        from ui.desktop_widgets import KINDS, TITLES, ClockWidget
        s = self.manager.settings
        from ui import widget_settings as ws
        holder = QWidget()
        outer = QVBoxLayout(holder)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(14)

        def commit():
            self._save_settings_quietly()
            self.widgets_changed.emit()

        def changed(fn):
            def handler(*_):
                fn()
                self._save_settings_quietly()
                self.widgets_changed.emit()
            return handler

        def group(title, hint=''):
            box = QGroupBox(title)
            v = QVBoxLayout(box)
            v.setSpacing(6)
            if hint:
                lbl = QLabel(hint)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("font-size: 10px; color: #888888;")
                v.addWidget(lbl)
            outer.addWidget(box)
            return box, v

        def flow(v, widgets):
            row = QHBoxLayout()
            for w in widgets:
                row.addWidget(w)
            row.addStretch()
            v.addLayout(row)

        # ── which widgets are on ──
        _box, v = group("Desktop Widgets",
                        "On your desktop, on Apple's widget grid, below every window." if IS_MAC else
                        "On your desktop, below every window. Right-click a widget for its options.")
        self._widget_checks = {}
        on = s.get('widgets_on') or {}
        for kind in KINDS:
            c = QCheckBox(TITLES[kind].replace('&', '&&'))  # "Music & Audio", not "Music _Audio"
            c.setChecked(bool(s.get('perf_widget', False)) if kind == 'performance' else bool(on.get(kind)))
            c.toggled.connect(changed(lambda k=kind, c=c: self._store_widget_on(k, c.isChecked())))
            self._widget_checks[kind] = c
        flow(v, self._widget_checks.values())
        self.chk_widget_snap = QCheckBox("Snap widgets to the desktop grid, like Apple's widgets" if IS_MAC
                                         else "Snap widgets to a grid on the desktop")
        self.chk_widget_snap.setChecked(bool(s.get('widget_snap', True)))
        self.chk_widget_snap.toggled.connect(changed(lambda: s.__setitem__('widget_snap', self.chk_widget_snap.isChecked())))
        v.addWidget(self.chk_widget_snap)
        self.chk_widget_lock = QCheckBox("Lock widgets in place (they can't be dragged)")
        self.chk_widget_lock.setChecked(bool(s.get('widgets_locked', False)))
        self.chk_widget_lock.toggled.connect(changed(lambda: s.__setitem__('widgets_locked', self.chk_widget_lock.isChecked())))
        v.addWidget(self.chk_widget_lock)

        # ── Performance ──
        _box, v = group("Performance Widget")
        rows = s.get('widget_perf_rows', ['cpu', 'ram', 'gpu', 'ssd'])
        self._perf_row_checks = {}
        for key, label in (('cpu', 'CPU'), ('ram', 'RAM'), ('gpu', 'GPU'), ('ssd', 'SSD')):
            c = QCheckBox(label)
            c.setChecked(key in rows)
            c.toggled.connect(changed(self._store_perf_rows))
            self._perf_row_checks[key] = c
        self.chk_widget_net = QCheckBox("Network speed")
        self.chk_widget_net.setChecked(bool(s.get('widget_perf_net', True)))
        self.chk_widget_net.toggled.connect(changed(lambda: s.__setitem__('widget_perf_net', self.chk_widget_net.isChecked())))
        lbl = QLabel("Shows:")
        flow(v, [lbl] + list(self._perf_row_checks.values()) + [self.chk_widget_net])
        lbl = QLabel("Bar colours" + ("  —  also in the menu-bar panel" if IS_MAC else ""))
        lbl.setStyleSheet("font-weight: 600;")
        v.addWidget(lbl)
        v.addLayout(ws.usage_colors_row(s, commit))

        # ── Clock ──
        _box, v = group("Clock Widget")
        look_row = QHBoxLayout()
        look_row.addWidget(QLabel("Look"))
        self.cmb_clock_look = QComboBox()
        for key, label in ClockWidget.LOOKS:
            self.cmb_clock_look.addItem(label, key)
        self.cmb_clock_look.setCurrentIndex(max(0, self.cmb_clock_look.findData(s.get('widget_clock_style', 'digital'))))
        self.cmb_clock_look.setToolTip("How the clock looks — Digital, Bold ring, Flip, Neon, Retro LCD, "
                                       "Minimal, In words, Dots or Analog")
        self.cmb_clock_look.currentIndexChanged.connect(changed(lambda: s.__setitem__(
            'widget_clock_style', self.cmb_clock_look.currentData())))
        look_row.addWidget(self.cmb_clock_look)
        self.chk_clock_seconds = QCheckBox("Seconds")
        self.chk_clock_seconds.setChecked(bool(s.get('widget_clock_seconds', False)))
        self.chk_clock_seconds.toggled.connect(changed(lambda: s.__setitem__('widget_clock_seconds', self.chk_clock_seconds.isChecked())))
        self.chk_clock_24h = QCheckBox("24-hour")
        self.chk_clock_24h.setChecked(bool(s.get('widget_clock_24h', True)))
        self.chk_clock_24h.toggled.connect(changed(lambda: s.__setitem__('widget_clock_24h', self.chk_clock_24h.isChecked())))
        look_row.addSpacing(10)
        look_row.addWidget(self.chk_clock_seconds)
        look_row.addWidget(self.chk_clock_24h)
        look_row.addStretch()
        v.addLayout(look_row)
        for row in ws.clock_rows(s, commit):
            v.addLayout(row)

        # ── Music & Audio ──
        _box, v = group("Music && Audio Widget",
                        "Works with Apple Music and Spotify (macOS asks once to let ST-SoftwareTool "
                        "control them). For players in a browser, like SoundCloud, its buttons act "
                        "as media keys." if IS_MAC else
                        "Shows what Windows' media controls show — Spotify, YouTube or SoundCloud "
                        "in your browser, Media Player and more — and controls it.")
        v.addLayout(ws.music_cover_row(s, commit))

        # ── menu-bar panel (macOS) ──
        if IS_MAC:
            _box, v = group("Menu-Bar Panel", "What opens when you click ST's icon in the menu bar.")
            v.addLayout(ws.panel_theme_row(s, commit))
            shown = s.get('popup_sections') or [k for k, _ in self.POPUP_SECTIONS]
            self._popup_checks = {}
            grid = QGridLayout()
            lbl = QLabel("Shows:")
            v.addWidget(lbl)
            for i, (key, label) in enumerate(self.POPUP_SECTIONS):
                c = QCheckBox(label.replace('&', '&&'))         # a lone & would underline a letter
                c.setChecked(key in shown)
                c.toggled.connect(changed(self._store_popup_sections))
                self._popup_checks[key] = c
                grid.addWidget(c, i // 2, i % 2)           # two columns: fits narrow windows
            v.addLayout(grid)
        return holder

    def _notifications_box(self) -> QGroupBox:
        """Which popups ST shows, and the temperature limit. Saved as soon as it changes
        (main_window.notify_event reads these keys each time)."""
        s = self.manager.settings
        box = QGroupBox("Notifications")
        v = QVBoxLayout(box)
        v.setSpacing(6)

        def check(text: str, key: str) -> QCheckBox:
            c = QCheckBox(text)
            c.setChecked(bool(s.get(key, True)))

            def toggled(on, k=key):
                s[k] = bool(on)
                self._save_settings_quietly()
            c.toggled.connect(toggled)
            v.addWidget(c)
            return c

        self.chk_notify_scan = check("AntiVirus scan started and finished", 'notify_scan')
        self.chk_notify_vpn = check(
            "VPN connected, disconnected, dropped by itself or failed to connect", 'notify_vpn')

        temp_row = QHBoxLayout()
        temp_row.setSpacing(6)
        self.chk_notify_temp = QCheckBox("Warn when the CPU or GPU gets hotter than")
        self.chk_notify_temp.setChecked(bool(s.get('notify_temp', True)))
        self.spin_temp_limit = QSpinBox()
        self.spin_temp_limit.setRange(50, 110)
        self.spin_temp_limit.setSingleStep(1)
        self.spin_temp_limit.setSuffix(" °C")
        try:
            limit = int(s.get('temp_limit_c', 90))
        except (TypeError, ValueError):
            limit = 90
        self.spin_temp_limit.setValue(limit)
        self.spin_temp_limit.setEnabled(self.chk_notify_temp.isChecked())
        self.spin_temp_limit.setToolTip(
            "Most processors slow themselves down at around 95–105 °C. "
            "90 °C gives a warning before that.")

        def temp_toggled(on):
            s['notify_temp'] = bool(on)
            self.spin_temp_limit.setEnabled(bool(on))
            self._save_settings_quietly()

        def limit_changed(value):
            s['temp_limit_c'] = int(value)
            self._save_settings_quietly()

        self.chk_notify_temp.toggled.connect(temp_toggled)
        self.spin_temp_limit.valueChanged.connect(limit_changed)
        temp_row.addWidget(self.chk_notify_temp)
        temp_row.addWidget(self.spin_temp_limit)
        self.lbl_temp_now = QLabel("Now: reading…")
        self.lbl_temp_now.setStyleSheet("color: #888888;")
        temp_row.addSpacing(8)
        temp_row.addWidget(self.lbl_temp_now)
        temp_row.addStretch()
        v.addLayout(temp_row)
        self._show_temp_now(self._gpu_info, self._cpu_temp)

        hint = QLabel(
            "Notifications pop up in the top-right corner of your screen, above all windows, "
            "and close after a few seconds; click one to open ST. The temperature is "
            "checked every 15 seconds (Apple Silicon Macs)." if IS_MAC else
            "Notifications pop up in the bottom-right corner of your screen, above all "
            "windows, and close after a few seconds; click one to open ST. The temperature "
            "is checked every 15 seconds; the CPU reading depends on your PC reporting it, "
            "the GPU reading needs an NVIDIA graphics card.")
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 10px; color: #888888;")
        v.addWidget(hint)

        test_row = QHBoxLayout()
        btn_test = QPushButton("Show a test notification")
        btn_test.clicked.connect(self._test_notification)
        test_row.addWidget(btn_test)
        test_row.addStretch()
        v.addLayout(test_row)
        return box

    def _test_notification(self):
        mw = self.window()
        if hasattr(mw, 'test_notification'):
            mw.test_notification()

    def _store_widget_on(self, kind: str, on: bool):
        if kind == 'performance':
            self.manager.settings['perf_widget'] = on
        else:
            self.manager.settings.setdefault('widgets_on', {})[kind] = on

    def _store_perf_rows(self):
        self.manager.settings['widget_perf_rows'] = [k for k, c in self._perf_row_checks.items()
                                                     if c.isChecked()]

    def _store_popup_sections(self):
        self.manager.settings['popup_sections'] = [k for k, c in self._popup_checks.items()
                                                   if c.isChecked()]

    def set_widget_checked(self, kind: str, on: bool):
        """Keep Settings in step when a widget is added / removed elsewhere."""
        c = getattr(self, '_widget_checks', {}).get(kind)
        if c is not None and c.isChecked() != on:
            c.blockSignals(True)
            c.setChecked(on)
            c.blockSignals(False)

    def sync_widget_lock(self, locked: bool):
        """Keep Settings in step when a widget's menu locks / unlocks them."""
        c = getattr(self, 'chk_widget_lock', None)
        if c is not None and c.isChecked() != locked:
            c.blockSignals(True)
            c.setChecked(locked)
            c.blockSignals(False)

    def show_widget_settings(self):
        """Open Settings at Widgets (& Menu Bar)."""
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i) == "Settings":
                self.tabs.setCurrentIndex(i)
                self.show_settings_section('widgets')
                break

    def _homebrew_box(self) -> QGroupBox:
        box = QGroupBox("Homebrew")
        hl = QVBoxLayout(box)
        row = QHBoxLayout()
        self._brew_status = QLabel()
        self._brew_status.setWordWrap(True)
        self._brew_btn = QPushButton()
        self._brew_btn.clicked.connect(self._on_brew_button)
        row.addWidget(self._brew_status, 1)
        row.addWidget(self._brew_btn)
        hl.addLayout(row)
        hint = QLabel("The package manager for macOS. Use it from the ST terminal: "
                      "brew install git, brew install --cask firefox, brew upgrade …")
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 10px;")
        hl.addWidget(hint)
        self._refresh_brew_status()
        return box

    def _refresh_brew_status(self):
        from core import homebrew
        if homebrew.is_installed():
            path = homebrew.brew_path()
            self._brew_status.setText(f"✓  Homebrew  —  {path}")
            self._brew_btn.setText("Open in Terminal")

            def show(ver):                      # `brew --version` is slow: off the UI thread
                if isinstance(ver, str) and ver:
                    self._brew_status.setText(f"✓  {ver}  —  {path}")
            call_async(self, homebrew.version, show)
        else:
            self._brew_status.setText("Homebrew is not installed on this Mac.")
            self._brew_btn.setText("Install Homebrew…")

    def _on_brew_button(self):
        from core import homebrew
        if homebrew.is_installed():
            self.switch_to_terminal.emit()
            return
        from ui.homebrew_ui import install_homebrew
        self._brew_btn.setEnabled(False)
        install_homebrew(self.window(), on_done=lambda ok: (
            self._brew_btn.setEnabled(True), self._refresh_brew_status()))

    def _uninstall_box(self) -> QGroupBox:
        from core import uninstall
        box = QGroupBox("Delete ST-SoftwareTool")
        ul = QHBoxLayout(box)
        what = ("Removes the app, its settings and all its data from this "
                + ("Mac (the app goes to the Trash)." if IS_MAC else "computer."))
        lbl = QLabel(what if uninstall.can_uninstall() else
                     "This copy runs from source code — there is no installed app to delete.")
        lbl.setWordWrap(True)
        btn = QPushButton("Delete ST-SoftwareTool…")
        btn.setObjectName("dangerButton")
        btn.setStyleSheet("QPushButton#dangerButton:enabled { color: #ff453a; font-weight: 600; }")
        btn.setEnabled(uninstall.can_uninstall())
        btn.clicked.connect(self._confirm_uninstall)
        ul.addWidget(lbl, 1)
        ul.addWidget(btn)
        return box

    def _confirm_uninstall(self):
        from core import uninstall
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Delete ST-SoftwareTool")
        box.setText("Delete ST-SoftwareTool from this "
                    + ("Mac?" if IS_MAC else "computer?"))
        box.setInformativeText(
            "This removes:\n" + "\n".join(f"•  {item}" for item in uninstall.plan())
            + "\n\nThe VPN is disconnected first. Homebrew and the apps you added stay. "
              "ST-SoftwareTool quits when it is done.")
        delete = box.addButton("Delete", QMessageBox.DestructiveRole)
        cancel = box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is delete:
            self.uninstall_requested.emit()

    def _reset_glass(self):
        """Glass Look › Reset: the theme being customised goes back to its default look."""
        glass.reset_look(self.manager.settings, self._look_theme)
        self._show_glass_look(self._look_theme)
        self._save_settings_quietly()
        self._glass_timer.start()

    def _reset_widget_glass(self):
        self.sl_widget_gloss.setValue(glass.WIDGET_DEFAULT_GLOSS)
        self.sl_widget_blur.setValue(glass.WIDGET_DEFAULT_BLUR)
        self._save_settings_quietly()

    def _forget_claude(self):
        """Claude was removed from ST (v1.20.29). Once: delete the Anthropic API key it saved
        (Keychain on macOS, encrypted in the settings on Windows) and its settings."""
        s = self.manager.settings
        if s.get('removed_claude'):
            return
        for key in [k for k in s if k.startswith('claude_') or k == 'secret_anthropic_api_key']:
            s.pop(key, None)
        s['removed_claude'] = True
        if IS_MAC:
            try:
                subprocess.Popen(['/usr/bin/security', 'delete-generic-password',
                                  '-s', 'ST-SoftwareTool', '-a', 'anthropic_api_key'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass
        self._save_settings_quietly()

    def _save_settings_quietly(self):
        try:
            self.manager.save()
        except Exception:
            pass

    # ── refresh ───────────────────────────────────────────────────────────────

    def refresh(self):
        self._refresh_cats()
        self._refresh_apps()
        self._refresh_pinned()
        self._refresh_settings_cats()

    def _refresh_cats(self):
        self.cat_list.blockSignals(True)
        self.cat_list.clear()
        self.cat_list.addItem("All")
        for c in sorted(self.manager.categories):
            n = len(self.manager.get_apps(category=c))
            item = QListWidgetItem(f"{c}  ({n})")
            item.setData(Qt.UserRole, c)
            self.cat_list.addItem(item)
        self.cat_list.blockSignals(False)
        self.cat_list.setCurrentRow(0)

    def _refresh_apps(self, apps=None):
        self.app_list.clear()
        if apps is None:
            cat  = None if self._current_category == "All" else self._current_category
            apps = self.manager.get_apps(category=cat)
        for a in apps:
            label = f"{'★  ' if a.pinned else '    '}{a.name}"
            item  = QListWidgetItem(label)
            item.setData(Qt.UserRole, a)
            self.app_list.addItem(item)

    def _refresh_pinned(self):
        self.pinned_list.clear()
        for a in self.manager.get_pinned():
            item = QListWidgetItem(a.name)
            item.setData(Qt.UserRole, a)
            self.pinned_list.addItem(item)

    def _refresh_settings_cats(self):
        self.settings_cat_list.clear()
        for c in sorted(self.manager.categories):
            self.settings_cat_list.addItem(c)

    # ── event slots ───────────────────────────────────────────────────────────

    def _on_cat_changed(self, text: str):
        self._current_category = text.split("  (")[0] if "  (" in text else text
        self._refresh_apps()

    def _on_search(self, q: str):
        if q.strip():
            self._refresh_apps(self.manager.search_apps(q))
        else:
            self._refresh_apps()

    def _on_app_sel(self, cur, _prev):
        if cur:
            a = cur.data(Qt.UserRole)
            if a:
                self.detail_box.setPlainText(
                    f"Name:\n  {a.name}\n\n"
                    f"Path:\n  {a.path}\n\n"
                    f"Category:  {a.category}\n"
                    f"Pinned:    {'Yes ★' if a.pinned else 'No'}\n\n"
                    f"Description:\n  {a.description or '(none)'}"
                )

    def _on_pinned_sel(self, cur, _prev):
        if cur:
            a = cur.data(Qt.UserRole)
            if a:
                self.pinned_detail.setPlainText(
                    f"Name:\n  {a.name}\n\nPath:\n  {a.path}\n\n"
                    f"Category:  {a.category}\n\n"
                    f"Description:\n  {a.description or '(none)'}"
                )

    # ── actions ───────────────────────────────────────────────────────────────

    def _sel_app(self):
        item = self.app_list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _sel_pinned(self):
        item = self.pinned_list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _launch_sel(self):
        a = self._sel_app()
        if not a:
            return
        ok, msg = self.manager.launch_app(a.name)
        if not ok:
            QMessageBox.warning(self, "Launch Failed", msg)

    def _launch_pinned(self):
        a = self._sel_pinned()
        if not a:
            return
        ok, msg = self.manager.launch_app(a.name)
        if not ok:
            QMessageBox.warning(self, "Launch Failed", msg)

    def _add_app(self):
        dlg = AddAppDialog(self.manager.categories, self)
        if dlg.exec() != QDialog.Accepted:
            return
        v = dlg.values()
        if not v["name"] or not v["path"]:
            QMessageBox.warning(self, "Error", "Name and path cannot be empty.")
            return
        ok, msg = self.manager.add_app(
            v["name"], v["path"], v["category"], v["description"]
        )
        if ok:
            self.refresh()
        else:
            QMessageBox.warning(self, "Error", msg)

    def _remove_sel(self):
        a = self._sel_app()
        if not a:
            return
        if (QMessageBox.question(self, "Remove",
                f"Remove '{a.name}' from AppManager?",
                QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes):
            self.manager.remove_app(a.name)
            self.refresh()

    def _toggle_pin(self):
        a = self._sel_app()
        if not a:
            return
        self.manager.pin_app(a.name, not a.pinned)
        self.refresh()

    def _rename_sel(self):
        a = self._sel_app()
        if not a:
            return
        dlg = RenameDialog(a.name, self)
        if dlg.exec() != QDialog.Accepted:
            return
        new = dlg.new_name()
        if not new:
            return
        ok, msg = self.manager.rename_app(a.name, new)
        if ok:
            self.refresh()
        else:
            QMessageBox.warning(self, "Error", msg)

    def _unpin_sel(self):
        a = self._sel_pinned()
        if not a:
            return
        self.manager.pin_app(a.name, False)
        self.refresh()

    def _scan(self):
        if getattr(self, '_scan_worker_active', False):
            return
        self.btn_scan.setEnabled(False)
        self.btn_scan.setText("Scanning…")
        self._scan_worker_active = True
        w = _ScanWorker(self.manager, self)
        self._scan_worker_ref = w
        w.done.connect(self._on_scan_done)
        w.error.connect(self._on_scan_error)
        w.start()

    def _on_scan_done(self, found: list):
        self._scan_worker_active = False
        added = sum(1 for name, path, cat in found
                    if self.manager.add_app(name, path, cat)[0])
        QMessageBox.information(
            self, "Scan Complete",
            f"Found {len(found)} programs (registry + Start Menu + all desktops).\n"
            f"{added} newly imported with automatic categories."
        )
        self.refresh()
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText("Scan System")

    def _on_scan_error(self, msg: str):
        self._scan_worker_active = False
        QMessageBox.critical(self, "Scan Error", msg)
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText("Scan System")

    # ── settings tab actions ──────────────────────────────────────────────────

    def _apply_settings_btn(self):
        if self.rb_dark.isChecked():
            t = "dark"
        elif self.rb_dark_bw.isChecked():
            t = "dark_bw"
        elif self.rb_light.isChecked():
            t = "light"
        elif self.rb_hc.isChecked():
            t = "hc"
        elif self.rb_glass.isChecked():
            t = glass.THEME_KEY
        elif self.rb_liquid.isChecked():
            t = glass.LIQUID_KEY
        else:
            t = "win95"
        v    = "terminal" if self.rb_term.isChecked() else "gui"
        sugg = self.chk_suggestions.isChecked()
        self.manager.settings["default_view"]        = v
        self.manager.settings["terminal_suggestions"] = sugg
        if IS_MAC:
            self.manager.settings["app_icon"] = (
                "light" if self.rb_icon_light.isChecked() else
                "dark" if self.rb_icon_dark.isChecked() else
                "siimole" if self.rb_icon_siimole.isChecked() else
                "special" if self.rb_icon_special.isChecked() else
                "special2" if self.rb_icon_special2.isChecked() else
                "special3" if self.rb_icon_special3.isChecked() else "auto")

        # Protection & Privacy settings
        self.manager.settings['run_in_background']  = self.chk_run_background.isChecked()
        self.manager.settings['auto_block_threats'] = self.chk_auto_block.isChecked()
        self.manager.settings['monitor_privacy']    = self.chk_privacy_monitor.isChecked()
        self.manager.settings['hourly_scan']        = self.chk_hourly_scan.isChecked()
        self.manager.settings['auto_vpn_startup']   = self.chk_auto_vpn.isChecked()
        want_startup = self.chk_start_windows.isChecked()
        self.manager.settings['start_with_windows'] = want_startup
        if IS_MAC:
            self._set_startup_mac(want_startup,
                                  background=bool(self.manager.settings.get('perf_widget', False)))
        else:
            self._set_startup_registry(want_startup)

        self.settings_applied.emit(t, sugg)
        self.settings_changed.emit()
        try:
            self.manager.save()
        except Exception:
            pass

    @staticmethod
    def _set_startup_mac(enable: bool, background: bool = False) -> None:
        """macOS: a LaunchAgent opens the app at login. background=True starts it quietly in
        the menu bar (no window), e.g. so only the desktop widget appears."""
        from core.osinfo import mac_app_bundle
        agent = os.path.expanduser('~/Library/LaunchAgents/com.stsoftwaretool.app.plist')
        if not enable:
            try:
                os.remove(agent)
            except OSError:
                pass
            return
        bundle = mac_app_bundle()
        args = ['/usr/bin/open', bundle] if bundle else [sys.executable, os.path.abspath(sys.argv[0])]
        if background:
            args += ['--args', '--background'] if bundle else ['--background']
        import plistlib
        try:
            os.makedirs(os.path.dirname(agent), exist_ok=True)
            with open(agent, 'wb') as f:
                plistlib.dump({'Label': 'com.stsoftwaretool.app', 'ProgramArguments': args,
                               'RunAtLoad': True}, f)
        except OSError:
            pass

    @staticmethod
    def _set_startup_registry(enable: bool) -> None:
        if IS_MAC:
            GUIView._set_startup_mac(enable)
            return
        if winreg is None:
            return
        _RUN_KEY  = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Run'
        _APP_NAME = 'ST-SoftwareTool'
        # In compiled mode (PyInstaller or Nuitka) use the exe itself; no script path
        _pm = os.path.join(os.path.dirname(sys.executable), 'proc_monitor.exe')
        if getattr(sys, 'frozen', False) or os.path.exists(_pm):
            _EXE_PATH = f'"{sys.executable}"'
        else:
            try:
                import __main__
                script = getattr(__main__, '__file__', None)
                if script:
                    _EXE_PATH = f'"{sys.executable}" "{os.path.abspath(script)}"'
                else:
                    _EXE_PATH = f'"{sys.executable}"'
            except Exception:
                _EXE_PATH = f'"{sys.executable}"'
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE
            )
            if enable:
                winreg.SetValueEx(key, _APP_NAME, 0, winreg.REG_SZ, _EXE_PATH)
            else:
                try:
                    winreg.DeleteValue(key, _APP_NAME)
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
        except OSError:
            pass

    def _add_category(self):
        name = self.cat_name_edit.text().strip()
        if not name:
            return
        ok, msg = self.manager.add_category(name)
        if ok:
            self.cat_name_edit.clear()
            self.refresh()
        else:
            QMessageBox.warning(self, "Error", msg)

    def _remove_category(self):
        item = self.settings_cat_list.currentItem()
        if not item:
            return
        ok, msg = self.manager.remove_category(item.text())
        if ok:
            self.refresh()
        else:
            QMessageBox.warning(self, "Error", msg)
