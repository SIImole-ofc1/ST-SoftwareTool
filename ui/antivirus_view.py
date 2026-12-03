"""AntiVirus tab: scan results that say exactly where every finding is and what ST did.

Each finding shows its file, the folder it is in and what it belongs to (an app, a package,
a penetration-testing toolkit … — core/av_location.py), and its Status: not changed yet,
quarantined (by you, or automatically by the hourly scan), restored, ignored, or why it
couldn't be removed. A summary above the table says the same in words. Findings can be
quarantined several at a time (macOS asks for the administrator password for files that
belong to the system), restored, shown in Finder / Explorer, and their location ignored in
later scans. The hourly scan's findings show up here too.
"""
from __future__ import annotations

import html
import os
import subprocess
from datetime import datetime
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import (QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt,
                            QThread, QTimer, Signal)
from PySide6.QtGui import QBrush, QColor, QFont, QGuiApplication, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QListWidget, QMessageBox, QPushButton, QSplitter, QSystemTrayIcon, QTableView,
    QTableWidget, QTableWidgetItem, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from core import av_location, av_system
from core.av_scanner import AntivirusManager, ThreatEntry
from core.osinfo import IS_MAC, IS_WINDOWS
from ui.async_call import call_async

_SEV_FG = {'red': '#ff4d4d', 'orange': '#ff9f1a', 'green': '#2ecc71'}
_SEV_WORD = {'red': 'Critical', 'orange': 'Warning', 'green': 'Clean'}
_DONE_FG = '#2ecc71'          # quarantined / stopped / removed
_FAIL_FG = '#ff4d4d'          # could not be removed
_MUTED_FG = '#8a8a8a'         # ignored, and findings that are dealt with
_KEY_ROLE = Qt.UserRole + 1   # what the "Found in" filter compares: the owner's folder
REVEAL = 'Show in Finder' if IS_MAC else 'Show in Explorer' if IS_WINDOWS else 'Show in Folder'


def _is_finding(e: ThreatEntry) -> bool:
    return e.severity != 'green' and e.threat_type != 'green'


def reveal_in_file_manager(path: str) -> None:
    """Open Finder / Explorer with the file selected (or the folder, if the file is gone)."""
    target = path if os.path.exists(path) else os.path.dirname(path)
    if not target:
        return
    try:
        if IS_MAC:
            subprocess.Popen(['open', '-R', target] if os.path.isfile(target) else ['open', target])
        elif IS_WINDOWS:
            subprocess.Popen(['explorer', f'/select,{os.path.normpath(target)}']
                             if os.path.isfile(target) else ['explorer', os.path.normpath(target)])
        else:
            subprocess.Popen(['xdg-open', target if os.path.isdir(target)
                              else os.path.dirname(target)])
    except OSError:
        pass


# ── words for the summary ─────────────────────────────────────────────────────

def places(entries: List[ThreatEntry]) -> List[tuple]:
    """[(owner place text, filter key, count, note)] of the findings, biggest first."""
    counts: Dict[str, list] = {}
    for e in entries:
        if not _is_finding(e):
            continue
        w = av_location.describe(e)
        key = w.root or w.owner
        if key not in counts:
            counts[key] = [w.place, key, 0, w.note]
        counts[key][2] += 1
    return sorted((tuple(v) for v in counts.values()), key=lambda v: -v[2])


def where_text(entries: List[ThreatEntry], rich: bool = True) -> str:
    """"All 91 are in Metasploit Framework — /opt/metasploit-framework." and the like."""
    found = places(entries)
    b = (lambda s: f'<b>{html.escape(s)}</b>') if rich else (lambda s: s)
    if not found:
        return ''
    total = sum(n for _p, _k, n, _note in found)
    if len(found) == 1:
        place, _k, n, _note = found[0]
        return f'All {n} are in {b(place)}.' if n > 1 else f'It is in {b(place)}.'
    shown = [f'{n} in {b(place)}' for place, _k, n, _note in found[:3]]
    rest = found[3:]
    if rest:
        shown.append(f'{sum(n for _p, _k, n, _note in rest)} in {len(rest)} other place'
                     f'{"s" if len(rest) != 1 else ""}')
    return f'{total} findings in {len(found)} places: ' + ' · '.join(shown) + '.'


def what_st_did(entries: List[ThreatEntry]) -> str:
    """What ST did with the findings, in words."""
    found = [e for e in entries if _is_finding(e)]
    if not found:
        return 'Nothing — there was nothing to remove.'
    auto = sum(1 for e in found if e.blocked and e.auto)
    mine = sum(1 for e in found if e.blocked and not e.auto)
    failed = sum(1 for e in found if not e.blocked and e.action_error)
    ignored = sum(1 for e in found if not e.blocked and e.ignored and not e.action_error)
    restored = sum(1 for e in found if not e.blocked and not e.ignored and not e.action_error
                   and e.action)
    untouched = len(found) - auto - mine - failed - ignored - restored
    if untouched == len(found):
        return ('Nothing yet — every file is still exactly where it was. ST never moves or '
                'deletes anything after a scan you start yourself: select findings and press '
                'Quarantine, or Ignore Location for software you trust.')
    parts = []
    if auto:
        parts.append(f'quarantined {auto} automatically (confirmed malware, hourly scan)')
    if mine:
        parts.append(f'quarantined {mine} because you chose to')
    if restored:
        parts.append(f'put {restored} back from quarantine')
    if failed:
        parts.append(f'could not remove {failed} (select them to see why)')
    if ignored:
        parts.append(f'ignores {ignored} (their location is skipped from now on)')
    if untouched:
        parts.append(f'left {untouched} unchanged — still in place')
    text = '; '.join(parts)
    return text[0].upper() + text[1:] + '. Quarantined files can be restored (Quarantine…).'


# ── background scan worker ────────────────────────────────────────────────────

