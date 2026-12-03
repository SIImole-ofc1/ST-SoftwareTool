"""Automation tab: build one-click buttons that run a list of steps (core/automation.py).

Left: your automations, each with a ▶ Run button; New Automation and Add Template ▾.
Right: the selected automation — its name and steps (add, edit, reorder, remove), Run / Stop,
Duplicate, Delete, and how the last run went step by step.
Steps run on a worker thread so waits never freeze ST; steps that control ST itself are done
on the UI thread. Everything is saved in settings['automations'] right away.

Each automation can have a system-wide shortcut ("Run with shortcut", core/hotkeys.py) that
runs it from any app, also while ST's window is closed. Shortcut and typing steps go to the
app you were using before ST (ST steps aside first) or to an app you choose.
"""
from __future__ import annotations

import copy
import threading
import time
from datetime import datetime
from typing import Callable, List, Optional

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QCursor, QFont, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QKeySequenceEdit, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QSpinBox, QSplitter, QToolButton, QVBoxLayout, QWidget,
)

from core import automation as auto
from core.osinfo import IS_MAC, IS_WINDOWS

_OK, _FAIL, _RUN = '✓', '✗', '▶'


# ── running ───────────────────────────────────────────────────────────────────

class _Runner(QThread):
    step_started = Signal(int)
    step_done = Signal(int, bool, str)
    ui_request = Signal(dict)
    all_done = Signal(int, int, bool)          # ok count, failed count, stopped

    def __init__(self, steps: List[dict], parent=None):
        super().__init__(parent)
        self._steps = copy.deepcopy(steps)
        self._stop = False
        self._ui_event = threading.Event()
        self._ui_result = (False, '')

    def stop(self) -> None:
        self._stop = True
        self._ui_event.set()

    def ui_answer(self, ok: bool, msg: str) -> None:
        self._ui_result = (ok, msg)
        self._ui_event.set()

    def _ui(self, step: dict):
        self._ui_event.clear()
        self.ui_request.emit(step)
        if not self._ui_event.wait(60):
            return False, 'ST did not answer'
        return self._ui_result

    def run(self) -> None:
        good = bad = 0
        for i, step in enumerate(self._steps):
            if self._stop:
                break
            self.step_started.emit(i)
            if step.get('type') in ('keys', 'type_text') and not step.get('target'):
                self._ui({'type': '_yield_focus'})     # ST steps aside: the keys go to that app
                time.sleep(0.5)
            ok, msg = auto.run_step(step, ui=self._ui, should_stop=lambda: self._stop)
            good, bad = good + ok, bad + (not ok)
            self.step_done.emit(i, ok, msg)
        self.all_done.emit(good, bad, self._stop)


# ── recording a shortcut ──────────────────────────────────────────────────────

_QT_NAMES = {Qt.Key_Return: 'return', Qt.Key_Enter: 'return', Qt.Key_Tab: 'tab',
             Qt.Key_Space: 'space', Qt.Key_Backspace: 'backspace', Qt.Key_Escape: 'esc',
             Qt.Key_Delete: 'delete', Qt.Key_Left: 'left', Qt.Key_Right: 'right', Qt.Key_Up: 'up',
             Qt.Key_Down: 'down', Qt.Key_Home: 'home', Qt.Key_End: 'end',
             Qt.Key_PageUp: 'pageup', Qt.Key_PageDown: 'pagedown',
             **{getattr(Qt, f'Key_F{i}'): f'f{i}' for i in range(1, 13)}}
_SHIFTED = {'!': '1', '@': '2', '#': '3', '$': '4', '%': '5', '^': '6', '&': '7', '*': '8',
            '(': '9', ')': '0', '_': '-', '+': '=', '{': '[', '}': ']', '|': '\\', ':': ';',
            '"': "'", '<': ',', '>': '.', '?': '/', '~': '`'}
_QT_FROM_NAME = {'return': 'Return', 'tab': 'Tab', 'space': 'Space', 'backspace': 'Backspace',
                 'esc': 'Esc', 'escape': 'Esc', 'delete': 'Del', 'left': 'Left', 'right': 'Right',
                 'up': 'Up', 'down': 'Down', 'home': 'Home', 'end': 'End', 'pageup': 'PgUp',
                 'pagedown': 'PgDown', **{f'f{i}': f'F{i}' for i in range(1, 13)}}


def keys_from_sequence(seq: QKeySequence) -> str:
    """A recorded QKeySequence -> our text ("cmd+shift+4", "ctrl+alt+t"); '' if unusable."""
    if seq.isEmpty():
        return ''
    comb = seq[0]
    mods, key = comb.keyboardModifiers(), comb.key()
    parts = []
    shifted = False
    if IS_MAC:      # Qt calls ⌘ "Control" and ⌃ "Meta" on a Mac
        for flag, name in ((Qt.MetaModifier, 'ctrl'), (Qt.AltModifier, 'option'),
                           (Qt.ShiftModifier, 'shift'), (Qt.ControlModifier, 'cmd')):
            if mods & flag:
                parts.append(name)
    else:
        for flag, name in ((Qt.ControlModifier, 'ctrl'), (Qt.AltModifier, 'alt'),
                           (Qt.ShiftModifier, 'shift'), (Qt.MetaModifier, 'win')):
            if mods & flag:
                parts.append(name)
    name = _QT_NAMES.get(key)
    if name is None:
        code = key.value if hasattr(key, 'value') else int(key)
        if not 0x20 < code < 0x7F:
            return ''
        ch = chr(code).lower()
        if ch in _SHIFTED:                    # Shift+1 is recorded as "!": the key is 1
            ch, shifted = _SHIFTED[ch], True
        name = ch
    if shifted and 'shift' not in parts:
        parts.append('shift')
    return '+'.join(parts + [name])


