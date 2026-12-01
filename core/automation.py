"""Automation: one-click buttons that run a list of steps (the Automation tab).

An automation is {'id', 'name', 'steps': [step, …]}; a step is {'type': …, **fields}. They
are kept in settings['automations']. Step types (STEP_TYPES) can open and quit apps, open
websites / files / folders, hide or close every window, run a command, wait, click somewhere
on the screen, press a keyboard shortcut, type text, and control ST itself ('st').

run_step() does one step on this computer and returns (ok, message). It runs on a worker
thread (ui/automation_view.py); 'st' and 'notify' steps are handed back to the UI thread.
Clicking, shortcuts and typing need macOS's Accessibility permission for ST.
"""
from __future__ import annotations

import copy
import ctypes
import os
import subprocess
import sys
import time
import uuid
import webbrowser
from typing import Callable, Dict, List, Optional, Tuple

IS_MAC = sys.platform == 'darwin'
IS_WINDOWS = sys.platform == 'win32'
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# ── step types ────────────────────────────────────────────────────────────────

STEP_TYPES: Dict[str, str] = {
    'open_app':   'Open an app',
    'quit_app':   'Quit an app',
    'open_url':   'Open a website',
    'open_path':  'Open a file or folder',
    'hide_all':   'Hide all windows (show the desktop)',
    'quit_all':   'Close all apps',
    'shell':      'Run a command',
    'wait':       'Wait',
    'click':      'Click on the screen',
    'keys':       'Press a keyboard shortcut',
    'type_text':  'Type text',
    'st':         'ST-SoftwareTool action',
    'notify':     'Show a notification',
}

ST_ACTIONS: Dict[str, str] = {
    'show_window':    'Show the ST window',
    'hide_window':    'Hide the ST window',
    'terminal':       'Switch to Terminal mode',
    'gui':            'Switch to GUI mode (a tab)',
    'quick_scan':     'Start an AntiVirus quick scan',
    'vpn_on':         'Connect the VPN',
    'vpn_off':        'Disconnect the VPN',
}

ST_TABS = ['App Manager', 'Pinned  ★', 'Device Manager', 'File Manager', 'Task Manager',
           'Settings', 'Automation', 'Claude', 'Advanced Startup', 'AntiVirus', 'VPN']

KEEP_DEFAULT = 'Finder' if IS_MAC else 'explorer'


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def describe(step: dict) -> str:
    """One line for the steps list, e.g. "Open an app: Safari"."""
    t = step.get('type', '')
    label = STEP_TYPES.get(t, t)
    if t in ('open_app', 'quit_app'):
        return f'{label}: {step.get("app", "")}'
    if t == 'open_url':
        return f'{label}: {step.get("url", "")}'
    if t == 'open_path':
        return f'{label}: {step.get("path", "")}'
    if t == 'quit_all':
        keep = step.get('keep', '').strip()
        return label + (f' (keeps {keep} open)' if keep else '')
    if t == 'shell':
        return f'{label}: {step.get("command", "")}' + ('  (waits until it ends)'
                                                        if step.get('wait') else '')
    if t == 'wait':
        return f'{label} {float(step.get("seconds", 1)):g} s'
    if t == 'click':
        kind = {'right': 'Right-click', 'double': 'Double-click'}.get(step.get('button'), 'Click')
        text = f'{kind} at {step.get("x", 0)}, {step.get("y", 0)}'
        times = int(step.get('repeat', 1) or 1)
        if times > 1:
            text += f' — {times} times, every {float(step.get("interval", 1.0)):g} s'
        return text
    if t == 'keys':
        return f'{label}: {step.get("keys", "")}'
    if t == 'type_text':
        text = step.get('text', '')
        return f'{label}: "{text[:40]}{"…" if len(text) > 40 else ""}"'
    if t == 'st':
        action = ST_ACTIONS.get(step.get('action'), step.get('action', ''))
        if step.get('action') == 'gui' and step.get('tab'):
            action += f': {step["tab"].replace("  ★", "")}'
        return f'ST: {action}'
    if t == 'notify':
        return f'{label}: {step.get("text", "")}'
    return label


# ── templates ─────────────────────────────────────────────────────────────────

def _terminal_app() -> str:
    return 'Terminal' if IS_MAC else 'wt'


def _settings_open() -> dict:
    return ({'type': 'open_app', 'app': 'System Settings'} if IS_MAC
            else {'type': 'open_url', 'url': 'ms-settings:'})