class _ScanWorker(QThread):
    progress     = Signal(str)
    threat_found = Signal(object)   # ThreatEntry
    finished     = Signal(int)      # threat count
    error        = Signal(str)

    def __init__(self, mgr: AntivirusManager, mode: str, parent=None):
        super().__init__(parent)
        self._mgr  = mgr
        self._mode = mode

    def run(self) -> None:
        try:
            threats = (
                self._mgr.quick_scan(self.progress.emit, self.threat_found.emit)
                if self._mode == 'quick'
                else self._mgr.full_scan(self.progress.emit, self.threat_found.emit)
            )
            self.finished.emit(len(threats))
        except Exception as exc:
            self.error.emit(str(exc))


# ── table model ───────────────────────────────────────────────────────────────

class _ThreatModel(QAbstractTableModel):
    _ROLES = (Qt.DisplayRole, Qt.ToolTipRole, Qt.ForegroundRole, Qt.FontRole, Qt.UserRole,
              _KEY_ROLE)

    HEADERS = ['Severity', 'Status', 'File', 'Belongs to', 'Folder', 'Why flagged']
    TIPS = {
        0: 'Critical: confirmed or very likely malware — quarantine it.\n'
           'Warning: suspicious — review it first.',
        1: 'What ST did with it',
        2: 'The file (or program / startup entry) that was flagged',
        3: 'The app, package or folder it belongs to',
        4: 'The folder the file is in (hover for the full path)',
        5: 'Why it was flagged',
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: List[ThreatEntry] = []
        self._where: List[av_location.Where] = []

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                return self.HEADERS[section]
            if role == Qt.ToolTipRole:
                return self.TIPS.get(section)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if role not in self._ROLES:              # (asked for ~8 roles per cell: answer fast)
            return None
        if not index.isValid() or index.row() >= len(self._rows):
            return None
        e, w, col = self._rows[index.row()], self._where[index.row()], index.column()
        done = e.blocked or e.ignored
        if role == Qt.DisplayRole:
            if col == 0:
                return f'●  {_SEV_WORD.get(e.severity, e.severity_label.title())}'
            return (None, e.status_label, w.item, w.owner, w.folder or '—', e.reason)[col]
        if role == Qt.ToolTipRole:
            if col == 1:
                return e.action_error or e.action or e.status_label
            if col in (2, 4):
                return e.file_path or e.path
            if col == 3:
                return w.place + (f'\n\n{w.note}' if w.note else '')
            if col == 5:
                return e.reason
            return None
        if role == Qt.ForegroundRole:
            if col == 0:
                return QBrush(QColor(_MUTED_FG if done else _SEV_FG.get(e.severity, '#aaaaaa')))
            if col == 1:
                if e.blocked:
                    return QBrush(QColor(_DONE_FG))
                if e.action_error and not e.ignored:
                    return QBrush(QColor(_FAIL_FG))
            if done:
                return QBrush(QColor(_MUTED_FG))
            return None
        if role == Qt.FontRole and col in (0, 1) and not done:
            f = QFont()
            f.setBold(col == 0 and e.severity == 'red')
            return f
        if role == Qt.UserRole:
            return e
        if role == _KEY_ROLE:
            return w.root or w.owner
        return None

    def add_entry(self, e: ThreatEntry) -> None:
        row = len(self._rows)
        self.beginInsertRows(QModelIndex(), row, row)
        self._rows.append(e)
        self._where.append(av_location.describe(e))
        self.endInsertRows()

    def entries(self) -> List[ThreatEntry]:
        return list(self._rows)

    def refresh(self) -> None:
        """Statuses changed (quarantined, restored, ignored): repaint every row."""
        if self._rows:
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(len(self._rows) - 1, len(self.HEADERS) - 1))

    def notify_row(self, row: int) -> None:
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.HEADERS) - 1))

    def clear(self) -> None:
        self.beginResetModel()
        self._rows.clear()
        self._where.clear()
        self.endResetModel()

    def entry_at(self, row: int) -> Optional[ThreatEntry]:
        return self._rows[row] if 0 <= row < len(self._rows) else None


