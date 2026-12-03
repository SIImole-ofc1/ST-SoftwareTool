"""Advanced Startup Manager UI widget."""
from __future__ import annotations

from typing import List, Optional

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QThread, Signal,
)
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QPushButton, QSplitter,
    QTableView, QTextEdit, QVBoxLayout, QWidget,
)

from core.osinfo import IS_MAC
from core.startup_manager import StartupManager, StartupEntry
from ui.async_call import call_async

if IS_MAC:
    from core.startup_manager_mac import MacStartupManager as _Manager
else:
    _Manager = StartupManager

# Legend under the filter bar: (short label, entry type). Colours come from the manager.
_LEGEND = (
    [('Login Item', 'Login Item'), ('Launch Agent', 'Launch Agent'),
     ('Agent (all users)', 'Launch Agent (all users)'), ('Launch Daemon', 'Launch Daemon'),
     ('Cron Job', 'Cron Job'), ('System Ext.', 'System Extension'),
     ('Kernel Ext.', 'Kernel Extension')]
    if IS_MAC else
    [('Run Key', 'Run Key'), ('Startup Folder', 'Startup Folder'),
     ('Scheduled Task', 'Scheduled Task'), ('Shell Ext.', 'Shell Extension'),
     ('Winlogon', 'Winlogon'), ('AppInit DLL', 'AppInit DLL'),
     ('Boot Execute', 'Boot Execute'), ('IFEO Hijack', 'IFEO Debugger')]
)

_DISABLED_COLOR = '#444444'


# ── background worker ─────────────────────────────────────────────────────────

class _ScanWorker(QThread):
    done  = Signal(list)
    error = Signal(str)

    def __init__(self, mgr: StartupManager, parent=None):
        super().__init__(parent)
        self._mgr = mgr

    def run(self) -> None:
        try:
            self.done.emit(self._mgr.scan_all())
        except Exception as exc:
            self.error.emit(str(exc))


# ── MVC table model ───────────────────────────────────────────────────────────

class StartupTableModel(QAbstractTableModel):
    HEADERS = ['Name', 'Type', 'Enabled', 'Location', 'Command']

    def __init__(self, type_colors: dict, parent=None):
        super().__init__(parent)
        self._entries: List[StartupEntry] = []
        self._type_colors = type_colors

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._entries)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.HEADERS[section]

    _ROLES = (Qt.DisplayRole, Qt.UserRole, Qt.ForegroundRole)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if role not in self._ROLES:              # (asked for ~8 roles per cell: answer fast)
            return None
        if not index.isValid() or index.row() >= len(self._entries):
            return None
        e   = self._entries[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            cmd = (e.command[:75] + '…') if len(e.command) > 75 else e.command
            return (e.name, e.location_type,
                    'Yes' if e.enabled else 'No',
                    e.location, cmd)[col]
        if role == Qt.UserRole:
            return e
        if role == Qt.ForegroundRole:
            if not e.enabled:
                return QBrush(QColor(_DISABLED_COLOR))
            c = self._type_colors.get(e.location_type)
            if c:
                return QBrush(QColor(c))
        return None

    def set_entries(self, entries: List[StartupEntry]) -> None:
        self.beginResetModel()
        self._entries = entries
        self.endResetModel()

    def entry_at(self, row: int) -> Optional[StartupEntry]:
        return self._entries[row] if 0 <= row < len(self._entries) else None

    def notify_changed(self) -> None:
        if self._entries:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._entries) - 1, len(self.HEADERS) - 1),
                [Qt.DisplayRole, Qt.ForegroundRole],
            )


# ── filter + sort proxy ───────────────────────────────────────────────────────