def templates() -> List[dict]:
    """Ready-made automations (for this operating system)."""
    term_quit = 'Terminal' if IS_MAC else 'WindowsTerminal'
    settings_quit = 'System Settings' if IS_MAC else 'SystemSettings'
    shot = 'cmd+shift+3' if IS_MAC else 'win+shift+s'
    return [
        {'name': 'Open Terminal', 'steps': [{'type': 'open_app', 'app': _terminal_app()}]},
        {'name': 'Close Terminal', 'steps': [{'type': 'quit_app', 'app': term_quit}]},
        {'name': 'Open Settings', 'steps': [_settings_open()]},
        {'name': 'Close Settings', 'steps': [{'type': 'quit_app', 'app': settings_quit}]},
        {'name': 'Show Desktop', 'steps': [{'type': 'hide_all'}]},
        {'name': 'Close All Apps', 'steps': [{'type': 'quit_all', 'keep': KEEP_DEFAULT}]},
        {'name': 'Start Working', 'steps': [
            {'type': 'open_url', 'url': 'https://www.google.com'},
            {'type': 'wait', 'seconds': 1},
            {'type': 'open_app', 'app': _terminal_app()},
            {'type': 'notify', 'text': 'Your workspace is ready.'}]},
        {'name': 'Screenshot', 'steps': [{'type': 'keys', 'keys': shot}]},
        {'name': 'Quick Virus Scan', 'steps': [
            {'type': 'st', 'action': 'gui', 'tab': 'AntiVirus'},
            {'type': 'st', 'action': 'quick_scan'}]},
        {'name': 'ST Terminal', 'steps': [
            {'type': 'st', 'action': 'show_window'}, {'type': 'st', 'action': 'terminal'}]},
    ]


def from_template(tpl: dict) -> dict:
    return {'id': new_id(), 'name': tpl['name'], 'steps': copy.deepcopy(tpl['steps'])}


def load(settings: dict) -> List[dict]:
    items = settings.get('automations')
    if not isinstance(items, list):
        return []
    out = []
    for a in items:
        if isinstance(a, dict) and isinstance(a.get('steps'), list):
            a.setdefault('id', new_id())
            a.setdefault('name', 'Automation')
            out.append(a)
    return out


# ── macOS helpers (AppKit / Quartz through ctypes) ─────────────────────────────

def accessibility_allowed() -> bool:
    """Clicking, shortcuts and typing need Privacy & Security › Accessibility (macOS)."""
    if not IS_MAC:
        return True
    try:
        ax = ctypes.cdll.LoadLibrary(
            '/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')
        ax.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(ax.AXIsProcessTrusted())
    except Exception:
        return False


_NEEDS_ACCESS = ('ST needs permission to control the mouse and keyboard: System Settings › '
                 'Privacy & Security › Accessibility › turn on ST-SoftwareTool, then try again.')


def _mac_running_apps() -> List[Tuple[int, str, str, object]]:
    """Running apps with a Dock icon: (pid, name, bundle id, NSRunningApplication)."""
    from core import mac_appkit as mk
    vp = ctypes.c_void_p
    ws = mk._send(vp)(mk._cls(b'NSWorkspace'), mk._sel(b'sharedWorkspace'))
    apps = mk._send(vp)(ws, mk._sel(b'runningApplications'))
    n = mk._send(ctypes.c_ulong)(apps, mk._sel(b'count'))

    def text(obj) -> str:
        if not obj:
            return ''
        raw = mk._send(ctypes.c_char_p)(obj, mk._sel(b'UTF8String'))
        return raw.decode('utf-8', 'replace') if raw else ''
    out = []
    for i in range(n):
        app = mk._send(vp, ctypes.c_ulong)(apps, mk._sel(b'objectAtIndex:'), i)
        if mk._send(ctypes.c_long)(app, mk._sel(b'activationPolicy')) != 0:   # regular apps
            continue
        pid = int(mk._send(ctypes.c_int)(app, mk._sel(b'processIdentifier')))
        name = text(mk._send(vp)(app, mk._sel(b'localizedName')))
        bundle = text(mk._send(vp)(app, mk._sel(b'bundleIdentifier')))
        out.append((pid, name, bundle, app))
    return out


def running_app_names() -> List[str]:
    """Names of the running apps with windows (for picking one to quit)."""
    try:
        if IS_MAC:
            return sorted({n for _p, n, _b, _a in _mac_running_apps() if n})
        if IS_WINDOWS:
            return sorted({os.path.splitext(name)[0] for name in _win_window_processes()})
    except Exception:
        pass
    return []


