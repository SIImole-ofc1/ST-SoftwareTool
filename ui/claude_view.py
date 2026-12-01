"""Claude tab: talk to Claude (typing or voice) and let it see and use this computer.

First run: "Add Claude" asks for the user's own Anthropic API key (kept in the macOS Keychain
/ encrypted for this Windows user — core/secrets_store.py). Then a chat: Claude's answers
stream in, each thing it does on the computer shows as a line, risky actions ask first
(core/claude_agent.py decides which), and with "Speak answers" the computer reads its answers
aloud. The microphone button listens until you pause, then sends what you said.

The agent runs on a worker thread; screenshots, approvals and anything touching the UI are
done here on the UI thread (_Bridge).
"""
from __future__ import annotations

import base64
import html
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QRect, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton, QStackedWidget, QTextBrowser, QToolButton, QVBoxLayout,
    QWidget,
)

from core import automation as auto
from core import claude_agent as agent_mod
from core import secrets_store, voice
from core.osinfo import IS_MAC, IS_WINDOWS

KEY_NAME = 'anthropic_api_key'
_SHOT_EDGE = 1440            # screenshots sent to Claude: at most this many px on the long edge


class _Bridge(QObject):
    """Run a function on the UI thread and wait for its result (from the agent's thread)."""
    _call = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._call.connect(self._run, Qt.QueuedConnection)

    def _run(self, job):
        fn, box, done = job
        try:
            box.append(fn())
        except Exception as exc:
            box.append(exc)
        done.set()

    def call(self, fn: Callable, timeout: float = 600):
        if QThread.currentThread() is self.thread():
            return fn()
        box, done = [], threading.Event()
        self._call.emit((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError('the app did not answer')
        if box and isinstance(box[0], Exception):
            raise box[0]
        return box[0] if box else None


class _Worker(QThread):
    answered = Signal(str)

    def __init__(self, agent, text: str, parent=None):
        super().__init__(parent)
        self._agent, self._text = agent, text

    def run(self):
        try:
            answer = self._agent.ask(self._text)
        except Exception as exc:
            self._agent.host.emit_event('error', f'Something went wrong: {exc}')
            answer = ''
        self.answered.emit(answer)


class _KeyDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Add Claude')
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        info = QLabel(
            'Paste your Anthropic API key. Create one at '
            '<a href="https://console.anthropic.com/settings/keys">console.anthropic.com</a>; '
            'your account needs API credits (Plans &amp; Billing). Claude Max, Ultra and Team plans '
            'include monthly API credits — claim them in Claude.ai › Settings › Billing first. '
            'Claude Pro and Free plans don\'t include them.<br><br>The key stays on this computer '
            '— ' + ('in your Keychain.' if IS_MAC else 'encrypted for your Windows user.'))
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        lay.addWidget(info)
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.Password)
        self.edit.setPlaceholderText('sk-ant-…')
        lay.addWidget(self.edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._ok)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def _ok(self):
        key = self.edit.text().strip()
        if not key:
            return
        if not key.startswith('sk-ant-') and QMessageBox.question(
                self, 'Add Claude', 'This does not look like an Anthropic API key (they start '
                'with "sk-ant-"). Use it anyway?') != QMessageBox.Yes:
            return
        self.accept()

    def key(self) -> str:
        return self.edit.text().strip()


class ClaudeView(QWidget):
    _event = Signal(str, str)

    def __init__(self, parent=None, settings: Optional[dict] = None,
                 save: Optional[Callable[[], None]] = None):
        super().__init__(parent)
        self._settings = settings if settings is not None else {}
        self._save = save or (lambda: None)
        self._bridge = _Bridge(self)
        self._agent = None
        self._worker: Optional[_Worker] = None
        self._chat: List[tuple] = []          # (role, text): you / claude / action / error / note
        self._shot = None                     # last screenshot: (scale, x0, y0, dpr, pixmap)
        self._dirty = False
        self.os_name = agent_mod.os_name()
        self._listener = voice.Listener(self)
        self._speaker = voice.Speaker(self)
        self._listener.partial.connect(lambda t: self._input.setText(t))
        self._listener.heard.connect(self._on_heard)
        self._listener.failed.connect(self._on_listen_failed)
        self._listener.ready.connect(lambda: self._activity.setText('Listening… speak now'))
        self._event.connect(self._on_event)
        self._render_timer = QTimer(self)
        self._render_timer.setInterval(80)
        self._render_timer.timeout.connect(self._render)
        self._build_ui()
        self._pages.setCurrentIndex(1 if self._key() else 0)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        self._pages = QStackedWidget()
        root.addWidget(self._pages)

        # setup page
        setup = QWidget()
        sl = QVBoxLayout(setup)
        sl.addStretch()
        title = QLabel('Claude in ST-SoftwareTool')
        title.setFont(QFont('Segoe UI', 20, QFont.Bold))
        title.setAlignment(Qt.AlignCenter)
        text = QLabel(
            'Talk to Claude — type or use your voice — and let it work on this computer for you: '
            'open apps and websites, find things on screen, click and type, run your '
            'automations. Before anything risky (clicking, typing, commands, closing apps) it '
            'asks you first.<br><br>Everyone uses their own Anthropic API key and pays for their own '
            'use. <b>Claude Max, Ultra or Team?</b> Your plan includes monthly API credits — claim '
            'them in Claude.ai › Settings › Billing. <b>Claude Pro or Free?</b> Those plans only '
            'work in Anthropic\'s own apps, so add API credits at console.anthropic.com.')
        text.setWordWrap(True)
        text.setAlignment(Qt.AlignCenter)
        text.setFixedWidth(600)                 # a fixed width, and the height it needs there
        text.setMinimumHeight(text.heightForWidth(600) + 4)
        add = QPushButton('  Add Claude  ')
        add.setObjectName('primaryButton')
        add.setMinimumHeight(40)
        add.clicked.connect(self._add_key)
        sl.addWidget(title)
        sl.addWidget(text, 0, Qt.AlignCenter)
        sl.addSpacing(12)
        sl.addWidget(add, 0, Qt.AlignCenter)
        sl.addStretch()
        self._pages.addWidget(setup)

        # chat page
        chat = QWidget()
        cl = QVBoxLayout(chat)
        cl.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        t = QLabel('Claude')
        t.setFont(QFont('Segoe UI', 16, QFont.Bold))
        head.addWidget(t)
        head.addStretch()
        head.addWidget(QLabel('Ask before:'))
        self._mode = QComboBox()
        for label, key in (('Risky actions', agent_mod.ASK_RISKY), ('Every action', agent_mod.ASK_ALL),
                           ('Nothing (full control)', agent_mod.ASK_NONE)):
            self._mode.addItem(label, key)
        self._mode.setCurrentIndex(max(0, self._mode.findData(
            self._settings.get('claude_ask', agent_mod.ASK_RISKY))))
        self._mode.setToolTip('Risky actions: clicking, typing, keys, commands, quitting apps and '
                              'automations ask first; looking at the screen and opening apps or '
                              'websites do not.')
        self._mode.currentIndexChanged.connect(self._mode_changed)
        head.addWidget(self._mode)
        self._speak = QCheckBox('Speak answers')
        self._speak.setChecked(bool(self._settings.get('claude_speak', True)))
        self._speak.toggled.connect(self._speak_changed)
        head.addWidget(self._speak)
        new = QPushButton('New Chat')
        new.clicked.connect(self._new_chat)
        head.addWidget(new)
        more = QToolButton()
        more.setText('⋯')
        more.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(more)
        menu.addAction('Change API key…', self._add_key)
        menu.addAction('Remove Claude…', self._remove_key)
        more.setMenu(menu)
        head.addWidget(more)
        cl.addLayout(head)

        self._view = QTextBrowser()
        self._view.setOpenExternalLinks(True)
        cl.addWidget(self._view, 1)
        self._activity = QLabel('')
        self._activity.setStyleSheet('color: #888888; font-size: 11px;')
        self._activity.setWordWrap(True)
        cl.addWidget(self._activity)

        row = QHBoxLayout()
        self._mic = QPushButton('🎤')
        self._mic.setFixedWidth(44)
        self._mic.setToolTip('Talk: click, speak, and pause — what you said is sent to Claude')
        self._mic.clicked.connect(self._toggle_mic)
        self._mic.setEnabled(voice.can_listen())
        row.addWidget(self._mic)
        self._input = QLineEdit()
        self._input.setPlaceholderText('Ask Claude anything, or tell it what to do on your computer…')
        self._input.returnPressed.connect(self._send)
        row.addWidget(self._input, 1)
        self._btn_send = QPushButton('Send')
        self._btn_send.clicked.connect(self._send)
        self._btn_stop = QPushButton('Stop')
        self._btn_stop.clicked.connect(self._stop)
        self._btn_stop.setEnabled(False)
        row.addWidget(self._btn_send)
        row.addWidget(self._btn_stop)
        cl.addLayout(row)
        self._pages.addWidget(chat)
        self._render()

    # ── key ───────────────────────────────────────────────────────────────────

    def _key(self) -> str:
        return secrets_store.get_secret(KEY_NAME, self._settings)

    def _add_key(self):
        dlg = _KeyDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        if not secrets_store.set_secret(KEY_NAME, dlg.key(), self._settings):
            QMessageBox.warning(self, 'Add Claude', 'The key could not be saved on this computer.')
            return
        self._save()
        self._agent = None
        self._pages.setCurrentIndex(1)
        if not self._chat:
            self._chat.append(('claude', "Hi! I'm Claude. Ask me anything, or tell me what to do "
                                         'on your computer — by typing or with the 🎤 button.'))
            self._render()

    def _remove_key(self):
        if QMessageBox.question(self, 'Remove Claude', 'Remove your API key from this computer? '
                                'You can add Claude again any time.') != QMessageBox.Yes:
            return
        self._stop()
        secrets_store.delete_secret(KEY_NAME, self._settings)
        self._save()
        self._agent = None
        self._chat.clear()
        self._pages.setCurrentIndex(0)

    def _mode_changed(self, _i):
        self._settings['claude_ask'] = self._mode.currentData()
        self._save()
        if self._agent is not None:
            self._agent.mode = self._mode.currentData()

    def _speak_changed(self, on):
        self._settings['claude_speak'] = bool(on)
        self._save()
        if not on:
            self._speaker.stop()

    # ── chat ──────────────────────────────────────────────────────────────────

    def _make_agent(self):
        try:
            import anthropic
        except ImportError:
            self._chat.append(('error', 'This copy of ST cannot reach Claude (the anthropic package '
                                        'is missing). Update ST from the website.'))
            self._render()
            return None
        key = self._key()
        if not key:
            self._pages.setCurrentIndex(0)
            return None
        client = anthropic.Anthropic(api_key=key, max_retries=2)
        return agent_mod.ClaudeAgent(client, self, self._mode.currentData())

    def busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def ask(self, text: str) -> bool:
        """Send a message to Claude (the Send button, voice, or ST itself)."""
        text = text.strip()
        if not text or self.busy():
            return False
        if self._agent is None:
            self._agent = self._make_agent()
            if self._agent is None:
                return False
        self._speaker.stop()
        self._chat.append(('you', text))
        self._chat.append(('claude', ''))
        self._render()
        self._activity.setText('Claude is thinking…')
        self._worker = _Worker(self._agent, text, self)
        self._worker.answered.connect(self._on_answer)
        self._worker.start()
        self._set_busy(True)
        return True

    def _send(self):
        text = self._input.text()
        if self.ask(text):
            self._input.clear()

    def _stop(self):
        if self._agent is not None:
            self._agent.stop()
        self._listener.cancel()
        self._speaker.stop()
        self._activity.setText('Stopping…' if self.busy() else '')

    def _new_chat(self):
        if self.busy():
            return
        self._speaker.stop()
        if self._agent is not None:
            self._agent.reset()
        self._chat.clear()
        self._shot = None
        self._render()
        self._activity.setText('New chat started.')

    def _set_busy(self, busy: bool):
        self._btn_send.setEnabled(not busy)
        self._btn_stop.setEnabled(busy)
        self._mode.setEnabled(True)
        if busy:
            self._render_timer.start()
        else:
            self._render_timer.stop()
            self._render()

    def _on_answer(self, answer: str):
        if self._chat and self._chat[-1] == ('claude', ''):
            self._chat.pop()
        self._set_busy(False)
        self._activity.setText('')
        if answer and self._speak.isChecked():
            self._speaker.say(answer)

    # ── events from the agent (any thread) ────────────────────────────────────

    def emit_event(self, kind: str, text: str = '') -> None:
        """From the agent's thread: show progress (queued to the UI thread)."""
        self._event.emit(kind, text or '')

    def _on_event(self, kind: str, text: str):
        if kind == 'text_start':
            if not self._chat or self._chat[-1][0] != 'claude':
                self._chat.append(('claude', ''))
        elif kind == 'text':
            if not self._chat or self._chat[-1][0] != 'claude':
                self._chat.append(('claude', ''))
            role, prev = self._chat[-1]
            self._chat[-1] = (role, prev + text)
            self._activity.setText('Claude is writing…')
        elif kind == 'note':
            self._activity.setText(text.strip()[:200])
        elif kind == 'action':
            self._chat.append(('action', text))
            self._activity.setText(text + '…')
        elif kind == 'declined':
            self._chat.append(('action', f'{text} — you said no'))
        elif kind == 'error':
            self._chat.append(('error', text))
        self._dirty = True
        if not self._render_timer.isActive():
            self._render()

    def _render(self):
        parts = []
        for role, text in self._chat:
            if role == 'you':
                parts.append(f'<p style="margin:10px 0 2px 0;"><b>You</b></p>'
                             f'<p style="margin:0 0 6px 0;">{html.escape(text)}</p>')
            elif role == 'claude' and text:
                from PySide6.QtGui import QTextDocument
                doc = QTextDocument()
                doc.setMarkdown(text)
                body = doc.toHtml()
                body = body[body.find('<body'):] if '<body' in body else body
                body = body[body.find('>') + 1:body.rfind('</body>')] if '</body>' in body else body
                parts.append(f'<p style="margin:10px 0 2px 0; color:#d97757;"><b>Claude</b></p>{body}')
            elif role == 'action':
                parts.append(f'<p style="margin:1px 0; color:#888888; font-size:11px;">▸ '
                             f'{html.escape(text)}</p>')
            elif role == 'error':
                parts.append(f'<p style="margin:6px 0; color:#e5484d;">⚠ {html.escape(text)}</p>')
        bar = self._view.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 4
        self._view.setHtml(''.join(parts) or '<p style="color:#888888;">Ask Claude anything.</p>')
        if at_end:
            bar.setValue(bar.maximum())
        self._dirty = False

    # ── voice ─────────────────────────────────────────────────────────────────

    def _toggle_mic(self):
        if self._listener.active():
            self._listener.stop()
            self._mic.setText('🎤')
            self._activity.setText('Recognising…')
            return
        if self.busy():
            return
        self._speaker.stop()
        if self._listener.start(self._settings.get('claude_voice_locale', '')):
            self._mic.setText('■')
            self._activity.setText('Starting the microphone…')

    def _on_heard(self, text: str):
        self._mic.setText('🎤')
        self._input.setText(text)
        self._activity.setText('')
        self._send()

    def _on_listen_failed(self, msg: str):
        self._mic.setText('🎤')
        self._activity.setText(msg)

    # ── the host interface for core/claude_agent.py (called from the agent's thread) ──

    def approve(self, description: str) -> str:
        def ask():
            box = QMessageBox(self)
            box.setWindowTitle('Claude wants to…')
            box.setIcon(QMessageBox.Question)
            box.setText(description)
            box.setInformativeText('Allow Claude to do this on your computer?')
            allow = box.addButton('Allow', QMessageBox.AcceptRole)
            allow_all = box.addButton('Allow All for This Request', QMessageBox.AcceptRole)
            box.addButton("Don't Allow", QMessageBox.RejectRole)
            box.setDefaultButton(allow)
            box.exec()
            clicked = box.clickedButton()
            return 'allow' if clicked is allow else 'allow_all' if clicked is allow_all else 'deny'
        return self._bridge.call(ask)

    def _grab(self):
        screen = QGuiApplication.primaryScreen()
        geo = screen.geometry()
        if IS_MAC and not _screen_capture_allowed():
            return None
        pm = screen.grabWindow(0)
        if pm.isNull():
            return None
        scale = min(1.0, _SHOT_EDGE / max(geo.width(), geo.height()))
        self._shot = (scale, geo.x(), geo.y(), pm.devicePixelRatio() or screen.devicePixelRatio(), pm)
        return pm, geo, scale

    @staticmethod
    def _jpeg(image) -> dict:
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.WriteOnly)
        image.save(buf, 'JPEG', 85)
        return {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg',
                                            'data': base64.b64encode(bytes(data)).decode('ascii')}}

    def screenshot(self) -> Optional[dict]:
        def take():
            got = self._grab()
            if got is None:
                return None
            pm, geo, scale = got
            img = pm.toImage().scaled(round(geo.width() * scale), round(geo.height() * scale),
                                      Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            return self._jpeg(img)
        return self._bridge.call(take)

    def zoom(self, region: List[float]) -> Optional[dict]:
        def take():
            if self._shot is None and self._grab() is None:
                return None
            scale, _x0, _y0, dpr, pm = self._shot
            x0, y0, x1, y1 = (v / scale * dpr for v in region)
            rect = QRect(int(min(x0, x1)), int(min(y0, y1)), max(1, int(abs(x1 - x0))),
                         max(1, int(abs(y1 - y0))))
            img = pm.toImage().copy(rect)
            longest = max(img.width(), img.height())
            if longest > _SHOT_EDGE:
                img = img.scaled(img.width() * _SHOT_EDGE // longest, img.height() * _SHOT_EDGE // longest,
                                 Qt.KeepAspectRatio, Qt.SmoothTransformation)
            return self._jpeg(img)
        return self._bridge.call(take)

    def _scale_info(self):
        if self._shot is not None:
            return self._shot[:4]
        screen = QGuiApplication.primaryScreen()
        geo = screen.geometry()
        return (min(1.0, _SHOT_EDGE / max(geo.width(), geo.height())), geo.x(), geo.y(),
                screen.devicePixelRatio())

    def to_screen(self, x: float, y: float):
        """Claude's screenshot pixels -> where the input functions click (macOS points /
        Windows real pixels)."""
        scale, x0, y0, dpr = self._scale_info()
        lx, ly = x / scale + x0, y / scale + y0
        return (lx * dpr, ly * dpr) if IS_WINDOWS else (lx, ly)

    def from_screen(self, sx: float, sy: float):
        scale, x0, y0, dpr = self._scale_info()
        if IS_WINDOWS:
            sx, sy = sx / dpr, sy / dpr
        return (sx - x0) * scale, (sy - y0) * scale

    def sleep(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._agent is not None and self._agent._stop:
                return False
            time.sleep(0.1)
        return True

    def run_command(self, command: str):
        if IS_WINDOWS:
            args, kw = ['cmd', '/c', command], {'creationflags': 0x08000000}
        else:
            import os
            args, kw = [os.environ.get('SHELL', '/bin/zsh'), '-lc', command], {}
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=120, **kw)
        except subprocess.TimeoutExpired:
            return False, 'Still running after 2 minutes — stopped waiting.'
        out = ((r.stdout or '') + (('\n' + r.stderr) if r.stderr else '')).strip()
        if len(out) > 4000:
            out = '…' + out[-4000:]
        return r.returncode == 0, f'Exit code {r.returncode}\n{out}' if out else f'Exit code {r.returncode}'

    def automation_names(self) -> List[str]:
        return [a['name'] for a in auto.load(self._settings)]

    def run_automation(self, name: str):
        found = next((a for a in auto.load(self._settings) if a['name'].lower() == name.lower()), None)
        if found is None:
            return False, f'There is no automation called "{name}".'
        mw = self.window()

        def ui_step(step):
            if step.get('type') == 'notify':
                return self._bridge.call(lambda: (mw._notify('ST-SoftwareTool  —  Automation',
                                                             step.get('text', '')), (True, 'Shown'))[1])
            return self._bridge.call(lambda: mw.automation_st_action(step))
        done = []
        for step in found['steps']:
            ok, msg = auto.run_step(step, ui=ui_step, should_stop=lambda: self._agent._stop)
            done.append(f'{"✓" if ok else "✗"} {auto.describe(step)}: {msg}')
        return True, f'Ran "{found["name"]}":\n' + '\n'.join(done)

    def cleanup(self):
        self._stop()
        self._speaker.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(3000)


def _screen_capture_allowed() -> bool:
    """macOS: Screen Recording permission (asks once with the system prompt when missing)."""
    try:
        import ctypes
        import ctypes.util
        cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreGraphics'))
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        if cg.CGPreflightScreenCaptureAccess():
            return True
        cg.CGRequestScreenCaptureAccess.restype = ctypes.c_bool
        cg.CGRequestScreenCaptureAccess()
        return False
    except Exception:
        return True