class _FoundInFilter(QSortFilterProxyModel):
    """Shows only the findings of one place (the "Found in" box)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._key: Optional[str] = None

    def set_key(self, key: Optional[str]) -> None:
        self._key = key
        self.invalidateFilter()

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:
        if self._key is None:
            return True
        return self.sourceModel().index(row, 0, parent).data(_KEY_ROLE) == self._key


# ── main widget ───────────────────────────────────────────────────────────────

class AntivirusView(QWidget):
    ignored_changed = Signal(list)    # the ignored locations changed (the hourly scan follows)

    def __init__(self, parent=None, settings: Optional[dict] = None,
                 save: Optional[Callable[[], None]] = None):
        super().__init__(parent)
        self._settings = settings if settings is not None else {}
        self._save = save or (lambda: None)
        self._mgr = AntivirusManager()
        self._mgr.set_ignored(self.ignored_locations())
        self._worker: Optional[_ScanWorker] = None
        self._scan_label = ''          # 'Quick scan' / 'Full scan' / 'Hourly scan at 14:00'
        self._scan_state = 'idle'      # idle / running / done / stopped / error
        self._scan_stats = None        # ScanStats of the scan shown
        self._last_hourly = ''         # what the last hourly scan found
        self._busy = False             # a quarantine / restore is running
        self._current_row = -1
        self._build_ui()
        self._refresh_summary()

    # ── settings: ignored locations ───────────────────────────────────────────

    def ignored_locations(self) -> List[str]:
        return [p for p in (self._settings.get('av_ignored') or []) if isinstance(p, str)]

    def _set_ignored(self, paths: List[str]) -> None:
        self._settings['av_ignored'] = paths
        self._save()
        self._mgr.set_ignored(paths)
        self.ignored_changed.emit(paths)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(14)
        logo_lbl = QLabel()
        from core import vault
        px = vault.pixmap('STsoftwaretoolantivirusLOGO.png.png')
        if not px.isNull():
            logo_lbl.setPixmap(px.scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        header.addWidget(logo_lbl)

        title_col = QVBoxLayout()
        title_lbl = QLabel('ST-AntiVirus')
        title_lbl.setFont(QFont('Segoe UI', 16, QFont.Bold))
        sub_lbl = QLabel(
            'Scans file contents with a malware hash registry, built-in signatures and your '
            'installed antivirus engine, plus heuristics, running programs, startup entries, '
            'scheduled tasks, services and the hosts file'
        )
        sub_lbl.setWordWrap(True)
        sub_lbl.setStyleSheet('color: #888888; font-size: 10px;')
        title_col.addWidget(title_lbl)
        title_col.addWidget(sub_lbl)
        title_col.addStretch()
        header.addLayout(title_col)
        header.addStretch()

        btn_col = QVBoxLayout()
        btn_col.setSpacing(5)
        self._btn_quick = QPushButton('Quick Scan')
        self._btn_full  = QPushButton('Full Scan')
        self._btn_stop  = QPushButton('Stop')
        self._btn_manage = QPushButton('Quarantine…')
        self._btn_manage.setToolTip('Files ST quarantined (restore or delete them) and the '
                                    'locations scans ignore')
        self._btn_stop.setEnabled(False)
        for b in (self._btn_quick, self._btn_full, self._btn_stop, self._btn_manage):
            b.setMinimumWidth(130)
            btn_col.addWidget(b)
        self._btn_quick.clicked.connect(lambda: self._start_scan('quick'))
        self._btn_full.clicked.connect(lambda: self._start_scan('full'))
        self._btn_stop.clicked.connect(self._stop_scan)
        self._btn_manage.clicked.connect(self.open_manager)
        header.addLayout(btn_col)
        root.addLayout(header)

        status_row = QHBoxLayout()
        self._status_lbl = QLabel('Ready — choose Quick Scan or Full Scan to begin')
        self._status_lbl.setStyleSheet('color: #888888; font-size: 10px;')
        status_row.addWidget(self._status_lbl, 1)
        self._count_lbl = QLabel('Findings: 0')
        status_row.addWidget(self._count_lbl)
        root.addLayout(status_row)

        self._stats_lbl = QLabel('')
        self._stats_lbl.setStyleSheet('color: #888888; font-size: 10px;')
        root.addWidget(self._stats_lbl)
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(500)
        self._stats_timer.timeout.connect(self._refresh_stats)

        # What was found, where, and what ST did — in words
        self._summary = QLabel()
        self._summary.setObjectName('avSummary')
        self._summary.setWordWrap(True)
        self._summary.setTextFormat(Qt.RichText)
        self._summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._summary.setStyleSheet(
            '#avSummary { background: rgba(127,127,127,0.12); border: 1px solid '
            'rgba(127,127,127,0.30); border-radius: 8px; padding: 8px 10px; }')
        root.addWidget(self._summary)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel('Found in:'))
        self._found_in = QComboBox()
        self._found_in.setMinimumWidth(200)
        self._found_in.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self._found_in.currentIndexChanged.connect(self._on_found_in)
        filter_row.addWidget(self._found_in)
        filter_row.addStretch()
        tip = QLabel('Tip: select several rows (⇧ / ⌘ / Ctrl) to quarantine them together')
        tip.setStyleSheet('color: #888888; font-size: 10px;')
        tip.setWordWrap(True)                        # wraps instead of forcing the window wide
        tip.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        filter_row.addWidget(tip, 1)
        root.addLayout(filter_row)

        splitter = QSplitter(Qt.Horizontal)
        left = QGroupBox('Findings')
        ll = QVBoxLayout(left)
        self._model = _ThreatModel(self)
        self._proxy = _FoundInFilter(self)
        self._proxy.setSourceModel(self._model)
        self._table = QTableView()
        self._table.setModel(self._proxy)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.setShowGrid(False)
        self._table.setWordWrap(False)
        self._table.setTextElideMode(Qt.ElideMiddle)     # both ends of a path stay readable
        # Found order until a header is clicked (no sort arrow until then)
        self._table.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
        self._table.setSortingEnabled(True)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(24)
        hdr = self._table.horizontalHeader()
        hdr.setStretchLastSection(True)
        for col, w in enumerate((96, 150, 190, 210, 300)):
            hdr.setSectionResizeMode(col, QHeaderView.Interactive)
            self._table.setColumnWidth(col, w)
        self._table.selectionModel().selectionChanged.connect(self._on_sel)
        self._table.selectionModel().currentChanged.connect(lambda *_: self._on_sel())
        self._table.doubleClicked.connect(lambda *_: self._reveal())
        ll.addWidget(self._table)
        splitter.addWidget(left)

        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)

        detail_box = QGroupBox('Details')
        dl = QVBoxLayout(detail_box)
        self._detail = QTextEdit(readOnly=True)
        self._detail.setFont(QFont('Consolas', 9))
        self._detail.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        dl.addWidget(self._detail)
        right_layout.addWidget(detail_box, 1)

        action_box = QGroupBox('Action')
        al = QVBoxLayout(action_box)
        al.setSpacing(6)
        self._btn_block = QPushButton('Quarantine')
        self._btn_block.setEnabled(False)
        self._red_style = (
            'QPushButton { background-color: #8b0000; color: #ffffff; font-weight: bold; padding: 6px; }'
            'QPushButton:hover { background-color: #cc0000; }'
            'QPushButton:disabled { background-color: #333333; color: #666666; }')
        self._theme = self._settings.get('theme', '')
        self._style_block(True)
        self._btn_block.clicked.connect(self._on_primary)
        al.addWidget(self._btn_block)

        row = QHBoxLayout()
        self._btn_reveal = QPushButton(REVEAL)
        self._btn_reveal.clicked.connect(self._reveal)
        self._btn_copy = QPushButton('Copy Path')
        self._btn_copy.clicked.connect(self._copy_path)
        row.addWidget(self._btn_reveal)
        row.addWidget(self._btn_copy)
        al.addLayout(row)
        self._btn_ignore = QPushButton('Ignore Location…')
        self._btn_ignore.setToolTip('Skip the folder this belongs to in every later scan '
                                    '(for software you installed on purpose)')
        self._btn_ignore.clicked.connect(self._ignore_location)
        al.addWidget(self._btn_ignore)
        for b in (self._btn_reveal, self._btn_copy, self._btn_ignore):
            b.setEnabled(False)

        self._block_note = QLabel('')
        self._block_note.setStyleSheet('color: #888888; font-size: 10px;')
        self._block_note.setWordWrap(True)
        al.addWidget(self._block_note)
        right_layout.addWidget(action_box)
        right_widget.setFixedWidth(380)
        splitter.addWidget(right_widget)
        root.addWidget(splitter, 1)
        self._rebuild_found_in()

    # ── scan control ──────────────────────────────────────────────────────────

    def _start_scan(self, mode: str) -> None:
        if self._worker and self._worker.isRunning():
            return
        self._model.clear()
        self._detail.clear()
        self._block_note.setText('')
        self._current_row = -1
        self._update_actions()
        self._btn_quick.setEnabled(False)
        self._btn_full.setEnabled(False)
        self._btn_stop.setEnabled(True)
        label = 'Quick' if mode == 'quick' else 'Full'
        self._scan_label = f'{label} scan'
        self._scan_state = 'running'
        self._scan_stats = None
        self._status_lbl.setText(f'{label} scan in progress…')
        self._count_lbl.setText('Findings: 0')
        self._stats_lbl.setText('')
        self._stats_timer.start()
        self._mgr.set_ignored(self.ignored_locations())
        self._rebuild_found_in()
        self._refresh_summary()

        self._worker = _ScanWorker(self._mgr, mode, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.threat_found.connect(self._on_threat)
        self._worker.finished.connect(self._on_done)
        self._worker.error.connect(self._on_error)
        self._worker.start()
        self._notify(f'ST-AntiVirus  —  {label} Scan Started',
                     f'{label} scan is running. You will get a notification when it finishes.',
                     QSystemTrayIcon.Information, 5000)

    def _notify(self, title: str, msg: str, icon, ms: int) -> None:
        """Popup for scans (Settings › Notifications › AntiVirus); a click opens this tab."""
        mw = self.window()
        if hasattr(mw, 'notify_event'):
            mw.notify_event('scan', title, msg, icon, ms, open_tab='antivirus')

    def _stop_scan(self) -> None:
        self._mgr.stop()
        self._btn_stop.setEnabled(False)
        self._status_lbl.setText('Stopping scan…')

    def _on_progress(self, msg: str) -> None:
        if len(msg) > 100:
            msg = msg[:97] + '…'
        self._status_lbl.setText(msg)

    def _on_threat(self, threat: ThreatEntry) -> None:
        threat.found_by = threat.found_by or self._scan_label
        self._model.add_entry(threat)
        self._update_count()
        self._refresh_summary()

    def _update_count(self) -> None:
        found = [e for e in self._model.entries() if _is_finding(e)]
        crit = sum(1 for e in found if e.severity == 'red')
        dealt = sum(1 for e in found if e.blocked)
        text = f'Findings: {len(found)}'
        if found:
            text += f'  ·  {crit} critical  ·  {dealt} quarantined'
        self._count_lbl.setText(text)

    def _stats_text(self) -> str:
        st = self._mgr.stats
        mins, secs = divmod(int(st.elapsed), 60)
        return (f'Files found: {st.files_seen:,}   ·   analysed: {st.files_checked:,}   ·   '
                f'unchanged since last scan: {st.files_cached:,}   ·   '
                f'online lookups: {st.cloud_lookups:,}   ·   time: {mins}:{secs:02d}')

    def _refresh_stats(self) -> None:
        self._stats_lbl.setText(self._stats_text())
        self._rebuild_found_in()

    def _engine_summary(self) -> str:
        st = self._mgr.stats
        av = ', '.join(f'{n} ({"on" if on else "off"})' for n, on, _ in st.av_products) \
            or 'none found'
        hashes = 'online' if st.cloud_ok else 'OFFLINE — file hashes were not checked'
        return (f'Checked with: malware hash registry ({hashes}) · built-in signatures · '
                f'Windows AMSI ({"available" if st.amsi_ok else "not available"}) · '
                f'installed antivirus: {av}')

    def _on_done(self, n_threats: int) -> None:
        self._stats_timer.stop()
        self._refresh_stats()
        self._btn_quick.setEnabled(True)
        self._btn_full.setEnabled(True)
        self._btn_stop.setEnabled(False)
        st = self._mgr.stats
        self._scan_stats = st
        self._scan_state = 'stopped' if st.stopped else 'done'
        word = 'stopped' if st.stopped else 'complete'
        if n_threats == 0:
            self._status_lbl.setText(f'Scan {word} — no threats found.')
        else:
            confirmed = sum(1 for e in self._model.entries() if e.confirmed)
            self._status_lbl.setText(
                f'Scan {word} — {n_threats} finding(s), {confirmed} confirmed malware. '
                f'Select a row to see exactly where it is.')
        self._update_count()
        self._rebuild_found_in()
        self._refresh_summary()
        self._notify_done(n_threats, word, st)

    def _notify_done(self, n_threats: int, word: str, st) -> None:
        """Popup when a scan from this tab finishes (Settings › Notifications › AntiVirus)."""
        mins, secs = divmod(int(st.elapsed), 60)
        took = f'{st.files_seen:,} files in {mins}:{secs:02d}'
        if n_threats == 0:
            title, icon = 'ST-AntiVirus  —  Scan Finished', QSystemTrayIcon.Information
            msg = f'Scan {word}: no threats found.\n{took}.'
        else:
            title, icon = 'ST-AntiVirus  —  Threats Found', QSystemTrayIcon.Warning
            where = where_text(self._model.entries(), rich=False)
            msg = (f'Scan {word}: {n_threats} finding(s). {where}\n'
                   f'Nothing was changed yet — open the AntiVirus tab to decide.')
        self._notify(title, msg, icon, 9000)

    def _on_error(self, msg: str) -> None:
        self._stats_timer.stop()
        self._btn_quick.setEnabled(True)
        self._btn_full.setEnabled(True)
        self._btn_stop.setEnabled(False)
        self._scan_state = 'error'
        self._status_lbl.setText(f'Error during scan: {msg}')
        self._refresh_summary(error=msg)
        self._notify('ST-AntiVirus  —  Scan Failed',
                     f'The scan stopped because of an error:\n{msg[:160]}',
                     QSystemTrayIcon.Critical, 7000)

    # ── the hourly scan's results ─────────────────────────────────────────────

    def show_background_results(self, threats: list, label: str) -> None:
        """Findings of the hourly scan (with what it quarantined automatically) join the
        table, so "Open the AntiVirus tab to review" really shows them."""
        found = [t for t in threats if _is_finding(t)]
        auto = sum(1 for t in found if t.blocked and t.auto)
        if not found:
            self._last_hourly = f'{label}: no threats found.'
        else:
            self._last_hourly = (f'{label}: {len(found)} finding(s)'
                                 + (f', {auto} quarantined automatically' if auto else '')
                                 + ' — listed in the table.')
        if not (self._worker and self._worker.isRunning()):
            have = {(e.category, e.file_path or e.path) for e in self._model.entries()}
            for t in found:
                if (t.category, t.file_path or t.path) not in have:
                    t.found_by = t.found_by or label
                    self._model.add_entry(t)
            if found and self._scan_state == 'idle':
                self._scan_label, self._scan_state = label, 'background'
        self._update_count()
        self._rebuild_found_in()
        self._refresh_summary()
        self._on_sel()

    # ── summary ───────────────────────────────────────────────────────────────

    def _refresh_summary(self, error: str = '') -> None:
        entries = self._model.entries()
        found = [e for e in entries if _is_finding(e)]
        crit = sum(1 for e in found if e.severity == 'red')
        warn = len(found) - crit
        lines = []
        state = self._scan_state
        label = html.escape(self._scan_label)
        if state == 'idle':
            lines.append('Quick Scan checks the places malware usually hides (Downloads, Desktop, '
                         'startup items, running programs …); Full Scan checks every file. '
                         'ST only reports what it finds — nothing is moved unless you choose to.')
        elif state == 'running':
            lines.append(f'<b>{label} in progress</b> — {len(found)} finding(s) so far.')
        elif state == 'error':
            lines.append(f'<b>{label} stopped because of an error:</b> {html.escape(error)}')
        elif state == 'background':
            lines.append(f'<b>{label}</b> — <b>{len(found)} finding(s)</b> '
                         f'({crit} critical, {warn} warning).')
        else:
            st = self._scan_stats
            when = datetime.fromtimestamp(st.finished).strftime('%H:%M') if st and st.finished else ''
            mins, secs = divmod(int(st.elapsed), 60) if st else (0, 0)
            files = f'{st.files_seen:,} files checked' if st else ''
            verb = 'stopped early' if state == 'stopped' else 'finished'
            head = f'<b>{label} {verb} at {when}</b> after {mins}:{secs:02d} — {files}: '
            if found:
                lines.append(head + f'<b>{len(found)} finding(s)</b> ({crit} critical, '
                                    f'{warn} warning).')
            else:
                lines.append(head + '<b>no threats found.</b>')
        if found:
            lines.append(f'<b>Where:</b> {where_text(entries)}')
            notes = []
            for _place, _key, _n, note in places(entries):
                if note and note not in notes:
                    notes.append(note)
            for note in notes[:2]:
                lines.append(f'<span style="color:#ff9f1a;">{html.escape(note)}</span>')
        if found or state in ('done', 'stopped', 'background'):
            lines.append(f'<b>What ST did:</b> {html.escape(what_st_did(entries))}')
        if self._last_hourly:
            lines.append(f'<span style="color:#888888;">Last hourly scan — '
                         f'{html.escape(self._last_hourly)}</span>')
        if state in ('done', 'stopped'):
            lines.append(f'<span style="color:#888888; font-size:10px;">'
                         f'{html.escape(self._engine_summary())}</span>')
        self._summary.setText('<br>'.join(lines))

    # ── "Found in" filter ─────────────────────────────────────────────────────

    def _rebuild_found_in(self) -> None:
        current = self._found_in.currentData()
        found = places(self._model.entries())
        self._found_in.blockSignals(True)
        self._found_in.clear()
        total = sum(n for _p, _k, n, _note in found)
        self._found_in.addItem(f'All locations  ({total})', None)
        for place, key, n, _note in found:
            self._found_in.addItem(f'{place}  ({n})', key)
        idx = self._found_in.findData(current) if current is not None else 0
        self._found_in.setCurrentIndex(max(0, idx))
        self._found_in.blockSignals(False)
        self._proxy.set_key(self._found_in.currentData())

    def _on_found_in(self, _index: int) -> None:
        self._proxy.set_key(self._found_in.currentData())

    # ── selection and details ─────────────────────────────────────────────────

    def _selected(self) -> List[ThreatEntry]:
        out = []
        for idx in self._table.selectionModel().selectedRows():
            e = idx.data(Qt.UserRole)
            if e is not None:
                out.append(e)
        return out

    def _current(self) -> Optional[ThreatEntry]:
        idx = self._table.currentIndex()
        e = idx.data(Qt.UserRole) if idx.isValid() else None
        sel = self._selected()
        if e is None or (sel and e not in sel):
            e = sel[0] if sel else None
        return e

    def _on_sel(self, *_args) -> None:
        e = self._current()
        if e is None:
            self._detail.clear()
            self._current_row = -1
            self._update_actions()
            return
        src = self._proxy.mapToSource(self._table.currentIndex())
        self._current_row = src.row() if src.isValid() else -1
        self._detail.setHtml(self._details_html(e, len(self._selected())))
        self._update_actions()

    def _details_html(self, e: ThreatEntry, n_selected: int) -> str:
        esc = html.escape
        w = av_location.describe(e)
        color = _SEV_FG.get(e.severity, '#ffffff')
        head = (f'<span style="color:{color}; font-size:12pt; font-weight:bold;">'
                f'■ {e.severity_label} — {esc(e.category)}</span>')
        if n_selected > 1:
            head = (f'<span style="color:#888888;">{n_selected} findings selected — '
                    f'showing one of them</span><br>') + head
        if e.blocked:
            did_color, did = _DONE_FG, (f'{e.status_label} at {e.action_at}: '
                                        f'{e.action.rstrip(".")}.'
                                        + (' It can no longer run — Restore puts it back.'
                                           if e.quarantine_name else ''))
        elif e.action_error:
            did_color, did = _FAIL_FG, f'Could not remove it: {e.action_error}'
        elif e.ignored:
            did_color, did = _MUTED_FG, (f'Ignored — "{w.root}" is skipped in later scans. '
                                         'The file was not changed.')
        elif e.action:
            did_color, did = '#cccccc', f'{e.action} (at {e.action_at}).'
        elif e.threat_type == 'info':
            did_color, did = '#ff9f1a', 'Nothing to remove — this is a setting to fix (see below).'
        else:
            did_color, did = '#ff9f1a', ('Nothing yet — it is still exactly where it was found. '
                                         'Quarantine it, or Ignore Location if you trust it.')
        if e.confirmed:
            basis = 'Confirmed by a malware detection engine'
        elif e.severity == 'green':
            basis = ''
        else:
            basis = 'Heuristic (suspicious, not a confirmed virus) — review before removing'
        rows = [('What ST did', f'<span style="color:{did_color};">{esc(did)}</span>')]
        if e.threat_type == 'file':
            rows += [('File', esc(w.item)),
                     ('Folder', esc(w.folder) or '—'),
                     ('Full path', esc(e.file_path or e.path))]
        else:
            rows += [('Item', esc(w.item)), ('Where', esc(e.path))]
            if e.file_path:
                rows.append(('Program file', esc(e.file_path)))
        rows.append(('Belongs to', esc(w.place)))
        if w.note:
            rows.append(('Note', f'<span style="color:#ff9f1a;">{esc(w.note)}</span>'))
        if e.found_by:
            rows.append(('Found by', esc(e.found_by)))
        if basis:
            rows.append(('Detection', esc(basis)))
        rows += [('Why flagged', esc(e.reason)),
                 ('Detail', esc(e.detail or 'No additional information.'))]
        body = ''.join(f'<p style="margin:6px 0 0 0;"><b>{k}:</b><br>{v}</p>' for k, v in rows)
        return (f'<div style="font-family: Consolas, Menlo, monospace; font-size: 9pt;">'
                f'{head}{body}</div>')

    def _update_actions(self) -> None:
        sel = self._selected()
        e = self._current()
        busy = self._busy
        blockable = [x for x in sel if x.blockable]
        restorable = len(sel) == 1 and sel[0].blocked and bool(sel[0].quarantine_name)
        self._style_block(not restorable)
        if restorable:
            self._btn_block.setText('Restore File')
            self._btn_block.setEnabled(not busy)
            self._block_note.setText('Puts the file back where it was, with its original '
                                     'permissions.')
        elif len(blockable) > 1:
            files = sum(1 for x in blockable if x.threat_type == 'file')
            self._btn_block.setText(f'Quarantine {len(blockable)} Selected'
                                    if files != len(blockable) else
                                    f'Quarantine {len(blockable)} Files')
            self._btn_block.setEnabled(not busy)
            self._block_note.setText('Moves them to the quarantine folder, where they cannot '
                                     'run. You can restore them later.')
        elif len(blockable) == 1:
            x = blockable[0]
            self._btn_block.setText(x.block_label())
            self._btn_block.setEnabled(not busy)
            notes = {
                'file':     'Moves the file to the quarantine folder, where it cannot run. '
                            'You can restore it later.',
                'process':  'Stops the running program immediately.',
                'registry': 'Deletes the startup entry from the registry.',
                'task':     'Disables the scheduled task so it no longer runs.',
                'service':  'Stops and disables the Windows service.',
            }
            note = notes.get(x.threat_type, '')
            if av_system.quarantine_needs_admin(x):
                note += ' It belongs to the system, so macOS asks for your password.'
            self._block_note.setText(note)
        else:
            self._btn_block.setEnabled(False)
            if e is not None and e.blocked:
                self._btn_block.setText(e.status_label)
                self._block_note.setText(e.action)
            elif e is not None and e.threat_type == 'info':
                self._btn_block.setText('Nothing to Remove')
                self._block_note.setText('This is a warning about your system settings — '
                                         'follow the steps in the details to fix it.')
            else:
                self._btn_block.setText('Quarantine')
                self._block_note.setText('' if e is None else 'Nothing to remove.')
        path = self._path_of(e) if e is not None else ''
        self._btn_reveal.setEnabled(bool(path) and os.path.exists(path))
        self._btn_copy.setEnabled(bool(path))
        w = av_location.describe(e) if e is not None else None
        self._btn_ignore.setEnabled(bool(w and w.root) and not (e and e.ignored) and not busy)

    def _path_of(self, e: ThreatEntry) -> str:
        if e.blocked and e.quarantine_name:
            return os.path.join(av_system.QUARANTINE_DIR, e.quarantine_name)
        return e.file_path or (e.path if e.threat_type == 'file' else '')

    # ── actions ───────────────────────────────────────────────────────────────

    def _reveal(self) -> None:
        e = self._current()
        if e is not None and self._path_of(e):
            reveal_in_file_manager(self._path_of(e))

    def _copy_path(self) -> None:
        e = self._current()
        if e is not None:
            path = e.file_path or e.path
            QGuiApplication.clipboard().setText(path)
            self._block_note.setText(f'Copied: {path}')

    def _on_primary(self) -> None:
        sel = self._selected()
        if len(sel) == 1 and sel[0].blocked and sel[0].quarantine_name:
            self._restore(sel[0])
        else:
            self._quarantine([e for e in sel if e.blockable])

    def _quarantine(self, entries: List[ThreatEntry]) -> None:
        if not entries or self._busy:
            return
        admin = any(av_system.quarantine_needs_admin(e) for e in entries)
        if len(entries) == 1:
            e = entries[0]
            what = {
                'file':     f'Quarantine this file?\n\n{e.file_path or e.path}\n\nIt is moved '
                            f'to ST\'s quarantine folder, where it cannot run. You can restore '
                            f'it later (Quarantine…).',
                'process':  f'Stop this program?\n\n{e.path}\n\nSave any related work first.',
                'registry': f'Remove this startup entry?\n\n{e.path}\n\nThe program will no '
                            f'longer start at logon.',
                'task':     f'Disable this scheduled task?\n\n{e.task_name}',
                'service':  f'Stop and disable this service?\n\n{e.svc_name}',
            }.get(e.threat_type, f'Remove this threat?\n\n{e.path}')
        else:
            what = (f'Quarantine {len(entries)} selected findings?\n\n{where_text(entries, rich=False)}'
                    f'\n\nFiles are moved to ST\'s quarantine folder, where they cannot run. '
                    f'You can restore them later (Quarantine…).')
        if admin:
            what += ('\n\nSome of these files belong to the system (administrator), so macOS will '
                     'ask for your password once.')
        if QMessageBox.warning(self, 'ST-AntiVirus — Confirm', what,
                               QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return
        self._set_busy(True, f'Quarantining {len(entries)}…')
        call_async(self, lambda: av_system.block_threats(entries, allow_admin=True),
                   self._after_quarantine)

    def _after_quarantine(self, results) -> None:
        self._set_busy(False)
        if not isinstance(results, list):            # the call itself failed
            results = []
        ok = [r for r in results if r[1]]
        bad = [r for r in results if not r[1]]
        self._model.refresh()
        self._update_count()
        self._refresh_summary()
        self._on_sel()
        if ok and not bad:
            self._status_lbl.setText(f'Quarantined {len(ok)} — they can no longer run. '
                                     f'Restore them from Quarantine… if needed.')
        elif bad:
            self._status_lbl.setText(f'Quarantined {len(ok)}, could not remove {len(bad)}.')
            reasons = sorted({msg for _t, _ok, msg in bad})
            QMessageBox.warning(
                self, 'ST-AntiVirus — Not everything was removed',
                f'{len(bad)} could not be removed:\n\n' + '\n'.join(f'• {r}' for r in reasons[:5])
                + ('\n\nTip: run ST-SoftwareTool as Administrator.' if IS_WINDOWS else ''))

    def _restore(self, e: ThreatEntry) -> None:
        if self._busy:
            return
        path = e.file_path or e.path
        if QMessageBox.question(
                self, 'ST-AntiVirus — Restore',
                f'Put this file back where it was?\n\n{path}\n\nIt was flagged as '
                f'"{e.category}". Only restore it if you trust it.',
                QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return
        qname = e.quarantine_name
        self._set_busy(True, 'Restoring…')
        call_async(self, lambda: av_system.restore_quarantined(qname),
                   lambda res: self._after_restore(qname, res))

    def _after_restore(self, qname: str, res) -> None:
        self._set_busy(False)
        ok, msg = res if isinstance(res, tuple) else (False, str(res))
        if ok:
            self.mark_restored(qname, msg)
            self._status_lbl.setText(msg)
        else:
            QMessageBox.warning(self, 'ST-AntiVirus — Restore failed', msg)

    def mark_restored(self, qname: str, msg: str) -> None:
        for e in self._model.entries():
            if e.quarantine_name == qname:
                e.blocked, e.auto, e.quarantine_name = False, False, ''
                e.action, e.action_at, e.action_error = msg, f'{datetime.now():%H:%M}', ''
        self._model.refresh()
        self._update_count()
        self._refresh_summary()
        self._on_sel()

    def mark_deleted(self, qname: str) -> None:
        for e in self._model.entries():
            if e.quarantine_name == qname:
                e.quarantine_name = ''
                e.action = 'Quarantined, then deleted permanently'
        self._model.refresh()
        self._refresh_summary()
        self._on_sel()

    def _ignore_location(self) -> None:
        e = self._current()
        if e is None:
            return
        w = av_location.describe(e)
        if not w.root:
            return
        inside = [x for x in self._model.entries()
                  if _is_finding(x) and av_location.is_under(x.file_path or x.path, w.root)]
        if QMessageBox.question(
                self, 'ST-AntiVirus — Ignore Location',
                f'Ignore {w.owner}?\n\n{w.root}\n\nScans skip this folder from now on (also the '
                f'hourly scan), and the {len(inside)} finding(s) inside it are marked Ignored. '
                f'Nothing is deleted. You can undo this in Quarantine… › Ignored locations.',
                QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return
        paths = self.ignored_locations()
        if w.root not in paths:
            paths.append(w.root)
        self._set_ignored(paths)
        for x in inside:
            x.ignored = True
        self._model.refresh()
        self._refresh_summary()
        self._on_sel()
        self._status_lbl.setText(f'Ignoring {w.root} in later scans.')

    def unignore(self, path: str) -> None:
        self._set_ignored([p for p in self.ignored_locations() if p != path])
        for x in self._model.entries():
            if x.ignored and av_location.is_under(x.file_path or x.path, path):
                x.ignored = False
        self._model.refresh()
        self._refresh_summary()
        self._on_sel()

    def _set_busy(self, busy: bool, text: str = '') -> None:
        self._busy = busy
        if text:
            self._status_lbl.setText(text)
        self._btn_manage.setEnabled(not busy)
        self._update_actions()

    def open_manager(self) -> None:
        _ManageDialog(self).exec()

    # ── cleanup ───────────────────────────────────────────────────────────────

    def set_theme(self, theme: str) -> None:
        self._theme = theme or ''
        self._style_block(getattr(self, '_block_red', True))

    def _style_block(self, red: bool) -> None:
        """The Quarantine button is red (Restore File is not); in the glass themes it is their
        red glass pill (ui/glass.py button_rules), elsewhere plain red."""
        from ui import glass
        self._block_red = red
        b = self._btn_block
        if glass.is_glass(getattr(self, '_theme', '')):
            b.setStyleSheet('')
            b.setObjectName('dangerButton' if red else '')
            b.style().unpolish(b)
            b.style().polish(b)
        else:
            b.setObjectName('')
            b.setStyleSheet(self._red_style if red else '')

    def cleanup(self) -> None:
        self._stats_timer.stop()
        if self._worker and self._worker.isRunning():
            self._mgr.stop()
            self._worker.wait(3000)


# ── quarantine & ignored locations ────────────────────────────────────────────

class _ManageDialog(QDialog):
    """Quarantined files (restore / delete) and the locations scans ignore."""

    def __init__(self, view: AntivirusView):
        super().__init__(view)
        self._view = view
        self.setWindowTitle('ST-AntiVirus — Quarantine & Ignored Locations')
        self.resize(860, 480)
        root = QVBoxLayout(self)
        self._tabs = QTabWidget()
        root.addWidget(self._tabs, 1)

        qw = QWidget()
        ql = QVBoxLayout(qw)
        info = QLabel(f'Files ST moved out of the way. They cannot run while they are here:\n'
                      f'{av_system.QUARANTINE_DIR}')
        info.setWordWrap(True)
        info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ql.addWidget(info)
        self._qtable = QTableWidget(0, 4)
        self._qtable.setHorizontalHeaderLabels(['File', 'Was in', 'Quarantined', 'Why'])
        self._qtable.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._qtable.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._qtable.setTextElideMode(Qt.ElideMiddle)
        self._qtable.verticalHeader().setVisible(False)
        self._qtable.horizontalHeader().setStretchLastSection(True)
        for col, w in enumerate((180, 330, 140)):
            self._qtable.setColumnWidth(col, w)
        ql.addWidget(self._qtable, 1)
        qb = QHBoxLayout()
        self._btn_restore = QPushButton('Restore')
        self._btn_restore.clicked.connect(self._restore)
        self._btn_delete = QPushButton('Delete Permanently…')
        self._btn_delete.clicked.connect(self._delete)
        btn_open = QPushButton('Open Quarantine Folder')
        btn_open.clicked.connect(lambda: reveal_in_file_manager(av_system.QUARANTINE_DIR))
        qb.addWidget(self._btn_restore)
        qb.addWidget(self._btn_delete)
        qb.addStretch()
        qb.addWidget(btn_open)
        ql.addLayout(qb)
        self._tabs.addTab(qw, 'Quarantined files')

        iw = QWidget()
        il = QVBoxLayout(iw)
        il.addWidget(QLabel('Scans skip these folders (the hourly scan too). '
                            'Findings inside them are not reported.'))
        self._ilist = QListWidget()
        il.addWidget(self._ilist, 1)
        ib = QHBoxLayout()
        self._btn_unignore = QPushButton('Stop Ignoring')
        self._btn_unignore.clicked.connect(self._unignore)
        ib.addWidget(self._btn_unignore)
        ib.addStretch()
        il.addLayout(ib)
        self._tabs.addTab(iw, 'Ignored locations')

        close_row = QHBoxLayout()
        close_row.addStretch()
        btn_close = QPushButton('Close')
        btn_close.clicked.connect(self.accept)
        close_row.addWidget(btn_close)
        root.addLayout(close_row)
        self._reload()

    def _reload(self) -> None:
        items = av_system.list_quarantine()
        self._qtable.setRowCount(0)
        for m in items:
            r = self._qtable.rowCount()
            self._qtable.insertRow(r)
            when = (m.get('quarantined_at') or '').replace('T', '  ')[:17]
            orig = m.get('original_path', '')
            cells = (m.get('original_name', ''), os.path.dirname(orig), when,
                     m.get('category', '') + ('' if m.get('exists') else '  (file missing)'))
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(orig if c in (0, 1) else text)
                item.setData(Qt.UserRole, m.get('quarantine_name', ''))
                self._qtable.setItem(r, c, item)
        self._tabs.setTabText(0, f'Quarantined files ({len(items)})')
        ignored = self._view.ignored_locations()
        self._ilist.clear()
        self._ilist.addItems(ignored)
        self._tabs.setTabText(1, f'Ignored locations ({len(ignored)})')

    def _selected_qnames(self) -> List[str]:
        rows = sorted({i.row() for i in self._qtable.selectedIndexes()})
        return [self._qtable.item(r, 0).data(Qt.UserRole) for r in rows if self._qtable.item(r, 0)]

    def _restore(self) -> None:
        names = self._selected_qnames()
        if not names:
            return
        if QMessageBox.question(self, 'Restore', f'Put {len(names)} file(s) back where they were?',
                                QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return
        msgs = []
        for q in names:
            ok, msg = av_system.restore_quarantined(q)
            if ok:
                self._view.mark_restored(q, msg)
            else:
                msgs.append(msg)
        self._reload()
        if msgs:
            QMessageBox.warning(self, 'Restore', '\n'.join(sorted(set(msgs))[:5]))

    def _delete(self) -> None:
        names = self._selected_qnames()
        if not names:
            return
        if QMessageBox.warning(self, 'Delete Permanently',
                               f'Delete {len(names)} quarantined file(s) for good? '
                               f'This cannot be undone.',
                               QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return
        for q in names:
            ok, _msg = av_system.delete_quarantined(q)
            if ok:
                self._view.mark_deleted(q)
        self._reload()

    def _unignore(self) -> None:
        item = self._ilist.currentItem()
        if item is not None:
            self._view.unignore(item.text())
            self._reload()