def _mac_app_call(app, selector: bytes) -> bool:
    from core import mac_appkit as mk
    return bool(mk._send(ctypes.c_bool)(app, mk._sel(selector)))


_CG = None


def _cg():
    global _CG
    if _CG is None:
        import ctypes.util
        cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreGraphics'))

        class CGPoint(ctypes.Structure):
            _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]
        cg.CGPoint = CGPoint
        cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint,
                                               ctypes.c_uint32]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        cg.CGEventKeyboardSetUnicodeString.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                                       ctypes.c_void_p]
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CFRelease = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreFoundation')).CFRelease
        cg.CFRelease.argtypes = [ctypes.c_void_p]
        _CG = cg
    return _CG


_MAC_KEYS = {
    'a': 0, 's': 1, 'd': 2, 'f': 3, 'h': 4, 'g': 5, 'z': 6, 'x': 7, 'c': 8, 'v': 9, 'b': 11,
    'q': 12, 'w': 13, 'e': 14, 'r': 15, 'y': 16, 't': 17, '1': 18, '2': 19, '3': 20, '4': 21,
    '6': 22, '5': 23, '=': 24, '9': 25, '7': 26, '-': 27, '8': 28, '0': 29, ']': 30, 'o': 31,
    'u': 32, '[': 33, 'i': 34, 'p': 35, 'return': 36, 'enter': 36, 'l': 37, 'j': 38, "'": 39,
    'k': 40, ';': 41, '\\': 42, ',': 43, '/': 44, 'n': 45, 'm': 46, '.': 47, 'tab': 48,
    'space': 49, '`': 50, 'backspace': 51, 'esc': 53, 'escape': 53, 'delete': 117,
    'f1': 122, 'f2': 120, 'f3': 99, 'f4': 118, 'f5': 96, 'f6': 97, 'f7': 98, 'f8': 100,
    'f9': 101, 'f10': 109, 'f11': 103, 'f12': 111, 'left': 123, 'right': 124, 'down': 125,
    'up': 126, 'home': 115, 'end': 119, 'pageup': 116, 'pagedown': 121,
}
_MAC_MODS = {'cmd': 1 << 20, 'command': 1 << 20, 'shift': 1 << 17, 'ctrl': 1 << 18,
             'control': 1 << 18, 'alt': 1 << 19, 'option': 1 << 19, 'opt': 1 << 19}

_WIN_KEYS = {
    'return': 0x0D, 'enter': 0x0D, 'tab': 0x09, 'space': 0x20, 'backspace': 0x08, 'esc': 0x1B,
    'escape': 0x1B, 'delete': 0x2E, 'left': 0x25, 'up': 0x26, 'right': 0x27, 'down': 0x28,
    'home': 0x24, 'end': 0x23, 'pageup': 0x21, 'pagedown': 0x22,
    **{f'f{i}': 0x6F + i for i in range(1, 13)},
}
_WIN_MODS = {'ctrl': 0x11, 'control': 0x11, 'shift': 0x10, 'alt': 0x12, 'win': 0x5B,
             'cmd': 0x5B, 'windows': 0x5B}


def parse_keys(text: str) -> Tuple[List[str], str]:
    """"cmd+shift+4" -> (['cmd', 'shift'], '4'). Raises ValueError if it can't be pressed."""
    parts = [p.strip().lower() for p in (text or '').replace(' ', '').split('+') if p.strip()]
    if not parts:
        raise ValueError('No shortcut given')
    *mods, key = parts
    known_mods = _MAC_MODS if IS_MAC else _WIN_MODS
    for m in mods:
        if m not in known_mods:
            raise ValueError(f'Unknown key "{m}" (use cmd, ctrl, alt/option, shift'
                             f'{", win" if IS_WINDOWS else ""})')
    if IS_MAC and key not in _MAC_KEYS:
        raise ValueError(f'Unknown key "{key}"')
    if IS_WINDOWS and key not in _WIN_KEYS and len(key) != 1:
        raise ValueError(f'Unknown key "{key}"')
    return mods, key


# ── Windows helpers ───────────────────────────────────────────────────────────

def _win_top_windows() -> List[Tuple[int, int, str]]:
    """Visible top-level windows with a title: (hwnd, pid, class name)."""
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    out = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0 \
                and not user32.GetWindow(hwnd, 4):            # GW_OWNER: skip owned dialogs
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            out.append((hwnd, pid.value, cls.value))
        return True
    user32.EnumWindows(proc(each), 0)
    return out