class _StartupProxy(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._type_filter = ''

    def set_type_filter(self, t: str) -> None:
        self._type_filter = t
        self.invalidateFilter()

    def filterAcceptsRow(self, src_row: int, src_parent: QModelIndex) -> bool:
        m = self.sourceModel()
        e = m.entry_at(src_row)
        if e is None:
            return False
        if self._type_filter and e.location_type != self._type_filter:
            return False
        pat = self.filterRegularExpression().pattern().lower()
        if not pat:
            return True
        return (pat in e.name.lower()
                or pat in e.location_type.lower()
                or pat in e.command.lower()
                or pat in e.location.lower())


# ── main widget ───────────────────────────────────────────────────────────────

class StartupView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._mgr    = _Manager()
        self._worker: Optional[_ScanWorker] = None
        self._loaded = False
        self._busy   = False   # an enable / disable is running
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # ── filter bar ────────────────────────────────────────────────────────
        top = QHBoxLayout()
        top.addWidget(QLabel('Filter:'))

        self._filter_edit = QLineEdit()
        self._filter_edit.setPlaceholderText('Search name, type, command…')
        self._filter_edit.textChanged.connect(
            lambda t: (self._proxy.setFilterFixedString(t),
                       self._count_lbl.setText(f'Entries: {self._proxy.rowCount()}')))
        top.addWidget(self._filter_edit)

        top.addWidget(QLabel('Type:'))
        self._type_combo = QComboBox()
        self._type_combo.addItem('All Types')
        self._type_combo.currentTextChanged.connect(self._on_type_filter)
        top.addWidget(self._type_combo)

        self._scan_btn = QPushButton('Scan System')
        self._scan_btn.setMinimumWidth(100)
        self._scan_btn.clicked.connect(self.scan)
        top.addWidget(self._scan_btn)

        self._status_lbl = QLabel('Not scanned — click  Scan System')
        top.addWidget(self._status_lbl)
        top.addStretch()
        root.addLayout(top)

        # ── legend bar (colour guide) ─────────────────────────────────────────
        # one wrapping line of text, so a narrow window puts it on two lines instead of
        # forcing the window wide
        parts = []
        for label, entry_type in _LEGEND:
            color = self._mgr.TYPE_COLORS[entry_type]
            parts.append(f'<span style="color:{color}; font-size:12px;">●</span>'
                         f'&nbsp;<span style="font-size:10px;">{label.replace(" ", "&nbsp;")}</span>')
        legend = QLabel(' &nbsp;&nbsp;&nbsp; '.join(parts))
        legend.setTextFormat(Qt.RichText)
        legend.setWordWrap(True)
        root.addWidget(legend)

        # ── splitter ──────────────────────────────────────────────────────────
        splitter = QSplitter(Qt.Horizontal)

        left = QGroupBox('Startup Entries')
        ll   = QVBoxLayout(left)
        self._model = StartupTableModel(self._mgr.TYPE_COLORS, self)
        self._proxy = _StartupProxy(self)
        self._proxy.setSourceModel(self._model)

        self._table = QTableView()
        self._table.setModel(self._proxy)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.setShowGrid(False)
        self._table.setSortingEnabled(True)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(22)
        hdr = self._table.horizontalHeader()
        hdr.setStretchLastSection(True)
        # Type column: wide enough for "Launch Agent (all users)" on macOS
        for col, w in enumerate((200, 175 if IS_MAC else 140, 55, 220)):
            hdr.setSectionResizeMode(col, QHeaderView.Interactive)
            self._table.setColumnWidth(col, w)
        self._table.selectionModel().selectionChanged.connect(self._on_sel)
        ll.addWidget(self._table)
        splitter.addWidget(left)

        right = QGroupBox('Details')
        rl    = QVBoxLayout(right)
        self._detail = QTextEdit(readOnly=True)
        self._detail.setFont(QFont('Consolas', 9))
        rl.addWidget(self._detail)
        right.setFixedWidth(310)
        splitter.addWidget(right)

        root.addWidget(splitter, 1)

        # ── action bar ────────────────────────────────────────────────────────
        bar = QHBoxLayout()
        self._btn_enable  = QPushButton('Enable')
        self._btn_disable = QPushButton('Disable')
        self._count_lbl   = QLabel('Entries: 0')

        for btn in (self._btn_enable, self._btn_disable):
            btn.setEnabled(False)
            bar.addWidget(btn)

        self._btn_enable.clicked.connect(self._enable_entry)
        self._btn_disable.clicked.connect(self._disable_entry)

        note = QLabel(self._mgr.TOGGLE_NOTE)
        note.setStyleSheet('color: #666666; font-size: 10px;')
        note.setWordWrap(True)                       # wraps instead of forcing the window wide
        note.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar.addWidget(note, 1)
        bar.addWidget(self._count_lbl)
        root.addLayout(bar)

    # ── scanning ──────────────────────────────────────────────────────────────

    def scan(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        self._scan_btn.setEnabled(False)
        self._scan_btn.setText('Scanning…')
        self._status_lbl.setText('Scanning all startup locations…')
        self._worker = _ScanWorker(self._mgr, self)
        self._worker.done.connect(self._on_scan_done)
        self._worker.error.connect(self._on_scan_error)
        self._worker.start()

    def scan_once(self) -> None:
        if not self._loaded:
            self.scan()

    def _on_scan_done(self, entries: list) -> None:
        self._loaded = True
        self._model.set_entries(entries)
        self._proxy.invalidate()
        n = self._proxy.rowCount()
        self._count_lbl.setText(f'Entries: {n}')
        warnings = getattr(self._mgr, 'warnings', [])
        self._status_lbl.setText(f'Found {len(entries)} startup entries'
                                 + (f'  —  {warnings[0]}' if warnings else ''))
        self._status_lbl.setToolTip('\n\n'.join(warnings))
        self._scan_btn.setEnabled(True)
        self._scan_btn.setText('Scan System')
        # populate type filter combo
        types = sorted({e.location_type for e in entries})
        self._type_combo.blockSignals(True)
        self._type_combo.clear()
        self._type_combo.addItem('All Types')
        for t in types:
            self._type_combo.addItem(t)
        self._type_combo.blockSignals(False)
        self._type_combo.setCurrentIndex(0)

    def _on_scan_error(self, msg: str) -> None:
        self._status_lbl.setText(f'Error: {msg}')
        self._scan_btn.setEnabled(True)
        self._scan_btn.setText('Scan System')

    def cleanup(self) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.wait(3000)

    # ── selection ─────────────────────────────────────────────────────────────

    def _sel(self) -> Optional[StartupEntry]:
        idx = self._table.currentIndex()
        if not idx.isValid():
            return None
        return self._model.entry_at(self._proxy.mapToSource(idx).row())

    def _on_sel(self) -> None:
        e = self._sel()
        if e:
            self._detail.setPlainText(e.detail_text())
        can_toggle = e is not None and not self._busy and self._mgr.can_toggle(e)
        self._btn_enable.setEnabled(can_toggle and not e.enabled if e else False)
        self._btn_disable.setEnabled(can_toggle and e.enabled if e else False)

    def _on_type_filter(self, text: str) -> None:
        self._proxy.set_type_filter('' if text == 'All Types' else text)
        self._count_lbl.setText(f'Entries: {self._proxy.rowCount()}')

    # ── enable / disable ──────────────────────────────────────────────────────

    def _enable_entry(self) -> None:
        e = self._sel()
        if e:
            self._toggle(e, True)

    def _disable_entry(self) -> None:
        e = self._sel()
        if not e:
            return
        if QMessageBox.question(
            self, 'Disable Startup Entry',
            f"Disable  '{e.name}'?\n\nIt will no longer run automatically at startup.",
            QMessageBox.Yes | QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self._toggle(e, False)

    def _toggle(self, e: StartupEntry, enable: bool) -> None:
        # Runs in the background: on macOS it may wait for a password dialog or osascript.
        self._busy = True
        self._on_sel()
        fn = self._mgr.enable_entry if enable else self._mgr.disable_entry
        call_async(self, lambda: fn(e), lambda res: self._on_toggled(e, enable, res))

    def _on_toggled(self, e: StartupEntry, enable: bool, res) -> None:
        ok, msg = res
        self._busy = False
        if ok:
            e.enabled = enable
            self._model.notify_changed()
        elif msg != 'cancelled':
            QMessageBox.warning(self, 'Enable Failed' if enable else 'Disable Failed', msg)
        self._on_sel()