def sequence_from_keys(text: str) -> QKeySequence:
    try:
        mods, key = auto.parse_keys(text)
    except ValueError:
        return QKeySequence()
    qt = ({'cmd': 'Ctrl', 'command': 'Ctrl', 'ctrl': 'Meta', 'control': 'Meta', 'option': 'Alt',
           'alt': 'Alt', 'opt': 'Alt', 'shift': 'Shift'} if IS_MAC else
          {'ctrl': 'Ctrl', 'control': 'Ctrl', 'alt': 'Alt', 'shift': 'Shift', 'win': 'Meta',
           'cmd': 'Meta', 'windows': 'Meta'})
    parts = [qt[m] for m in mods] + [_QT_FROM_NAME.get(key, key.upper())]
    return QKeySequence.fromString('+'.join(parts), QKeySequence.PortableText)


class ShortcutEdit(QWidget):
    """Click it and press a shortcut; Clear removes it. text() / set_text() use our format."""
    changed = Signal(str)

    def __init__(self, text: str = '', parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._edit = QKeySequenceEdit()
        try:
            self._edit.setMaximumSequenceLength(1)
        except AttributeError:
            pass
        self._edit.setToolTip('Click here, then press the shortcut')
        self._edit.editingFinished.connect(self._done)
        self._clear = QPushButton('Clear')
        self._clear.clicked.connect(lambda: (self._edit.clear(), self._done()))
        lay.addWidget(self._edit, 1)
        lay.addWidget(self._clear)
        self.set_text(text)

    def text(self) -> str:
        return keys_from_sequence(self._edit.keySequence())

    def set_text(self, text: str) -> None:
        self._edit.blockSignals(True)
        self._edit.setKeySequence(sequence_from_keys(text) if text else QKeySequence())
        self._edit.blockSignals(False)

    def _done(self) -> None:
        self.changed.emit(self.text())


# ── editing one step ──────────────────────────────────────────────────────────

class StepDialog(QDialog):
    """Add or edit one step: pick its kind, then fill in what it needs."""

    def __init__(self, parent=None, step: Optional[dict] = None, kind: Optional[str] = None):
        super().__init__(parent)
        self.setWindowTitle('Automation — Step')
        self.setMinimumWidth(520)
        self._step = dict(step or {'type': kind or 'open_app'})
        root = QVBoxLayout(self)
        top = QFormLayout()
        self.kind = QComboBox()
        for key, label in auto.STEP_TYPES.items():
            self.kind.addItem(label, key)
        self.kind.setCurrentIndex(max(0, self.kind.findData(self._step.get('type'))))
        self.kind.currentIndexChanged.connect(self._rebuild)
        top.addRow('Step:', self.kind)
        root.addLayout(top)
        self._box = QWidget()
        self._form = QFormLayout(self._box)
        self._form.setContentsMargins(0, 6, 0, 0)
        root.addWidget(self._box)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet('color: #888888; font-size: 11px;')
        root.addWidget(self.hint)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._fields = {}
        self._rebuild()

    # fields per kind
    def _clear(self):
        while self._form.rowCount():
            self._form.removeRow(0)
        self._fields = {}

    def _line(self, key, label, placeholder='', browse=None):
        edit = QLineEdit(str(self._step.get(key, '')))
        edit.setPlaceholderText(placeholder)
        self._fields[key] = edit
        if browse:
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            btn = QPushButton(browse[0])
            btn.clicked.connect(lambda: browse[1](edit))
            row.addWidget(btn)
            holder = QWidget()
            holder.setLayout(row)
            row.setContentsMargins(0, 0, 0, 0)
            self._form.addRow(label, holder)
        else:
            self._form.addRow(label, edit)
        return edit

    def _rebuild(self, *_):
        kind = self.kind.currentData()
        if kind != self._step.get('type'):
            self._step = {'type': kind}
        self._clear()
        s = self._step
        hint = ''
        if kind == 'open_app':
            self._line('app', 'App:', 'e.g. Safari, Terminal, Notes' if IS_MAC
                       else 'e.g. notepad, wt, or choose the .exe', ('Choose…', self._choose_app))
            hint = 'The app’s name or where it is. If it is already open, it comes to the front.'
        elif kind == 'quit_app':
            combo = QComboBox()
            combo.setEditable(True)
            combo.addItems(auto.running_app_names())
            combo.setCurrentText(s.get('app', ''))
            combo.lineEdit().setPlaceholderText('App name, e.g. Safari' if IS_MAC
                                                else 'Program name, e.g. notepad')
            self._fields['app'] = combo
            self._form.addRow('App:', combo)
            hint = 'Asks the app to quit, like ⌘Q / closing it — it can ask you to save first.'
        elif kind == 'open_url':
            self._line('url', 'Website:', 'e.g. https://github.com')
        elif kind == 'open_path':
            self._line('path', 'File or folder:', '', ('Choose…', self._choose_path))
        elif kind == 'hide_all':
            hint = ('Hides every other app’s windows so you see the desktop. Nothing is closed.'
                    if IS_MAC else 'Minimises every window so you see the desktop.')
        elif kind == 'quit_all':
            self._line('keep', 'Keep open:', 'comma-separated app names').setText(
                s.get('keep', auto.KEEP_DEFAULT))
            hint = ('Asks every app to quit (apps with unsaved work ask you first). '
                    + ('Finder and ST always stay.' if IS_MAC else 'ST and the taskbar stay.'))
        elif kind == 'shell':
            edit = QPlainTextEdit(s.get('command', ''))
            edit.setPlaceholderText('e.g. open ~/Downloads' if IS_MAC else 'e.g. start notepad')
            edit.setFixedHeight(70)
            self._fields['command'] = edit
            self._form.addRow('Command:', edit)
            wait = QCheckBox('Wait until it finishes before the next step')
            wait.setChecked(bool(s.get('wait', False)))
            self._fields['wait'] = wait
            self._form.addRow('', wait)
            hint = 'Runs in your ' + ('shell (zsh)' if IS_MAC else 'command prompt') + \
                   ', as you — like typing it in a terminal.'
        elif kind == 'wait':
            spin = QDoubleSpinBox()
            spin.setRange(0.1, 3600)
            spin.setDecimals(1)
            spin.setSuffix(' s')
            spin.setValue(float(s.get('seconds', 1)))
            self._fields['seconds'] = spin
            self._form.addRow('Wait:', spin)
            hint = 'Gives an app time to open before the next step.'
        elif kind == 'click':
            xs, ys = QSpinBox(), QSpinBox()
            for sp, key in ((xs, 'x'), (ys, 'y')):
                sp.setRange(-20000, 20000)
                sp.setValue(int(s.get(key, 0)))
                self._fields[key] = sp
            pos = QHBoxLayout()
            pos.addWidget(QLabel('x'))
            pos.addWidget(xs)
            pos.addWidget(QLabel('y'))
            pos.addWidget(ys)
            self._pick = QPushButton('Pick position on screen…')
            self._pick.clicked.connect(self._start_pick)
            pos.addWidget(self._pick)
            holder = QWidget()
            pos.setContentsMargins(0, 0, 0, 0)
            holder.setLayout(pos)
            self._form.addRow('Where:', holder)
            btn = QComboBox()
            for label, key in (('Left click', 'left'), ('Right click', 'right'),
                               ('Double-click', 'double')):
                btn.addItem(label, key)
            btn.setCurrentIndex(max(0, btn.findData(s.get('button', 'left'))))
            self._fields['button'] = btn
            self._form.addRow('Click:', btn)
            rep = QSpinBox()
            rep.setRange(1, 100000)
            rep.setValue(int(s.get('repeat', 1)))
            rep.setSuffix(' time(s)')
            gap = QDoubleSpinBox()
            gap.setRange(0.05, 3600)
            gap.setDecimals(2)
            gap.setSuffix(' s')
            gap.setValue(float(s.get('interval', 1.0)))
            self._fields['repeat'], self._fields['interval'] = rep, gap
            rr = QHBoxLayout()
            rr.addWidget(rep)
            rr.addWidget(QLabel('every'))
            rr.addWidget(gap)
            rr.addStretch()
            rh = QWidget()
            rr.setContentsMargins(0, 0, 0, 0)
            rh.setLayout(rr)
            self._form.addRow('Repeat:', rh)
            hint = ('Pick position: you get 3 seconds to move the mouse to the spot. Repeat '
                    'makes it an auto-clicker (Stop ends it). '
                    + ('Needs Privacy & Security › Accessibility for ST.' if IS_MAC else ''))
        elif kind == 'keys':
            rec = ShortcutEdit(s.get('keys', ''))
            self._form.addRow('Shortcut:', rec)
            text = self._line('keys', 'Or type it:', 'e.g. cmd+shift+4' if IS_MAC else 'e.g. ctrl+alt+t')
            rec.changed.connect(lambda t: text.setText(t) if t else None)
            text.editingFinished.connect(lambda: rec.set_text(text.text()))
            self._target_row(s, 'Press it in:')
            hint = ('Click the Shortcut box and press the keys (or type them joined with +: '
                    + ('cmd, ctrl, option, shift' if IS_MAC else 'ctrl, alt, shift, win')
                    + '). They are pressed in the app you choose — by default the app you were '
                    'using before ST: ST steps aside first, so it works from the ▶ button too. '
                    'To run this automation with a shortcut of its own, use "Run with shortcut" '
                    'next to its name.'
                    + (' Needs Privacy & Security › Accessibility for ST (ST asks the first time).'
                       if IS_MAC else ''))
        elif kind == 'type_text':
            edit = QPlainTextEdit(s.get('text', ''))
            edit.setFixedHeight(70)
            self._fields['text'] = edit
            self._form.addRow('Text:', edit)
            self._target_row(s, 'Type it into:')
            hint = ('Typed into the app you choose — by default the app you were using before '
                    'ST (ST steps aside first).'
                    + (' Needs Privacy & Security › Accessibility for ST (ST asks the first time).'
                       if IS_MAC else ''))
        elif kind == 'st':
            combo = QComboBox()
            for key, label in auto.ST_ACTIONS.items():
                combo.addItem(label, key)
            combo.setCurrentIndex(max(0, combo.findData(s.get('action', 'show_window'))))
            self._fields['action'] = combo
            self._form.addRow('Do:', combo)
            tab = QComboBox()
            for name in auto.ST_TABS:
                tab.addItem(name.replace('  ★', ''), name)
            tab.setCurrentIndex(max(0, tab.findData(s.get('tab', 'App Manager'))))
            self._fields['tab'] = tab
            self._form.addRow('Tab:', tab)
            tab.setEnabled(combo.currentData() == 'gui')
            combo.currentIndexChanged.connect(lambda *_: tab.setEnabled(combo.currentData() == 'gui'))
        elif kind == 'notify':
            self._line('text', 'Message:', 'e.g. All set!')
        elif kind == 'claude_open':
            hint = ('Opens the Claude app (or brings it to the front). Without the app, a new '
                    'chat opens on claude.ai in your browser.')
        elif kind == 'claude_ask':
            edit = QPlainTextEdit(s.get('prompt', ''))
            edit.setPlaceholderText('e.g. Summarise the news about electric cars in 5 points')
            edit.setFixedHeight(90)
            self._fields['prompt'] = edit
            self._form.addRow('Ask:', edit)
            where = QComboBox()
            where.addItem('The Claude app' + ('' if auto.claude_app_path() or IS_WINDOWS
                                              else ' (not installed: claude.ai is used)'), 'app')
            where.addItem('claude.ai in the browser', 'web')
            where.setCurrentIndex(max(0, where.findData(s.get('where', 'app'))))
            self._fields['where'] = where
            self._form.addRow('In:', where)
            new_chat = QCheckBox('Start a new chat')
            new_chat.setChecked(bool(s.get('new_chat', True)))
            self._fields['new_chat'] = new_chat
            self._form.addRow('', new_chat)
            send = QCheckBox('Send it (press Return) — untick to finish writing it yourself')
            send.setChecked(bool(s.get('send', True)))
            self._fields['send'] = send
            self._form.addRow('', send)
            hint = ('Brings Claude to the front, starts a new chat and types your question in '
                    '(each new line with Shift+Return), then sends it. Leave it empty to just '
                    'open a new chat. On claude.ai the question is filled into a new chat.'
                    + (' Typing needs Privacy & Security › Accessibility for ST (ST asks the '
                       'first time).' if IS_MAC else ''))
        elif kind == 'volume':
            act = QComboBox()
            for key, label in auto.VOLUME_ACTIONS.items():
                act.addItem(label, key)
            act.setCurrentIndex(max(0, act.findData(s.get('action', 'set'))))
            self._fields['action'] = act
            self._form.addRow('Do:', act)
            level = QSpinBox()
            level.setRange(0, 100)
            level.setSuffix(' %')
            level.setValue(int(s.get('level', 50)))
            self._fields['level'] = level
            self._form.addRow('Volume:', level)
            level.setEnabled(act.currentData() == 'set')
            act.currentIndexChanged.connect(lambda *_: level.setEnabled(act.currentData() == 'set'))
        elif kind == 'media':
            act = QComboBox()
            for key, label in auto.MEDIA_ACTIONS.items():
                act.addItem(label, key)
            act.setCurrentIndex(max(0, act.findData(s.get('action', 'playpause'))))
            self._fields['action'] = act
            self._form.addRow('Do:', act)
            hint = ('For Apple Music, Spotify and players in a browser (then like the ⏯ ⏭ ⏮ '
                    'keys).' if IS_MAC else 'For the player Windows shows (Spotify, a browser '
                    '…), like the ⏯ ⏭ ⏮ keys.')
        elif kind == 'speak':
            self._line('text', 'Say:', 'e.g. Time for a break!')
            hint = 'Read out loud with the ' + ('Mac’s' if IS_MAC else 'Windows') + ' voice.'
        elif kind == 'dark_mode':
            mode = QComboBox()
            for key, label in auto.DARK_MODES.items():
                mode.addItem(label, key)
            mode.setCurrentIndex(max(0, mode.findData(s.get('mode', 'toggle'))))
            self._fields['mode'] = mode
            self._form.addRow('Switch to:', mode)
            hint = (('The whole Mac switches (macOS asks once to let ST control System Events).'
                     if IS_MAC else 'Windows and its apps switch.'))
        elif kind == 'screenshot':
            self._line('folder', 'Save in:', '~/Desktop', ('Choose…', self._choose_folder)
                       ).setText(s.get('folder', '~/Desktop'))
            hint = ('The whole screen, saved as a picture. '
                    + ('macOS asks once to allow screen recording for ST.' if IS_MAC else ''))
        elif kind == 'clipboard':
            edit = QPlainTextEdit(s.get('text', ''))
            edit.setFixedHeight(70)
            self._fields['text'] = edit
            self._form.addRow('Text:', edit)
            hint = 'Ready to paste anywhere with ' + ('⌘V.' if IS_MAC else 'Ctrl+V.')
        elif kind == 'lock':
            hint = ('Locks the screen, like ' + ('⌃⌘Q (needs Privacy & Security › Accessibility '
                                                  'for ST).' if IS_MAC else 'Win+L.'))
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))

    def _target_row(self, s: dict, label: str) -> None:
        combo = QComboBox()
        combo.setEditable(True)
        combo.addItem('')                     # shown as the placeholder below
        combo.addItems(auto.running_app_names())
        combo.setCurrentText(s.get('target', ''))
        combo.lineEdit().setPlaceholderText('The app you were using before ST')
        combo.setToolTip('Leave empty for the app you were using before ST, or pick / type an '
                         'app: it is brought to the front (opened if needed) first.')
        self._fields['target'] = combo
        self._form.addRow(label, combo)

    # helpers
    def _choose_app(self, edit: QLineEdit):
        if IS_MAC:
            path, _ = QFileDialog.getOpenFileName(self, 'Choose an app', '/Applications',
                                                  'Apps (*.app)')
        else:
            path, _ = QFileDialog.getOpenFileName(self, 'Choose a program', '',
                                                  'Programs (*.exe *.lnk *.bat *.cmd);;All files (*)')
        if path:
            edit.setText(path)

    def _choose_folder(self, edit: QLineEdit):
        folder = QFileDialog.getExistingDirectory(self, 'Save screenshots in')
        if folder:
            edit.setText(folder)

    def _choose_path(self, edit: QLineEdit):
        menu = QMenu(self)
        menu.addAction('A file…', lambda: edit.setText(
            QFileDialog.getOpenFileName(self, 'Choose a file')[0] or edit.text()))
        menu.addAction('A folder…', lambda: edit.setText(
            QFileDialog.getExistingDirectory(self, 'Choose a folder') or edit.text()))
        menu.exec(QCursor.pos())

    def _start_pick(self):
        self._count = 3
        self._pick.setEnabled(False)
        self._tick_pick()

    def _tick_pick(self):
        if self._count > 0:
            self._pick.setText(f'Move the mouse there… {self._count}')
            self._count -= 1
            QTimer.singleShot(1000, self._tick_pick)
            return
        x, y = self.cursor_position()
        self._fields['x'].setValue(x)
        self._fields['y'].setValue(y)
        self._pick.setText('Pick position on screen…')
        self._pick.setEnabled(True)

    @staticmethod
    def cursor_position():
        """Where the mouse is, in the coordinates the click step uses (Windows: real pixels)."""
        if IS_WINDOWS:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            return pt.x, pt.y
        pos = QCursor.pos()
        return pos.x(), pos.y()

    def _accept(self):
        step = self.step()
        if step['type'] == 'keys':
            try:
                auto.parse_keys(step.get('keys', ''))
            except ValueError as exc:
                QMessageBox.warning(self, 'Shortcut', str(exc))
                return
        needs = [('app', 'an app'), ('url', 'a website'), ('path', 'a file or folder'),
                 ('command', 'a command')]
        if step['type'] in ('speak', 'clipboard'):
            needs.append(('text', 'the text'))
        for key, need in needs:
            if key in step and not str(step[key]).strip():
                QMessageBox.warning(self, 'Automation', f'Please enter {need}.')
                return
        self.accept()

    def step(self) -> dict:
        out = {'type': self.kind.currentData()}
        for key, w in self._fields.items():
            if isinstance(w, QLineEdit):
                out[key] = w.text().strip()
            elif isinstance(w, QPlainTextEdit):
                out[key] = w.toPlainText().strip() if key == 'command' else w.toPlainText()
            elif isinstance(w, QCheckBox):
                out[key] = w.isChecked()
            elif isinstance(w, (QSpinBox, QDoubleSpinBox)):
                out[key] = w.value()
            elif isinstance(w, QComboBox):
                out[key] = w.currentText().strip() if w.isEditable() else w.currentData()
        if out['type'] == 'st' and out.get('action') != 'gui':
            out.pop('tab', None)
        return out