def _win_window_processes() -> List[str]:
    try:
        import psutil
    except ImportError:
        return []
    names = set()
    for _h, pid, _cls in _win_top_windows():
        try:
            names.add(psutil.Process(pid).name())
        except Exception:
            pass
    return sorted(names)


_WIN_SHELL_CLASSES = {'Progman', 'WorkerW', 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd'}


# ── doing the steps ───────────────────────────────────────────────────────────

def _open_app(name: str) -> Tuple[bool, str]:
    name = (name or '').strip()
    if not name:
        return False, 'No app given'
    if IS_MAC:
        cmd = ['open', name] if (name.endswith('.app') or os.path.exists(name)) else ['open', '-a', name]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return False, (r.stderr.strip() or f'Could not open {name}')
        return True, f'Opened {name}'
    if IS_WINDOWS:
        try:
            if os.path.exists(name):
                os.startfile(name)
            else:   # app names Windows knows (notepad, wt, calc …) and ms-settings: links
                subprocess.Popen(['cmd', '/c', 'start', '', name], creationflags=NO_WINDOW)
            return True, f'Opened {name}'
        except OSError as exc:
            return False, str(exc)
    subprocess.Popen(['xdg-open', name])
    return True, f'Opened {name}'


def _quit_app(name: str) -> Tuple[bool, str]:
    name = (name or '').strip()
    if not name:
        return False, 'No app given'
    if IS_MAC:
        want = name[:-4] if name.lower().endswith('.app') else name
        want = os.path.basename(want).lower()
        found = [(pid, n, app) for pid, n, _b, app in _mac_running_apps()
                 if n.lower() == want and pid != os.getpid()]
        if not found:
            return True, f'{name} was not running'
        for _pid, _n, app in found:
            _mac_app_call(app, b'terminate')       # like ⌘Q: the app may ask to save first
        return True, f'Asked {name} to quit'
    if IS_WINDOWS:
        image = name if name.lower().endswith('.exe') else f'{name}.exe'
        r = subprocess.run(['taskkill', '/IM', image], capture_output=True, text=True,
                           timeout=30, creationflags=NO_WINDOW)
        if r.returncode != 0 and 'not found' in (r.stdout + r.stderr).lower():
            return True, f'{name} was not running'
        return r.returncode == 0, (r.stdout.strip() or r.stderr.strip() or f'Closed {name}')
    r = subprocess.run(['pkill', '-x', name], capture_output=True)
    return True, f'Asked {name} to quit'


def _keep_list(text: str) -> List[str]:
    return [k.strip().lower() for k in (text or '').split(',') if k.strip()]


def _quit_all(keep_text: str) -> Tuple[bool, str]:
    keep = set(_keep_list(keep_text))
    if IS_MAC:
        n = 0
        for pid, name, bundle, app in _mac_running_apps():
            if pid == os.getpid() or bundle == 'com.apple.finder' or name.lower() in keep:
                continue
            _mac_app_call(app, b'terminate')
            n += 1
        return True, f'Asked {n} app(s) to quit (Finder and ST stay)'
    if IS_WINDOWS:
        import psutil
        user32 = ctypes.windll.user32
        n = 0
        for hwnd, pid, cls in _win_top_windows():
            if pid == os.getpid() or cls in _WIN_SHELL_CLASSES:
                continue
            try:
                exe = os.path.splitext(psutil.Process(pid).name())[0].lower()
            except Exception:
                exe = ''
            if exe in keep and cls != 'CabinetWClass':     # folder windows still close
                continue
            user32.PostMessageW(hwnd, 0x0010, 0, 0)       # WM_CLOSE: apps may ask to save
            n += 1
        return True, f'Asked {n} window(s) to close'
    return False, 'Not supported on this system'


def _hide_all() -> Tuple[bool, str]:
    if IS_MAC:
        n = 0
        for pid, _name, bundle, app in _mac_running_apps():
            if pid == os.getpid():
                continue
            if _mac_app_call(app, b'hide'):
                n += 1
        return True, f'Hid {n} app(s)'
    if IS_WINDOWS:
        subprocess.Popen(['powershell', '-NoProfile', '-Command',
                          '(New-Object -ComObject Shell.Application).MinimizeAll()'],
                         creationflags=NO_WINDOW)
        return True, 'Minimised all windows'
    return False, 'Not supported on this system'


def _shell(command: str, wait: bool) -> Tuple[bool, str]:
    command = (command or '').strip()
    if not command:
        return False, 'No command given'
    if IS_WINDOWS:
        args, kw = ['cmd', '/c', command], {'creationflags': NO_WINDOW}
    else:
        args, kw = [os.environ.get('SHELL', '/bin/zsh'), '-lc', command], {}
    if not wait:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
        return True, 'Started'
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=600, **kw)
    except subprocess.TimeoutExpired:
        return False, 'Still running after 10 minutes — stopped waiting'
    out = (r.stdout or r.stderr or '').strip().splitlines()
    tail = out[-1][:160] if out else ''
    if r.returncode != 0:
        return False, f'Exit code {r.returncode}' + (f': {tail}' if tail else '')
    return True, tail or 'Done'


