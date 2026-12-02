"""Now playing, playback controls and volume on Windows (the Music & Audio desktop widget).

Windows' own media controls — the same ones its volume pop-up and lock screen show — cover
every player that reports to Windows: Spotify, browsers (YouTube, SoundCloud …), Media Player,
VLC and so on, with the cover. The volume is the default speaker's (Core Audio).

Both are Windows Runtime / COM APIs, used from one long-running Windows PowerShell helper (no
extra Python packages): it starts the first time the widget asks, answers one JSON line per
command on stdin, and ends when ST closes its stdin (when ST quits). If it can't run, the
buttons fall back to the keyboard's media keys.
"""
from __future__ import annotations

import atexit
import base64
import ctypes
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from typing import Optional

_ART_DIR = os.path.join(tempfile.gettempdir(), 'st-nowplaying')

_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding $false
function Send($o) { [Console]::Out.WriteLine(($o | ConvertTo-Json -Compress -Depth 3)); [Console]::Out.Flush() }

$audioOk = $true
try {
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioEndpointVolume {
  int f(); int g(); int h(); int i();
  int SetMasterVolumeLevelScalar(float fLevel, Guid pguidEventContext);
  int j();
  int GetMasterVolumeLevelScalar(out float pfLevel);
  int k(); int l(); int m(); int n();
  int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, Guid pguidEventContext);
  int GetMute(out bool pbMute);
}
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice { int Activate(ref Guid id, int clsCtx, int activationParams, out IAudioEndpointVolume aev); }
[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceEnumerator { int f(); int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice endpoint); }
[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumeratorComObject { }
public class STAudio {
  static IAudioEndpointVolume Vol() {
    var e = new MMDeviceEnumeratorComObject() as IMMDeviceEnumerator;
    IMMDevice dev = null;
    Marshal.ThrowExceptionForHR(e.GetDefaultAudioEndpoint(0, 1, out dev));
    IAudioEndpointVolume v = null;
    var id = typeof(IAudioEndpointVolume).GUID;
    Marshal.ThrowExceptionForHR(dev.Activate(ref id, 23, 0, out v));
    return v;
  }
  public static float Volume {
    get { float v = -1; Marshal.ThrowExceptionForHR(Vol().GetMasterVolumeLevelScalar(out v)); return v; }
    set { Marshal.ThrowExceptionForHR(Vol().SetMasterVolumeLevelScalar(value, Guid.Empty)); }
  }
  public static bool Mute {
    get { bool m; Marshal.ThrowExceptionForHR(Vol().GetMute(out m)); return m; }
    set { Marshal.ThrowExceptionForHR(Vol().SetMute(value, Guid.Empty)); }
  }
}
"@
} catch { $audioOk = $false }

$mgr = $null; $mgrError = ''
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
      $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
      $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  function Await($op, [Type]$t) {
    $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op))
    [void]$task.Wait(5000)
    $task.Result
  }
  [void][Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType = WindowsRuntime]
  [void][Windows.Storage.Streams.IRandomAccessStreamWithContentType, Windows.Storage.Streams, ContentType = WindowsRuntime]
  $mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
} catch { $mgr = $null; $mgrError = $_.Exception.Message }

$md5 = New-Object System.Security.Cryptography.MD5CryptoServiceProvider
$artDir = $env:ST_NP_ART_DIR
$lastKey = ''; $lastArt = $null