# ── the tab ───────────────────────────────────────────────────────────────────

class AutomationView(QWidget):
    def __init__(self, parent=None, settings: Optional[dict] = None,
                 save: Optional[Callable[[], None]] = None):
        super().__init__(parent)
        self._settings = settings if settings is not None else {}
        self._save = save or (lambda: None)
        self._items: List[dict] = auto.load(self._settings)
        self._runner: Optional[_Runner] = None
        self._running_id: Optional[str] = None
        self._results: dict = {}            # automation id -> {step index: (ok, msg)}
        self._hotkey_problems: dict = {}    # automation id -> why its shortcut didn't register
        self._by_shortcut = False           # the running automation was started by its shortcut
        from core.hotkeys import HotkeyManager
        self._hotkeys = HotkeyManager(self)
        self._hotkeys.pressed.connect(self._shortcut_pressed)
        self._build_ui()
        self._register_shortcuts()
        self._refresh_list()
        if IS_MAC:      # which app was in front before ST (keys / typing go there)
            self._front_timer = QTimer(self)
            self._front_timer.setInterval(800)
            self._front_timer.timeout.connect(auto.note_front_app)
            self._front_timer.start()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        head = QHBoxLayout()
        col = QVBoxLayout()
        title = QLabel('Automation')
        title.setFont(QFont('Segoe UI', 16, QFont.Bold))
        sub = QLabel('Make one-click buttons: open apps and websites, close or hide every '
                     'window, run commands, click and type — whatever you put in the steps.')
        sub.setWordWrap(True)
        sub.setStyleSheet('color: #888888; font-size: 11px;')
        col.addWidget(title)
        col.addWidget(sub)
        head.addLayout(col, 1)
        self._btn_new = QPushButton('New Automation')
        self._btn_new.clicked.connect(self._new)
        self._btn_tpl = QToolButton()
        self._btn_tpl.setText('Add Template ▾')
        self._btn_tpl.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self._btn_tpl)
        for tpl in auto.templates():
            menu.addAction(tpl['name'], lambda t=tpl: self._add_template(t))
        self._btn_tpl.setMenu(menu)
        head.addWidget(self._btn_new)
        head.addWidget(self._btn_tpl)
        root.addLayout(head)

        split = QSplitter(Qt.Horizontal)
        left = QGroupBox('Your Automations')
        ll = QVBoxLayout(left)
        self._list = QListWidget()
        self._list.setSelectionMode(QAbstractItemView.SingleSelection)
        self._list.currentRowChanged.connect(self._on_select)
        self._list.itemDoubleClicked.connect(lambda *_: self._run_selected())
        ll.addWidget(self._list)
        self._empty = QLabel('No automations yet — press New Automation, or add a template.')
        self._empty.setWordWrap(True)
        self._empty.setStyleSheet('color: #888888;')
        ll.addWidget(self._empty)
        split.addWidget(left)

        right = QGroupBox('Steps')
        rl = QVBoxLayout(right)
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel('Name:'))
        self._name = QLineEdit()
        self._name.editingFinished.connect(self._rename)
        name_row.addWidget(self._name, 1)
        rl.addLayout(name_row)
        hk_row = QHBoxLayout()
        hk_row.addWidget(QLabel('Run with shortcut:'))
        self._hotkey = ShortcutEdit()
        self._hotkey.setToolTip('A keyboard shortcut that runs this automation from any app — '
                                'also while ST is in the background. Click, then press the keys.')
        self._hotkey.changed.connect(self._set_hotkey)
        hk_row.addWidget(self._hotkey, 1)
        rl.addLayout(hk_row)
        self._hotkey_note = QLabel('')
        self._hotkey_note.setWordWrap(True)
        self._hotkey_note.setStyleSheet('color: #888888; font-size: 11px;')
        rl.addWidget(self._hotkey_note)
        self._steps = QListWidget()
        self._steps.setDragDropMode(QAbstractItemView.NoDragDrop)
        self._steps.itemDoubleClicked.connect(lambda *_: self._edit_step())
        self._steps.currentRowChanged.connect(lambda *_: self._update_buttons())
        rl.addWidget(self._steps, 1)
        row = QHBoxLayout()
        self._btn_add = QToolButton()
        self._btn_add.setText('Add Step ▾')
        self._btn_add.setPopupMode(QToolButton.InstantPopup)
        add_menu = QMenu(self._btn_add)
        for group, keys in auto.STEP_GROUPS:              # by topic, e.g. Claude, Sound & Music
            sub = add_menu.addMenu(group)
            for key in keys:
                sub.addAction(auto.STEP_TYPES[key], lambda k=key: self._add_step(k))
        self._btn_add.setMenu(add_menu)
        self._btn_edit = QPushButton('Edit…')
        self._btn_edit.clicked.connect(self._edit_step)
        self._btn_remove = QPushButton('Remove')
        self._btn_remove.clicked.connect(self._remove_step)
        self._btn_up = QPushButton('↑')
        self._btn_up.setMinimumWidth(36)
        self._btn_up.setProperty('compact', True)     # a symbol only: little padding
        self._btn_up.clicked.connect(lambda: self._move_step(-1))
        self._btn_down = QPushButton('↓')
        self._btn_down.setMinimumWidth(36)
        self._btn_down.setProperty('compact', True)
        self._btn_down.clicked.connect(lambda: self._move_step(1))
        for b in (self._btn_add, self._btn_edit, self._btn_remove, self._btn_up, self._btn_down):
            row.addWidget(b)
        row.addStretch()
        rl.addLayout(row)
        bottom = QHBoxLayout()
        self._btn_run = QPushButton('▶  Run')
        self._btn_run.setObjectName('primaryButton')
        self._btn_run.clicked.connect(self._run_selected)
        self._btn_stop = QPushButton('Stop')
        self._btn_stop.clicked.connect(self._stop)
        self._btn_dup = QPushButton('Duplicate')
        self._btn_dup.clicked.connect(self._duplicate)
        self._btn_del = QPushButton('Delete…')
        self._btn_del.clicked.connect(self._delete)
        for b in (self._btn_run, self._btn_stop, self._btn_dup):
            bottom.addWidget(b)
        bottom.addStretch()
        bottom.addWidget(self._btn_del)
        rl.addLayout(bottom)
        self._status = QLabel('')
        self._status.setWordWrap(True)
        self._status.setStyleSheet('color: #888888; font-size: 11px;')
        rl.addWidget(self._status)
        split.addWidget(right)
        split.setSizes([360, 640])
        root.addWidget(split, 1)
        self._update_buttons()

    # ── list of automations ───────────────────────────────────────────────────

    def automations(self) -> List[dict]:
        return self._items

    def _store(self):
        self._settings['automations'] = self._items
        self._save()

    def _current(self) -> Optional[dict]:
        row = self._list.currentRow()
        return self._items[row] if 0 <= row < len(self._items) else None

    def _refresh_list(self, select_id: Optional[str] = None):
        keep = select_id or (self._current() or {}).get('id')
        self._list.blockSignals(True)
        self._list.clear()
        for a in self._items:
            item = QListWidgetItem()
            card = QWidget()
            lay = QHBoxLayout(card)
            lay.setContentsMargins(6, 4, 6, 4)
            run = QPushButton(_RUN)
            run.setMinimumWidth(40)
            run.setProperty('compact', True)
            run.setToolTip(f'Run "{a["name"]}"')
            run.clicked.connect(lambda _=False, i=a['id']: self.run(i))
            lay.addWidget(run)
            keys = a.get('hotkey') or ''
            shortcut = (f'  ·  {auto.pretty_keys(keys)}' + (' ⚠' if a['id'] in self._hotkey_problems else '')
                        if keys else '')
            label = QLabel(f'<b>{a["name"]}</b><br><span style="color:#888888; font-size:11px;">'
                           f'{len(a["steps"])} step{"s" if len(a["steps"]) != 1 else ""}{shortcut}</span>')
            label.setTextFormat(Qt.RichText)
            lay.addWidget(label, 1)
            item.setSizeHint(card.sizeHint())
            self._list.addItem(item)
            self._list.setItemWidget(item, card)
        self._list.blockSignals(False)
        ids = [a['id'] for a in self._items]
        self._list.setCurrentRow(ids.index(keep) if keep in ids else (0 if ids else -1))
        self._empty.setVisible(not self._items)
        self._on_select()

    def _unique(self, name: str) -> str:
        names = {a['name'] for a in self._items}
        if name not in names:
            return name
        n = 2
        while f'{name} {n}' in names:
            n += 1
        return f'{name} {n}'

    def _new(self):
        a = {'id': auto.new_id(), 'name': self._unique('My Automation'), 'steps': []}
        self._items.append(a)
        self._store()
        self._refresh_list(a['id'])
        self._name.setFocus()
        self._name.selectAll()

    def _add_template(self, tpl: dict):
        a = auto.from_template(tpl)
        a['name'] = self._unique(a['name'])
        self._items.append(a)
        self._store()
        self._refresh_list(a['id'])
        self._status.setText(f'Added "{a["name"]}". Press ▶ to run it, or change its steps.')

    def _duplicate(self):
        a = self._current()
        if a is None:
            return
        b = copy.deepcopy(a)
        b['id'], b['name'] = auto.new_id(), self._unique(a['name'] + ' copy')
        self._items.insert(self._items.index(a) + 1, b)
        self._store()
        self._refresh_list(b['id'])

    def _delete(self):
        a = self._current()
        if a is None:
            return
        if QMessageBox.question(self, 'Automation', f'Delete "{a["name"]}"?',
                                QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return
        self._items.remove(a)
        self._store()
        self._refresh_list()

    def _rename(self):
        a = self._current()
        name = self._name.text().strip()
        if a is None or not name or name == a['name']:
            return
        a['name'] = name
        self._store()
        self._refresh_list(a['id'])

    # ── steps ─────────────────────────────────────────────────────────────────

    # ── shortcuts that run an automation ──────────────────────────────────────

    def _register_shortcuts(self):
        self._hotkey_problems = self._hotkeys.set(
            {a['id']: a.get('hotkey', '') for a in self._items if a.get('hotkey')})

    def _set_hotkey(self, text: str):
        a = self._current()
        if a is None:
            return
        if text and any(b is not a and b.get('hotkey') == text for b in self._items):
            other = next(b['name'] for b in self._items if b is not a and b.get('hotkey') == text)
            self._hotkey.set_text(a.get('hotkey', ''))
            self._hotkey_note.setText(f'{auto.pretty_keys(text)} already runs "{other}".')
            return
        if text:
            a['hotkey'] = text
        else:
            a.pop('hotkey', None)
        self._store()
        self._register_shortcuts()
        self._refresh_list(a['id'])

    def _show_hotkey(self, a):
        self._hotkey.setEnabled(a is not None)
        self._hotkey.set_text((a or {}).get('hotkey', ''))
        keys = (a or {}).get('hotkey', '')
        problem = self._hotkey_problems.get((a or {}).get('id'))
        if problem:
            self._hotkey_note.setText(f'⚠ {auto.pretty_keys(keys)}: {problem}. Pick another shortcut.')
        elif keys:
            self._hotkey_note.setText(f'Press {auto.pretty_keys(keys)} anywhere to run it — also '
                                      'while ST is in the background.')
        else:
            self._hotkey_note.setText('')

    def _shortcut_pressed(self, automation_id: str):
        if self.run(automation_id):
            self._by_shortcut = True

    def _on_select(self, *_):
        a = self._current()
        self._name.setEnabled(a is not None)
        self._name.setText(a['name'] if a else '')
        self._show_hotkey(a)
        self._show_steps()
        self._update_buttons()

    def _show_steps(self):
        a = self._current()
        row = self._steps.currentRow()
        self._steps.clear()
        if a is None:
            return
        results = self._results.get(a['id'], {})
        for i, step in enumerate(a['steps']):
            mark = ''
            if i in results:
                ok, msg = results[i]
                mark = (f'{_OK} ' if ok else f'{_FAIL} ')
            item = QListWidgetItem(f'{mark}{i + 1}.  {auto.describe(step)}')
            if i in results:
                item.setToolTip(results[i][1])
                if not results[i][0]:
                    item.setForeground(Qt.red)
            self._steps.addItem(item)
        if not a['steps']:
            hint = QListWidgetItem('No steps yet — use Add Step ▾')
            hint.setFlags(Qt.NoItemFlags)
            self._steps.addItem(hint)
        self._steps.setCurrentRow(min(row, len(a['steps']) - 1) if a['steps'] else -1)

    def _step_row(self) -> int:
        a = self._current()
        row = self._steps.currentRow()
        return row if a and 0 <= row < len(a['steps']) else -1

    def _add_step(self, kind: str):
        a = self._current()
        if a is None:
            self._new()
            a = self._current()
        dlg = StepDialog(self, kind=kind)
        if dlg.exec() != QDialog.Accepted:
            return
        at = self._step_row() + 1 if self._step_row() >= 0 else len(a['steps'])
        a['steps'].insert(at, dlg.step())
        self._results.pop(a['id'], None)
        self._store()
        self._refresh_list(a['id'])
        self._steps.setCurrentRow(at)

    def _edit_step(self):
        a, row = self._current(), self._step_row()
        if row < 0:
            return
        dlg = StepDialog(self, step=a['steps'][row])
        if dlg.exec() != QDialog.Accepted:
            return
        a['steps'][row] = dlg.step()
        self._results.pop(a['id'], None)
        self._store()
        self._show_steps()
        self._steps.setCurrentRow(row)

    def _remove_step(self):
        a, row = self._current(), self._step_row()
        if row < 0:
            return
        del a['steps'][row]
        self._results.pop(a['id'], None)
        self._store()
        self._refresh_list(a['id'])

    def _move_step(self, delta: int):
        a, row = self._current(), self._step_row()
        to = row + delta
        if row < 0 or not 0 <= to < len(a['steps']):
            return
        a['steps'][row], a['steps'][to] = a['steps'][to], a['steps'][row]
        self._results.pop(a['id'], None)
        self._store()
        self._show_steps()
        self._steps.setCurrentRow(to)

    def _update_buttons(self):
        a = self._current()
        running = self._runner is not None and self._runner.isRunning()
        has_step = self._step_row() >= 0
        for b in (self._btn_edit, self._btn_remove):
            b.setEnabled(has_step and not running)
        self._btn_up.setEnabled(has_step and self._step_row() > 0 and not running)
        self._btn_down.setEnabled(has_step and a is not None
                                  and self._step_row() < len(a['steps']) - 1 and not running)
        self._btn_add.setEnabled(not running)
        self._btn_run.setEnabled(a is not None and bool(a and a['steps']) and not running)
        self._btn_stop.setEnabled(running)
        self._btn_dup.setEnabled(a is not None and not running)
        self._btn_del.setEnabled(a is not None and not running)

    # ── running ───────────────────────────────────────────────────────────────

    def _run_selected(self):
        a = self._current()
        if a is not None:
            self.run(a['id'])

    def run(self, automation_id: str) -> bool:
        """Run an automation by id (its ▶ button, the Run button, double-click)."""
        a = next((x for x in self._items if x['id'] == automation_id), None)
        if a is None or not a['steps']:
            return False
        if self._runner is not None and self._runner.isRunning():
            self._status.setText('Another automation is still running — Stop it first.')
            return False
        self._running_id = a['id']
        self._by_shortcut = False
        self._results[a['id']] = {}
        ids = [x['id'] for x in self._items]
        if self._current() is not a:
            self._list.setCurrentRow(ids.index(a['id']))
        self._show_steps()
        self._status.setText(f'Running "{a["name"]}"…')
        self._runner = _Runner(a['steps'], self)
        self._runner.step_started.connect(lambda i: self._status.setText(
            f'Running "{a["name"]}" — step {i + 1} of {len(a["steps"])}…'))
        self._runner.step_done.connect(self._on_step_done)
        self._runner.ui_request.connect(self._do_ui_step)
        self._runner.all_done.connect(lambda ok, bad, stopped: self._on_done(a, ok, bad, stopped))
        self._runner.start()
        self._update_buttons()
        return True

    def _stop(self):
        if self._runner is not None:
            self._runner.stop()
            self._status.setText('Stopping…')

    def _on_step_done(self, i: int, ok: bool, msg: str):
        if self._running_id is not None:
            self._results.setdefault(self._running_id, {})[i] = (ok, msg)
        if (self._current() or {}).get('id') == self._running_id:
            self._show_steps()

    def _yield_focus(self):
        """Before keys / typing for "the app you were using": if ST is in front, step aside so
        that app gets them (when a shortcut started the automation, it already is in front)."""
        if QApplication.applicationState() != Qt.ApplicationActive:
            return
        if IS_MAC:
            if not auto.activate_previous_app():
                from core import mac_appkit
                mac_appkit.deactivate_app()
        elif IS_WINDOWS:
            prev = auto.win_previous_window(int(self.window().winId()))
            if prev:
                auto.win_foreground(prev)

    def _do_ui_step(self, step: dict):
        mw = self.window()
        try:
            if step.get('type') == '_yield_focus':
                self._yield_focus()
                result = (True, '')
            elif step.get('type') == 'notify':
                if hasattr(mw, '_notify'):
                    mw._notify('ST-SoftwareTool  —  Automation', step.get('text', ''))
                result = (True, 'Shown')
            elif step.get('type') == 'clipboard':
                QApplication.clipboard().setText(step.get('text', ''))
                result = (True, 'Copied')
            elif step.get('type') == 'screenshot':          # (Windows; macOS uses screencapture)
                result = self._screenshot(step.get('folder', ''))
            elif hasattr(mw, 'automation_st_action'):
                result = mw.automation_st_action(step)
            else:
                result = (False, 'Needs the ST window')
        except Exception as exc:
            result = (False, str(exc))
        if self._runner is not None:
            self._runner.ui_answer(*result)

    @staticmethod
    def _screenshot(folder: str):
        """The whole screen (every display), saved as a PNG."""
        from PySide6.QtGui import QGuiApplication
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return False, 'No screen'
        area = screen.virtualGeometry()
        picture = screen.grabWindow(0, area.x(), area.y(), area.width(), area.height())
        path = auto.screenshot_path(folder)
        if picture.isNull() or not picture.save(path):
            return False, 'Could not save the screenshot'
        return True, f'Saved {path}'

    def _on_done(self, a: dict, ok: int, bad: int, stopped: bool):
        when = datetime.now().strftime('%H:%M')
        if stopped:
            text = f'"{a["name"]}" stopped at {when} after {ok + bad} step(s).'
        elif bad:
            fails = [msg for i, (good, msg) in sorted(self._results.get(a['id'], {}).items())
                     if not good]
            text = (f'"{a["name"]}" finished at {when}: {ok} step(s) done, {bad} failed — '
                    f'{fails[0] if fails else ""}')
        else:
            text = f'"{a["name"]}" done at {when} — all {ok} step(s) worked.'
        self._status.setText(text)
        self._running_id = None
        if self._by_shortcut and bad and not stopped:
            mw = self.window()                  # ST may be in the background: tell the user
            if hasattr(mw, '_notify'):
                mw._notify('ST-SoftwareTool  —  Automation', text)
        self._by_shortcut = False
        self._update_buttons()

    def cleanup(self):
        self._hotkeys.clear()
        if self._runner is not None and self._runner.isRunning():
            self._runner.stop()
            self._runner.wait(2000)