def _click(x: float, y: float, button: str) -> Tuple[bool, str]:
    if IS_MAC:
        if not accessibility_allowed():
            return False, _NEEDS_ACCESS
        cg = _cg()
        pt = cg.CGPoint(float(x), float(y))
        right = button == 'right'
        down, up, btn = (3, 4, 1) if right else (1, 2, 0)
        move = cg.CGEventCreateMouseEvent(None, 5, pt, 0)
        cg.CGEventPost(0, move)
        cg.CFRelease(move)
        for click in (1, 2) if button == 'double' else (1,):
            for kind in (down, up):
                ev = cg.CGEventCreateMouseEvent(None, kind, pt, btn)
                cg.CGEventSetIntegerValueField(ev, 1, click)    # kCGMouseEventClickState
                cg.CGEventPost(0, ev)
                cg.CFRelease(ev)
                time.sleep(0.02)
        return True, f'Clicked at {x:g}, {y:g}'
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        down, up = (0x0008, 0x0010) if button == 'right' else (0x0002, 0x0004)
        for _ in range(2 if button == 'double' else 1):
            user32.mouse_event(down, 0, 0, 0, 0)
            user32.mouse_event(up, 0, 0, 0, 0)
            time.sleep(0.03)
        return True, f'Clicked at {x:g}, {y:g}'
    return False, 'Not supported on this system'


def _keys(text: str) -> Tuple[bool, str]:
    try:
        mods, key = parse_keys(text)
    except ValueError as exc:
        return False, str(exc)
    if IS_MAC:
        if not accessibility_allowed():
            return False, _NEEDS_ACCESS
        cg = _cg()
        flags = 0
        for m in mods:
            flags |= _MAC_MODS[m]
        for down in (True, False):
            ev = cg.CGEventCreateKeyboardEvent(None, _MAC_KEYS[key], down)
            cg.CGEventSetFlags(ev, flags)
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)
            time.sleep(0.02)
        return True, f'Pressed {text}'
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        vk = _WIN_KEYS.get(key)
        if vk is None:
            vk = user32.VkKeyScanW(ord(key)) & 0xFF
        codes = [_WIN_MODS[m] for m in mods] + [vk]
        for c in codes:
            user32.keybd_event(c, 0, 0, 0)
        for c in reversed(codes):
            user32.keybd_event(c, 0, 2, 0)                    # KEYEVENTF_KEYUP
        return True, f'Pressed {text}'
    return False, 'Not supported on this system'


def _type_text(text: str) -> Tuple[bool, str]:
    if not text:
        return True, 'Nothing to type'
    if IS_MAC:
        if not accessibility_allowed():
            return False, _NEEDS_ACCESS
        cg = _cg()
        for ch in text:
            units = ch.encode('utf-16-le')
            buf = ctypes.create_string_buffer(units, len(units))
            for down in (True, False):
                ev = cg.CGEventCreateKeyboardEvent(None, 0, down)
                cg.CGEventKeyboardSetUnicodeString(ev, len(units) // 2, buf)
                cg.CGEventPost(0, ev)
                cg.CFRelease(ev)
            time.sleep(0.01)
        return True, f'Typed {len(text)} character(s)'
    if IS_WINDOWS:
        from ctypes import wintypes

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [('wVk', wintypes.WORD), ('wScan', wintypes.WORD),
                        ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD),
                        ('dwExtraInfo', ctypes.c_size_t)]

        class INPUT(ctypes.Structure):
            class _U(ctypes.Union):
                _fields_ = [('ki', KEYBDINPUT), ('pad', ctypes.c_byte * 32)]
            _anonymous_ = ('u',)
            _fields_ = [('type', wintypes.DWORD), ('u', _U)]
        for unit in memoryview(text.encode('utf-16-le')).cast('H'):
            for flags in (0x0004, 0x0004 | 0x0002):           # KEYEVENTF_UNICODE (+ KEYUP)
                inp = INPUT(type=1)
                inp.ki = KEYBDINPUT(0, unit, flags, 0, 0)
                ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
            time.sleep(0.005)
        return True, f'Typed {len(text)} character(s)'
    return False, 'Not supported on this system'