function Save-Cover($ref, $path) {
  $stream = Await ($ref.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
  $net = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream)
  $fs = [System.IO.File]::Create($path)
  try { $net.CopyTo($fs) } finally { $fs.Close(); $net.Close() }
}

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($line -eq $null) { break }
  $cmd = $line.Trim()
  try {
    if ($cmd -eq 'hello') {
      Send @{ ok = $true; media = ($mgr -ne $null); audio = $audioOk; error = $mgrError }
    } elseif ($cmd -eq 'np') {
      $s = $null
      if ($mgr -ne $null) { $s = $mgr.GetCurrentSession() }
      if ($s -eq $null) { Send @{ state = 'none' }; continue }
      $props = Await ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
      $status = [int]$s.GetPlaybackInfo().PlaybackStatus
      $tl = $s.GetTimelineProperties()
      $pos = $tl.Position.TotalSeconds
      if ($status -eq 4 -and $tl.LastUpdatedTime.Year -gt 2000) {
        $pos += ([DateTimeOffset]::Now - $tl.LastUpdatedTime).TotalSeconds
      }
      $dur = ($tl.EndTime - $tl.StartTime).TotalSeconds
      $key = "$($s.SourceAppUserModelId)|$($props.Title)|$($props.Artist)|$($props.AlbumTitle)"
      if ($key -ne $lastKey) {
        $lastKey = $key; $lastArt = $null
        if ($props.Thumbnail -ne $null -and $artDir) {
          try {
            $name = [BitConverter]::ToString($md5.ComputeHash([Text.Encoding]::UTF8.GetBytes($key))).Replace('-', '')
            $file = Join-Path $artDir ('win-' + $name + '.img')
            if (-not (Test-Path $file)) { Save-Cover $props.Thumbnail $file }
            $lastArt = $file
          } catch { $lastArt = $null }
        }
      }
      $state = 'stopped'
      if ($status -eq 4) { $state = 'playing' } elseif ($status -eq 5 -or $status -eq 2) { $state = 'paused' }
      Send @{ state = $state; title = $props.Title; artist = $props.Artist; album = $props.AlbumTitle;
              app = $s.SourceAppUserModelId; position = $pos; duration = $dur; artwork = $lastArt }
    } elseif ($cmd -eq 'playpause' -or $cmd -eq 'next' -or $cmd -eq 'previous') {
      $s = $null
      if ($mgr -ne $null) { $s = $mgr.GetCurrentSession() }
      if ($s -eq $null) { Send @{ ok = $false }; continue }
      if ($cmd -eq 'playpause') { $op = $s.TryTogglePlayPauseAsync() }
      elseif ($cmd -eq 'next') { $op = $s.TrySkipNextAsync() }
      else { $op = $s.TrySkipPreviousAsync() }
      Send @{ ok = [bool](Await $op ([bool])) }
    } elseif ($cmd -eq 'vol') {
      if (-not $audioOk) { Send @{ error = 'no audio' }; continue }
      Send @{ level = [int][Math]::Round([STAudio]::Volume * 100); muted = [STAudio]::Mute }
    } elseif ($cmd.StartsWith('setvol ')) {
      $v = [Math]::Max(0, [Math]::Min(100, [int]$cmd.Substring(7)))
      [STAudio]::Mute = $false
      [STAudio]::Volume = [float]($v / 100)
      Send @{ ok = $true }
    } elseif ($cmd -eq 'mute') {
      [STAudio]::Mute = -not [STAudio]::Mute
      Send @{ ok = $true }
    } else {
      Send @{ error = 'unknown command' }
    }
  } catch { Send @{ error = $_.Exception.Message } }
}
'''


class _Helper:
    """The PowerShell helper: one command at a time, one JSON line back."""

    START_TIMEOUT = 25.0          # first start: PowerShell, the C# for the volume, Windows Runtime
    TIMEOUT = 6.0

    def __init__(self):
        self._proc: Optional[subprocess.Popen] = None
        self._lines: 'queue.Queue[str]' = queue.Queue()
        self._lock = threading.Lock()
        self._retry_at = 0.0                     # don't start it again before this (monotonic)
        self.info: dict = {}

    def _start(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if time.monotonic() < self._retry_at:
            return False                         # it just failed: don't retry every 2 s
        try:
            os.makedirs(_ART_DIR, exist_ok=True)
            encoded = base64.b64encode(_SCRIPT.encode('utf-16-le')).decode('ascii')
            self._proc = subprocess.Popen(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                 '-EncodedCommand', encoded],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding='utf-8', errors='replace', bufsize=1,
                env=dict(os.environ, ST_NP_ART_DIR=_ART_DIR),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000))
        except OSError:
            self._proc = None
            self._retry_at = time.monotonic() + 60
            return False
        self._lines = queue.Queue()
        threading.Thread(target=self._read, args=(self._proc, self._lines), daemon=True).start()
        answer = self._send('hello', self.START_TIMEOUT)
        if not answer or not answer.get('ok'):
            self.stop(wait=False)
            self._retry_at = time.monotonic() + 60
            return False
        self.info = answer
        return True

    @staticmethod
    def _read(proc: subprocess.Popen, lines: 'queue.Queue[str]') -> None:
        try:
            for line in proc.stdout:
                lines.put(line)
        except Exception:
            pass

    def _send(self, cmd: str, timeout: float) -> Optional[dict]:
        proc = self._proc
        if proc is None:
            return None
        try:
            while not self._lines.empty():       # drop anything left from a timed-out command
                self._lines.get_nowait()
            proc.stdin.write(cmd + '\n')
            proc.stdin.flush()
            deadline = time.monotonic() + timeout
            while True:
                line = self._lines.get(timeout=max(0.05, deadline - time.monotonic()))
                line = line.lstrip('\ufeff').strip()   # a byte-order mark before the first line
                if line.startswith('{'):
                    data = json.loads(line)
                    return data if isinstance(data, dict) else None
        except (queue.Empty, OSError, ValueError):
            self.stop(wait=False)                # stuck or gone: start again a bit later
            self._retry_at = time.monotonic() + 10
            return None

    def ask(self, cmd: str) -> Optional[dict]:
        with self._lock:
            if not self._start():
                return None
            return self._send(cmd, self.TIMEOUT)

    def stop(self, wait: bool = True) -> None:
        """End the helper: when ST quits, by closing its input (it ends by itself); when it is
        stuck (wait=False), right away."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if not wait:
                raise TimeoutError
            proc.stdin.close()                   # the helper ends at the end of its input
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


_helper = _Helper()
atexit.register(_helper.stop)

# Windows' app IDs → names people know
_NAMES = {'spotify': 'Spotify', 'chrome': 'Chrome', 'msedge': 'Edge', 'firefox': 'Firefox',
          'opera': 'Opera', 'brave': 'Brave', 'vivaldi': 'Vivaldi', 'vlc': 'VLC',
          'microsoft.zunemusic': 'Media Player', 'microsoft.zunevideo': 'Films & TV',
          'applemusic': 'Apple Music', 'itunes': 'iTunes', 'foobar2000': 'foobar2000',
          'winamp': 'Winamp', 'musicbee': 'MusicBee', 'aimp': 'AIMP', 'deezer': 'Deezer',
          'tidal': 'TIDAL', 'amazon music': 'Amazon Music'}
_BROWSERS = {'Chrome', 'Edge', 'Firefox', 'Opera', 'Brave', 'Vivaldi'}


def app_label(app_id: str) -> str:
    """'Spotify.exe' -> 'Spotify', 'MSEdge' -> 'Edge · browser',
    'Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic' -> 'Media Player'."""
    raw = (app_id or '').strip()
    if not raw:
        return 'Now Playing'
    low = raw.lower()
    for key, name in _NAMES.items():
        if key in low:
            return f'{name} · browser' if name in _BROWSERS else name
    name = raw.split('!')[0].split('_')[0]
    if name.lower().endswith('.exe'):
        name = name[:-4]
    return name.rsplit('.', 1)[-1] or raw


def now_playing() -> dict:
    """The widget's now-playing dict (see core/media.py), or {'state': 'none'}."""
    d = _helper.ask('np')
    if not d or d.get('error') or d.get('state') in (None, 'none', 'stopped') \
            or not (d.get('title') or d.get('artist')):
        return {'state': 'none'}
    duration = max(0.0, float(d.get('duration') or 0))
    position = max(0.0, float(d.get('position') or 0))
    if duration:
        position = min(position, duration)
    artwork = d.get('artwork')
    return {'app': d.get('app') or '', 'label': app_label(d.get('app') or ''), 'source': 'system',
            'state': d['state'], 'title': d.get('title') or '', 'artist': d.get('artist') or '',
            'album': d.get('album') or '', 'duration': duration, 'position': position,
            'artwork': artwork if artwork and os.path.isfile(artwork) else None}


def control(action: str) -> bool:
    """playpause / next / previous for the player Windows shows; else the media keys."""
    d = _helper.ask(action)
    if d is not None and d.get('ok'):
        return True
    return media_key(action)


def volume() -> tuple:
    """(the default speaker's volume 0–100, muted)."""
    d = _helper.ask('vol')
    if not d or d.get('error'):
        return 0, False
    return max(0, min(100, int(d.get('level') or 0))), bool(d.get('muted'))


def set_volume(level: int) -> None:
    _helper.ask(f'setvol {max(0, min(100, int(level)))}')


def toggle_mute() -> None:
    if _helper.ask('mute') is None:
        _key(0xAD)                               # VK_VOLUME_MUTE


_VK = {'playpause': 0xB3, 'next': 0xB0, 'previous': 0xB1}     # VK_MEDIA_PLAY_PAUSE / NEXT / PREV


def _key(vk: int) -> bool:
    try:
        user32 = ctypes.windll.user32
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, 2, 0)          # KEYEVENTF_KEYUP
        return True
    except Exception:
        return False


def media_key(action: str) -> bool:
    """Press and release a media key, like the keyboard's ⏯ ⏭ ⏮."""
    vk = _VK.get(action)
    return _key(vk) if vk else False


def helper_info() -> dict:
    """Start the helper if needed and say what works (for the smoke test)."""
    with _helper._lock:
        ok = _helper._start()
    return dict(_helper.info, running=ok)
