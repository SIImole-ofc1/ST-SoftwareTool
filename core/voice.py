"""Talking to Claude: listen (speech to text) and speak (text to speech).

Listening: macOS runs the st_listen helper (Apple's speech recognition, on-device when
possible; packaging/macos/listen); Windows runs PowerShell with System.Speech (Windows'
own recogniser). Both print READY: / PARTIAL:<text> / FINAL:<text> / ERROR:<message>.
Speaking: macOS `say`, Windows System.Speech — the text goes in on stdin, so nothing in it
is ever treated as a command.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Optional

from PySide6.QtCore import QObject, QProcess, Signal

IS_MAC = sys.platform == 'darwin'
IS_WINDOWS = sys.platform == 'win32'

_WIN_LISTEN = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
try {
  Add-Type -AssemblyName System.Speech
  $r = New-Object System.Speech.Recognition.SpeechRecognitionEngine
  $r.SetInputToDefaultAudioDevice()
  $r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $r.InitialSilenceTimeout = [TimeSpan]::FromSeconds(8)
  $r.EndSilenceTimeout = [TimeSpan]::FromSeconds(1.2)
  Write-Output 'READY:'
  $res = $r.Recognize([TimeSpan]::FromSeconds(60))
  if ($res -and $res.Text) { Write-Output ('FINAL:' + $res.Text) } else { Write-Output "ERROR:Didn't hear anything." }
} catch { Write-Output ('ERROR:' + $_.Exception.Message) }
'''

_WIN_SPEAK = r'''
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.Speak([Console]::In.ReadToEnd())
'''


def listen_helper() -> Optional[str]:
    """macOS: st_listen in the app (Contents/MacOS/tools) or build/tools in a checkout."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'tools', 'st_listen'),
                 os.path.join(here, '..', 'tools', 'st_listen'),
                 os.path.join(here, '..', 'build', 'tools', 'st_listen')):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.abspath(path)
    return None


def can_listen() -> bool:
    return IS_WINDOWS or (IS_MAC and listen_helper() is not None)


def speakable(text: str) -> str:
    """Claude's answer without markdown symbols, links or code, for reading aloud."""
    text = re.sub(r'```.*?```', ' (code shown in the chat) ', text, flags=re.S)
    text = re.sub(r'`([^`]*)`', r'\1', text)
    text = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'https?://\S+', 'a link', text)
    text = re.sub(r'^[#>\-\*\s]+', '', text, flags=re.M)
    text = re.sub(r'[*_~|#]', '', text)
    return re.sub(r'\s+', ' ', text).strip()


class Listener(QObject):
    """One utterance: start(), then partial(...) while talking and heard(text) at the end."""
    ready = Signal()
    partial = Signal(str)
    heard = Signal(str)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._proc: Optional[QProcess] = None
        self._buf = ''
        self._ended = False

    def active(self) -> bool:
        return self._proc is not None and self._proc.state() != QProcess.NotRunning

    def start(self, locale: str = '') -> bool:
        if self.active():
            return False
        proc = QProcess(self)
        if IS_MAC:
            helper = listen_helper()
            if helper is None:
                self.failed.emit('Voice input is missing from this copy of ST.')
                return False
            args = ['--locale', locale] if locale else []
            proc.setProgram(helper)
            proc.setArguments(args)
        elif IS_WINDOWS:
            proc.setProgram('powershell')
            proc.setArguments(['-NoProfile', '-NonInteractive', '-Command', _WIN_LISTEN])
        else:
            self.failed.emit('Voice input is not available on this system.')
            return False
        self._buf, self._ended = '', False
        proc.readyReadStandardOutput.connect(self._read)
        proc.finished.connect(self._finished)
        self._proc = proc
        proc.start()
        if not proc.waitForStarted(5000):
            self._proc = None
            self.failed.emit('Could not start voice input.')
            return False
        return True

    def stop(self) -> None:
        """Done talking: the helper finishes recognising what it heard so far."""
        if self.active():
            if IS_MAC:
                self._proc.write(b'stop\n')
                self._proc.closeWriteChannel()
            else:
                self._proc.kill()

    def cancel(self) -> None:
        if self.active():
            self._ended = True
            self._proc.kill()

    def _read(self):
        self._buf += bytes(self._proc.readAllStandardOutput()).decode('utf-8', 'replace')
        while '\n' in self._buf:
            line, self._buf = self._buf.split('\n', 1)
            kind, _, text = line.strip().partition(':')
            if kind == 'READY':
                self.ready.emit()
            elif kind == 'PARTIAL':
                self.partial.emit(text)
            elif kind == 'FINAL' and not self._ended:
                self._ended = True
                self.heard.emit(text.strip())
            elif kind == 'ERROR' and not self._ended:
                self._ended = True
                self.failed.emit(text.strip())

    def _finished(self, code, _status):
        if self._proc is not None:
            self._buf += bytes(self._proc.readAllStandardOutput()).decode('utf-8', 'replace') + '\n'
            self._read() if self._buf.strip() else None
        if not self._ended:
            self._ended = True
            self.failed.emit("Didn't hear anything." if code in (0, 3) else
                             'Voice input stopped unexpectedly.')
        self._proc = None


class Speaker(QObject):
    """Reads text aloud with the computer's voice; say() replaces whatever is speaking."""
    started = Signal()
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._proc: Optional[QProcess] = None

    def speaking(self) -> bool:
        return self._proc is not None and self._proc.state() != QProcess.NotRunning

    def say(self, text: str) -> None:
        self.stop()
        text = speakable(text)
        if not text:
            return
        proc = QProcess(self)
        if IS_MAC:
            proc.setProgram('/usr/bin/say')
            proc.setArguments([])
        elif IS_WINDOWS:
            proc.setProgram('powershell')
            proc.setArguments(['-NoProfile', '-NonInteractive', '-Command', _WIN_SPEAK])
        else:
            return
        proc.finished.connect(lambda *_: self.finished.emit())
        self._proc = proc
        proc.start()
        if proc.waitForStarted(5000):
            proc.write(text.encode('utf-8'))
            proc.closeWriteChannel()
            self.started.emit()

    def stop(self) -> None:
        if self.speaking():
            self._proc.kill()
            self._proc.waitForFinished(1000)
        self._proc = None