def run_step(step: dict, ui: Optional[Callable[[dict], Tuple[bool, str]]] = None,
             should_stop: Optional[Callable[[], bool]] = None) -> Tuple[bool, str]:
    """Do one step. ui(step) does 'st' / 'notify' steps on the UI thread."""
    t = step.get('type')
    try:
        if t == 'open_app':
            return _open_app(step.get('app', ''))
        if t == 'quit_app':
            return _quit_app(step.get('app', ''))
        if t == 'open_url':
            url = (step.get('url') or '').strip()
            if not url:
                return False, 'No website given'
            if '://' not in url and not url.endswith(':') and not url.startswith('ms-'):
                url = 'https://' + url
            if IS_WINDOWS and url.startswith('ms-'):
                os.startfile(url)
            elif not webbrowser.open(url):
                return False, f'Could not open {url}'
            return True, f'Opened {url}'
        if t == 'open_path':
            path = os.path.expanduser((step.get('path') or '').strip())
            if not os.path.exists(path):
                return False, f'Not found: {path}'
            if IS_MAC:
                subprocess.run(['open', path], timeout=30)
            elif IS_WINDOWS:
                os.startfile(path)
            else:
                subprocess.Popen(['xdg-open', path])
            return True, f'Opened {path}'
        if t == 'hide_all':
            return _hide_all()
        if t == 'quit_all':
            return _quit_all(step.get('keep', KEEP_DEFAULT))
        if t == 'shell':
            return _shell(step.get('command', ''), bool(step.get('wait')))
        if t == 'wait':
            end = time.monotonic() + max(0.0, min(3600.0, float(step.get('seconds', 1))))
            while time.monotonic() < end:
                if should_stop and should_stop():
                    return False, 'Stopped'
                time.sleep(min(0.1, max(0.0, end - time.monotonic())))
            return True, 'Waited'
        if t == 'click':
            times = max(1, min(100000, int(step.get('repeat', 1))))
            gap = max(0.01, float(step.get('interval', 1.0)))
            ok, msg = True, ''
            for n in range(times):                    # repeat: an auto-clicker
                if should_stop and should_stop():
                    return False, f'Stopped after {n} click(s)'
                ok, msg = _click(float(step.get('x', 0)), float(step.get('y', 0)),
                                 step.get('button', 'left'))
                if not ok:
                    return ok, msg
                if n < times - 1:
                    end = time.monotonic() + gap
                    while time.monotonic() < end:
                        if should_stop and should_stop():
                            return False, f'Stopped after {n + 1} click(s)'
                        time.sleep(min(0.05, max(0.0, end - time.monotonic())))
            if times > 1:
                msg = f'Clicked {times} times at {step.get("x", 0)}, {step.get("y", 0)}'
            return ok, msg
        if t == 'keys':
            return _keys(step.get('keys', ''))
        if t == 'type_text':
            return _type_text(step.get('text', ''))
        if t in ('st', 'notify'):
            if ui is None:
                return False, 'Needs the ST window'
            return ui(step)
        return False, f'Unknown step type: {t}'
    except Exception as exc:
        return False, str(exc)


# ── low-level input for Claude's computer control (core/claude_agent.py) ──────
# Coordinates: macOS = global points (as Qt), Windows = real screen pixels.

_KEY_ALIASES = {
    'enter': 'return', 'kp_enter': 'return', 'escape': 'esc', 'backspace': 'backspace',
    'back_space': 'backspace', 'page_down': 'pagedown', 'page_up': 'pageup', 'pgdn': 'pagedown',
    'pgup': 'pageup', 'del': 'delete', 'minus': '-', 'equal': '=', 'comma': ',', 'period': '.',
    'slash': '/', 'semicolon': ';', 'apostrophe': "'", 'grave': '`', 'bracketleft': '[',
    'bracketright': ']', 'backslash': '\\', 'arrowleft': 'left', 'arrowright': 'right',
    'arrowup': 'up', 'arrowdown': 'down', ' ': 'space',
}
_MOD_ALIASES = {'super': 'cmd', 'meta': 'cmd', 'command': 'cmd', 'win': 'cmd', 'windows': 'cmd',
                'option': 'alt', 'opt': 'alt', 'control': 'ctrl'}


def normalize_combo(text: str) -> Tuple[List[str], str]:
    """Claude's key names ("ctrl+s", "Return", "super+Tab", "Page_Down") -> (modifiers, key)."""
    parts = [p.strip() for p in (text or '').split('+') if p.strip()]
    if not parts:
        raise ValueError('No key given')
    *mods, key = parts
    mods = [_MOD_ALIASES.get(m.lower(), m.lower()) for m in mods]
    if IS_WINDOWS:
        mods = ['win' if m == 'cmd' else m for m in mods]
    k = key.lower()
    k = _KEY_ALIASES.get(k, k)
    if len(key) == 1:
        k = key.lower()
    for m in mods:
        if m not in ('cmd', 'ctrl', 'alt', 'shift', 'win'):
            raise ValueError(f'Unknown modifier "{m}"')
    if IS_MAC and k not in _MAC_KEYS:
        raise ValueError(f'Unknown key "{key}"')
    if IS_WINDOWS and k not in _WIN_KEYS and len(k) != 1:
        raise ValueError(f'Unknown key "{key}"')
    return mods, k


def _mac_flags(mods: List[str]) -> int:
    flags = 0
    for m in mods:
        flags |= _MAC_MODS.get(m, 0)
    return flags


def _win_vk(key: str) -> int:
    vk = _WIN_KEYS.get(key)
    if vk is None:
        vk = ctypes.windll.user32.VkKeyScanW(ord(key)) & 0xFF
    return vk


def press_combo(text: str, phase: str = 'tap', repeat: int = 1) -> Tuple[bool, str]:
    """Press a key combo: phase 'tap' (down + up, `repeat` times), 'down' or 'up'."""
    try:
        mods, key = normalize_combo(text)
    except ValueError as exc:
        return False, str(exc)
    if IS_MAC:
        if not accessibility_allowed():
            return False, _NEEDS_ACCESS
        cg = _cg()
        flags = _mac_flags(mods)
        downs = {'tap': (True, False), 'down': (True,), 'up': (False,)}[phase]
        for _ in range(max(1, repeat) if phase == 'tap' else 1):
            for down in downs:
                ev = cg.CGEventCreateKeyboardEvent(None, _MAC_KEYS[key], down)
                cg.CGEventSetFlags(ev, flags if down or phase == 'tap' else 0)
                cg.CGEventPost(0, ev)
                cg.CFRelease(ev)
                time.sleep(0.015)
        return True, 'OK'
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        codes = [_WIN_MODS[m] for m in mods] + [_win_vk(key)]
        for _ in range(max(1, repeat) if phase == 'tap' else 1):
            if phase in ('tap', 'down'):
                for c in codes:
                    user32.keybd_event(c, 0, 0, 0)
            if phase in ('tap', 'up'):
                for c in reversed(codes):
                    user32.keybd_event(c, 0, 2, 0)
            time.sleep(0.015)
        return True, 'OK'
    return False, 'Not supported on this system'


def _hold_mods(mods: List[str], down: bool) -> None:
    """Windows: press / release modifier keys around a click or scroll."""
    if IS_WINDOWS:
        for m in (mods if down else reversed(mods)):
            ctypes.windll.user32.keybd_event(_WIN_MODS[m], 0, 0 if down else 2, 0)


def mouse(action: str, x: Optional[float] = None, y: Optional[float] = None,
          clicks: int = 1, button: str = 'left', modifiers: str = '',
          to: Optional[Tuple[float, float]] = None) -> Tuple[bool, str]:
    """action: 'move', 'click', 'down', 'up', 'drag' (from x,y to `to`)."""
    mods = []
    if modifiers:
        try:
            mods, _ = normalize_combo(modifiers + '+a')
        except ValueError as exc:
            return False, str(exc)
    if IS_MAC:
        if not accessibility_allowed():
            return False, _NEEDS_ACCESS
        cg = _cg()
        if x is None or y is None:
            pos = _mac_cursor()
            x, y = pos
        flags = _mac_flags(mods)
        btn = {'left': 0, 'right': 1, 'middle': 2}[button]
        kinds = {'left': (1, 2, 6), 'right': (3, 4, 7), 'middle': (25, 26, 27)}[button]  # down, up, drag

        def post(kind, px, py, count=1):
            ev = cg.CGEventCreateMouseEvent(None, kind, cg.CGPoint(float(px), float(py)), btn)
            cg.CGEventSetIntegerValueField(ev, 1, count)
            if flags:
                cg.CGEventSetFlags(ev, flags)
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)
        if action == 'move':
            post(5, x, y)
        elif action == 'click':
            post(5, x, y)
            for n in range(1, max(1, clicks) + 1):
                post(kinds[0], x, y, n)
                post(kinds[1], x, y, n)
                time.sleep(0.03)
        elif action == 'down':
            post(kinds[0], x, y)
        elif action == 'up':
            post(kinds[1], x, y)
        elif action == 'drag' and to is not None:
            post(5, x, y)
            post(kinds[0], x, y)
            steps = 12
            for i in range(1, steps + 1):
                post(kinds[2], x + (to[0] - x) * i / steps, y + (to[1] - y) * i / steps)
                time.sleep(0.01)
            post(kinds[1], to[0], to[1])
        return True, 'OK'
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        flags_down, flags_up = {'left': (0x0002, 0x0004), 'right': (0x0008, 0x0010),
                                'middle': (0x0020, 0x0040)}[button]
        if x is not None and y is not None:
            user32.SetCursorPos(int(x), int(y))
        _hold_mods(mods, True)
        try:
            if action == 'click':
                for _ in range(max(1, clicks)):
                    user32.mouse_event(flags_down, 0, 0, 0, 0)
                    user32.mouse_event(flags_up, 0, 0, 0, 0)
                    time.sleep(0.03)
            elif action == 'down':
                user32.mouse_event(flags_down, 0, 0, 0, 0)
            elif action == 'up':
                user32.mouse_event(flags_up, 0, 0, 0, 0)
            elif action == 'drag' and to is not None:
                user32.mouse_event(flags_down, 0, 0, 0, 0)
                steps = 12
                for i in range(1, steps + 1):
                    user32.SetCursorPos(int(x + (to[0] - x) * i / steps), int(y + (to[1] - y) * i / steps))
                    time.sleep(0.01)
                user32.mouse_event(flags_up, 0, 0, 0, 0)
        finally:
            _hold_mods(mods, False)
        return True, 'OK'
    return False, 'Not supported on this system'


def scroll(direction: str, amount: int, x: Optional[float] = None, y: Optional[float] = None,
           modifiers: str = '') -> Tuple[bool, str]:
    amount = max(1, min(50, int(amount)))
    if x is not None and y is not None:
        ok, msg = mouse('move', x, y)
        if not ok:
            return ok, msg
    if IS_MAC:
        cg = _cg()
        cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
        cg.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                                     ctypes.c_int32, ctypes.c_int32]
        dy = {'up': 1, 'down': -1}.get(direction, 0)
        dx = {'left': 1, 'right': -1}.get(direction, 0)
        flags = 0
        if modifiers:
            try:
                flags = _mac_flags(normalize_combo(modifiers + '+a')[0])
            except ValueError:
                pass
        for _ in range(amount):
            ev = cg.CGEventCreateScrollWheelEvent(None, 1, 2, dy * 3, dx * 3)   # lines, 2 axes
            if flags:
                cg.CGEventSetFlags(ev, flags)
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)
            time.sleep(0.01)
        return True, 'OK'
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        if direction in ('up', 'down'):
            user32.mouse_event(0x0800, 0, 0, (120 if direction == 'up' else -120) * amount, 0)
        else:
            user32.mouse_event(0x01000, 0, 0, (120 if direction == 'right' else -120) * amount, 0)
        return True, 'OK'
    return False, 'Not supported on this system'


def _mac_cursor() -> Tuple[float, float]:
    cg = _cg()
    cg.CGEventCreate.restype = ctypes.c_void_p
    cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    cg.CGEventGetLocation.restype = cg.CGPoint
    cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
    ev = cg.CGEventCreate(None)
    p = cg.CGEventGetLocation(ev)
    cg.CFRelease(ev)
    return p.x, p.y


def cursor_position() -> Tuple[float, float]:
    """macOS: global points; Windows: real pixels."""
    if IS_MAC:
        return _mac_cursor()
    if IS_WINDOWS:
        from ctypes import wintypes
        pt = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return float(pt.x), float(pt.y)
    return 0.0, 0.0


def type_text(text: str) -> Tuple[bool, str]:
    return _type_text(text)
