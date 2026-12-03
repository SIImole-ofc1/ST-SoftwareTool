"""Automation: one-click buttons that run a list of steps (the Automation tab).

An automation is {'id', 'name', 'steps': [step, …]}; a step is {'type': …, **fields}. They
are kept in settings['automations']. Step types (STEP_TYPES, grouped in STEP_GROUPS for the Add
Step menu) can open and quit apps, open websites / files / folders, hide or close every window,
open Claude or ask it something (the Claude app, else claude.ai), click, press shortcuts, type
text, set the volume and control the music, say something out loud, switch Light / Dark mode,
take a screenshot, copy text, lock the screen, run a command, wait, show a notification and
control ST itself ('st').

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
import urllib.parse
import uuid
import webbrowser
from typing import Callable, Dict, List, Optional, Tuple

IS_MAC = sys.platform == 'darwin'
IS_WINDOWS = sys.platform == 'win32'
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# ── step types ────────────────────────────────────────────────────────────────

STEP_TYPES: Dict[str, str] = {
    'open_app':    'Open an app',
    'quit_app':    'Quit an app',
    'open_url':    'Open a website',
    'open_path':   'Open a file or folder',
    'hide_all':    'Hide all windows (show the desktop)',
    'quit_all':    'Close all apps',
    'claude_open': 'Open Claude',
    'claude_ask':  'Ask Claude something',
    'click':       'Click on the screen',
    'keys':        'Press a keyboard shortcut in an app',
    'type_text':   'Type text into an app',
    'volume':      'Set the volume / mute',
    'media':       'Control the music (play, pause, next)',
    'speak':       'Say something out loud',
    'dark_mode':   'Switch Light / Dark mode',
    'screenshot':  'Take a screenshot',
    'clipboard':   'Copy text to the clipboard',
    'lock':        'Lock the screen',
    'shell':       'Run a command',
    'wait':        'Wait',
    'notify':      'Show a notification',
    'st':          'ST-SoftwareTool action',
}

# The Add Step menu, by topic
STEP_GROUPS = (
    ('Apps, Files && Websites', ('open_app', 'quit_app', 'open_url', 'open_path', 'hide_all',
                                 'quit_all')),
    ('Claude', ('claude_open', 'claude_ask')),
    ('Keyboard && Mouse', ('click', 'keys', 'type_text')),
    ('Sound && Music', ('volume', 'media', 'speak')),
    ('System', ('dark_mode', 'screenshot', 'clipboard', 'lock', 'shell')),
    ('Timing, Notifications && ST', ('wait', 'notify', 'st')),
)

VOLUME_ACTIONS = {'set': 'Set the volume to', 'up': 'Turn it up (+10%)',
                  'down': 'Turn it down (−10%)', 'mute': 'Mute', 'unmute': 'Unmute'}
MEDIA_ACTIONS = {'playpause': 'Play / pause', 'next': 'Next song', 'previous': 'Previous song'}
DARK_MODES = {'dark': 'Dark mode', 'light': 'Light mode', 'toggle': 'Switch between the two'}

CLAUDE_BUNDLE = 'com.anthropic.claudefordesktop'     # the Claude app (macOS)
CLAUDE_WEB = 'https://claude.ai/new'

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
           'Settings', 'Automation', 'Advanced Startup', 'AntiVirus', 'VPN']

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
        where = step.get('target') or 'the app you were using'
        return f'Press {pretty_keys(step.get("keys", ""))} in {where}'
    if t == 'type_text':
        text = step.get('text', '')
        where = step.get('target') or 'the app you were using'
        return f'Type "{text[:40]}{"…" if len(text) > 40 else ""}" into {where}'
    if t == 'st':
        action = ST_ACTIONS.get(step.get('action'), step.get('action', ''))
        if step.get('action') == 'gui' and step.get('tab'):
            action += f': {step["tab"].replace("  ★", "")}'
        return f'ST: {action}'
    if t == 'notify':
        return f'{label}: {step.get("text", "")}'
    if t == 'claude_ask':
        q = ' '.join((step.get('prompt') or '').split())
        where = ' (claude.ai)' if step.get('where') == 'web' else ''
        if not q:
            return f'Open a new chat in Claude{where}'
        tail = ' — and send it' if step.get('send', True) else ' — you send it'
        return f'Ask Claude{where}: "{q[:40]}{"…" if len(q) > 40 else ""}"{tail}'
    if t == 'volume':
        act = step.get('action', 'set')
        if act == 'set':
            return f'Set the volume to {int(step.get("level", 50))}%'
        return {'up': 'Volume up (+10%)', 'down': 'Volume down (−10%)', 'mute': 'Mute the sound',
                'unmute': 'Unmute the sound'}.get(act, label)
    if t == 'media':
        return 'Music: ' + MEDIA_ACTIONS.get(step.get('action', 'playpause'), 'Play / pause').lower()
    if t == 'speak':
        text = step.get('text', '')
        return f'Say "{text[:40]}{"…" if len(text) > 40 else ""}"'
    if t == 'dark_mode':
        return {'dark': 'Switch to Dark mode', 'light': 'Switch to Light mode'}.get(
            step.get('mode', 'toggle'), 'Switch between Light and Dark mode')
    if t == 'screenshot':
        return f'Take a screenshot (saved in {step.get("folder") or "~/Desktop"})'
    if t == 'clipboard':
        text = ' '.join((step.get('text') or '').split())
        return f'Copy "{text[:40]}{"…" if len(text) > 40 else ""}" to the clipboard'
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
        # Claude
        {'name': 'Open Claude', 'steps': [{'type': 'claude_open'}]},
        {'name': 'New Claude Chat', 'steps': [
            {'type': 'claude_ask', 'prompt': '', 'new_chat': True, 'send': False}]},
        {'name': 'Plan My Day with Claude', 'steps': [
            {'type': 'claude_ask', 'new_chat': True, 'send': False,
             'prompt': 'Help me plan my day. Here is what I need to get done today:\n'}]},
        {'name': 'Ask Claude About the Clipboard', 'steps': [
            {'type': 'claude_ask', 'new_chat': True, 'send': False,
             'prompt': 'Please explain this simply:\n'},
            {'type': 'keys', 'keys': 'cmd+v' if IS_MAC else 'ctrl+v', 'target': 'Claude'},
            {'type': 'keys', 'keys': 'return', 'target': 'Claude'}]},
        # Sound, music and the screen
        {'name': 'Focus for 25 Minutes', 'steps': [
            {'type': 'hide_all'},
            {'type': 'volume', 'action': 'mute'},
            {'type': 'notify', 'text': 'Focus time: 25 minutes. The sound is off until then.'},
            {'type': 'wait', 'seconds': 1500},
            {'type': 'volume', 'action': 'unmute'},
            {'type': 'notify', 'text': 'Time for a 5-minute break!'},
            {'type': 'speak', 'text': 'Time for a short break.'}]},
        {'name': 'Music Break', 'steps': [
            {'type': 'volume', 'action': 'set', 'level': 40},
            {'type': 'media', 'action': 'playpause'},
            {'type': 'notify', 'text': 'Enjoy the music.'}]},
        {'name': 'Next Song', 'steps': [{'type': 'media', 'action': 'next'}]},
        {'name': 'Dark Mode', 'steps': [{'type': 'dark_mode', 'mode': 'dark'}]},
        {'name': 'Light Mode', 'steps': [{'type': 'dark_mode', 'mode': 'light'}]},
        {'name': 'Screenshot to Desktop', 'steps': [
            {'type': 'screenshot', 'folder': '~/Desktop'},
            {'type': 'notify', 'text': 'Screenshot saved on your Desktop.'}]},
        {'name': 'Lock Screen', 'steps': [{'type': 'lock'}]},
        {'name': 'End of the Day', 'steps': [
            {'type': 'notify', 'text': 'Closing your apps — good work today!'},
            {'type': 'quit_all', 'keep': KEEP_DEFAULT},
            {'type': 'wait', 'seconds': 3},
            {'type': 'lock'}]},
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
_asked_access = False


def request_accessibility() -> None:
    """macOS: show the system's "allow ST to control this computer" prompt and open
    System Settings › Privacy & Security › Accessibility (once per run of ST)."""
    global _asked_access
    if not IS_MAC or _asked_access:
        return
    _asked_access = True
    try:
        import ctypes.util
        ax = ctypes.cdll.LoadLibrary(
            '/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreFoundation'))
        vp = ctypes.c_void_p
        key = vp.in_dll(ax, 'kAXTrustedCheckOptionPrompt')
        true = vp.in_dll(cf, 'kCFBooleanTrue')
        cf.CFDictionaryCreate.restype = vp
        cf.CFDictionaryCreate.argtypes = [vp, ctypes.POINTER(vp), ctypes.POINTER(vp), ctypes.c_long,
                                          vp, vp]
        keys, values = (vp * 1)(key.value), (vp * 1)(true.value)
        options = cf.CFDictionaryCreate(None, keys, values, 1,
                                        ctypes.addressof(vp.in_dll(cf, 'kCFTypeDictionaryKeyCallBacks')),
                                        ctypes.addressof(vp.in_dll(cf, 'kCFTypeDictionaryValueCallBacks')))
        ax.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
        ax.AXIsProcessTrustedWithOptions.argtypes = [vp]
        ax.AXIsProcessTrustedWithOptions(options)
        cf.CFRelease.argtypes = [vp]
        cf.CFRelease(options)
    except Exception:
        pass
    try:
        subprocess.Popen(['open', 'x-apple.systempreferences:com.apple.preference.security'
                                  '?Privacy_Accessibility'])
    except OSError:
        pass


def _no_access() -> Tuple[bool, str]:
    request_accessibility()
    return False, _NEEDS_ACCESS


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


_last_other_pid = 0           # the app in front before ST (macOS), see note_front_app()


def note_front_app() -> None:
    """macOS: remember which other app is in front (called every second or so), so ST can hand
    the front back to it before pressing keys "in the app you were using"."""
    global _last_other_pid
    if not IS_MAC:
        return
    try:
        from core import mac_appkit as mk
        vp = ctypes.c_void_p
        ws = mk._send(vp)(mk._cls(b'NSWorkspace'), mk._sel(b'sharedWorkspace'))
        app = mk._send(vp)(ws, mk._sel(b'frontmostApplication'))
        if app:
            pid = int(mk._send(ctypes.c_int)(app, mk._sel(b'processIdentifier')))
            if pid != os.getpid():
                _last_other_pid = pid
    except Exception:
        pass


def activate_previous_app() -> bool:
    """macOS: bring the app that was in front before ST back to the front."""
    if not IS_MAC or not _last_other_pid:
        return False
    try:
        from core import mac_appkit as mk
        vp = ctypes.c_void_p
        app = mk._send(vp, ctypes.c_int)(mk._cls(b'NSRunningApplication'),
                                         mk._sel(b'runningApplicationWithProcessIdentifier:'),
                                         _last_other_pid)
        if not app:
            return False
        return bool(mk._send(ctypes.c_bool, ctypes.c_ulong)(app, mk._sel(b'activateWithOptions:'), 3))
    except Exception:
        return False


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
_WIN_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}


def pretty_keys(text: str) -> str:
    """'cmd+shift+4' -> '⌘⇧4' (macOS) / 'ctrl+alt+t' -> 'Ctrl+Alt+T' (Windows)."""
    try:
        mods, key = parse_keys(text)
    except ValueError:
        return text or ''
    names = {'return': 'Return', 'enter': 'Return', 'tab': 'Tab', 'space': 'Space',
             'backspace': 'Backspace', 'esc': 'Esc', 'escape': 'Esc', 'delete': 'Delete',
             'left': '←', 'right': '→', 'up': '↑', 'down': '↓', 'home': 'Home', 'end': 'End',
             'pageup': 'Page Up', 'pagedown': 'Page Down'}
    k = names.get(key, key.upper())
    if IS_MAC:
        sym = {'ctrl': '⌃', 'control': '⌃', 'alt': '⌥', 'option': '⌥', 'opt': '⌥', 'shift': '⇧',
               'cmd': '⌘', 'command': '⌘'}
        order = ['⌃', '⌥', '⇧', '⌘']
        return ''.join(sorted({sym[m] for m in mods}, key=order.index)) + k
    label = {'ctrl': 'Ctrl', 'control': 'Ctrl', 'alt': 'Alt', 'shift': 'Shift', 'win': 'Win',
             'cmd': 'Win', 'windows': 'Win'}
    return '+'.join([label[m] for m in mods] + [k])


def win_vk(key: str) -> Optional[int]:
    """Windows virtual-key code of a key name ('a', 'f5', 'left', '/')."""
    vk = _WIN_KEYS.get(key)
    if vk is None and len(key) == 1 and IS_WINDOWS:
        res = ctypes.windll.user32.VkKeyScanW(ord(key))
        vk = res & 0xFF if res != -1 else None
    elif vk is None and len(key) == 1 and (key.isalnum()):
        vk = ord(key.upper())
    return vk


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


def focus_app(name: str) -> Tuple[bool, str]:
    """Bring an app to the front (opening it if it isn't running) — before keys / typing."""
    name = (name or '').strip()
    if IS_MAC:
        return _open_app(name)                       # `open -a` brings a running app forward
    if IS_WINDOWS:
        import psutil
        want = os.path.splitext(os.path.basename(name))[0].lower()
        for hwnd, pid, _cls in _win_top_windows():
            try:
                exe = os.path.splitext(psutil.Process(pid).name())[0].lower()
            except Exception:
                continue
            if exe == want:
                return (True, f'{name} is in front') if win_foreground(hwnd) else \
                    (False, f'Windows did not let ST bring {name} to the front')
        ok, msg = _open_app(name)
        if ok:
            time.sleep(1.5)                          # give it time to open its window
        return ok, msg
    return False, 'Not supported on this system'


def win_foreground(hwnd: int) -> bool:
    """Windows: bring a window to the front. Windows only lets the app in front do that, so
    an Alt key press first (the usual way) unlocks it when ST isn't in front."""
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)                   # SW_RESTORE
    if user32.SetForegroundWindow(hwnd):
        return True
    user32.keybd_event(0x12, 0, 0, 0)                # Alt down / up
    user32.keybd_event(0x12, 0, 2, 0)
    return bool(user32.SetForegroundWindow(hwnd))


def win_previous_window(own_hwnd: int) -> Optional[int]:
    """Windows: the window just below ST's in the z-order that belongs to another app (the one
    the user was using before switching to ST)."""
    user32 = ctypes.windll.user32
    user32.GetWindow.restype = ctypes.c_void_p
    user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    from ctypes import wintypes
    h = user32.GetWindow(own_hwnd, 2)                # GW_HWNDNEXT
    for _ in range(5000):
        if not h:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value != os.getpid() and user32.IsWindowVisible(h) \
                and user32.GetWindowTextLengthW(h) > 0 and not user32.GetWindow(h, 4) \
                and not user32.GetWindowLongW(ctypes.c_void_p(h), -20) & 0x80:   # WS_EX_TOOLWINDOW
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(ctypes.c_void_p(h), cls, 256)
            if cls.value not in _WIN_SHELL_CLASSES:
                return h
        h = user32.GetWindow(h, 2)
    return None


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
            return _no_access()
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
            return _no_access()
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
        return True, f'Pressed {pretty_keys(text)}'
    if IS_WINDOWS:
        user32 = ctypes.windll.user32
        vk = win_vk(key)
        if vk is None:
            return False, f'Unknown key "{key}"'
        codes = [_WIN_MODS[m] for m in mods] + [vk]
        # arrows, Home / End, Page Up / Down, Insert, Delete and the Windows key are
        # "extended" keys: without the flag Windows reads them as the number pad's keys
        ext = lambda c: 1 if c in _WIN_EXTENDED else 0     # KEYEVENTF_EXTENDEDKEY
        for c in codes:
            user32.keybd_event(c, 0, ext(c), 0)
        for c in reversed(codes):
            user32.keybd_event(c, 0, 2 | ext(c), 0)        # KEYEVENTF_KEYUP
        return True, f'Pressed {pretty_keys(text)}'
    return False, 'Not supported on this system'


def _type_text(text: str) -> Tuple[bool, str]:
    if not text:
        return True, 'Nothing to type'
    if IS_MAC:
        if not accessibility_allowed():
            return _no_access()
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


# ── Claude ───────────────────────────────────────────────────────────────────

def claude_app_path() -> Optional[str]:
    """Where the Claude desktop app is, or None."""
    try:
        if IS_MAC:
            for p in ('/Applications/Claude.app', os.path.expanduser('~/Applications/Claude.app')):
                if os.path.isdir(p):
                    return p
            r = subprocess.run(['mdfind', f'kMDItemCFBundleIdentifier == "{CLAUDE_BUNDLE}"'],
                               capture_output=True, text=True, timeout=5)
            for line in r.stdout.splitlines():
                if line.endswith('.app') and os.path.isdir(line):
                    return line
        elif IS_WINDOWS:
            local = os.environ.get('LOCALAPPDATA', '')
            for p in (os.path.join(local, 'AnthropicClaude', 'claude.exe'),
                      os.path.join(local, 'Programs', 'Claude', 'Claude.exe'),
                      os.path.join(local, 'Programs', 'claude', 'claude.exe')):
                if os.path.isfile(p):
                    return p
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _claude_open() -> Tuple[bool, str]:
    """Open (or bring forward) the Claude app; without it, a new chat on claude.ai."""
    path = claude_app_path()
    try:
        if IS_MAC and path:
            r = subprocess.run(['open', path], capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                return True, 'Opened Claude'
        elif IS_WINDOWS:
            if path:
                os.startfile(path)
                return True, 'Opened Claude'
            try:
                os.startfile('claude://')            # the app installed some other way
                return True, 'Opened Claude'
            except OSError:
                pass
    except (OSError, subprocess.SubprocessError):
        pass
    webbrowser.open(CLAUDE_WEB)
    return True, 'The Claude app is not installed here — opened claude.ai instead'


def _front_app() -> str:
    """macOS: the bundle id of the app in front; Windows: its program name (claude.exe)."""
    try:
        if IS_MAC:
            from core import mac_appkit as mk
            vp = ctypes.c_void_p
            ws = mk._send(vp)(mk._cls(b'NSWorkspace'), mk._sel(b'sharedWorkspace'))
            app = mk._send(vp)(ws, mk._sel(b'frontmostApplication'))
            ident = mk._send(vp)(app, mk._sel(b'bundleIdentifier')) if app else None
            raw = mk._send(ctypes.c_char_p)(ident, mk._sel(b'UTF8String')) if ident else None
            return raw.decode('utf-8', 'replace') if raw else ''
        if IS_WINDOWS:
            import psutil
            from ctypes import wintypes
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return psutil.Process(pid.value).name().lower()
    except Exception:
        pass
    return ''


def _claude_in_front() -> bool:
    front = _front_app()
    return front == CLAUDE_BUNDLE if IS_MAC else front == 'claude.exe'


def _claude_ask(prompt: str, new_chat: bool, send: bool, where: str,
                should_stop: Optional[Callable[[], bool]] = None) -> Tuple[bool, str]:
    """Ask Claude: the Claude app comes to the front, a new chat is started, the question is
    typed in (Shift+Return between its lines — Return alone would send it) and sent. On
    claude.ai (chosen, or no app installed) a new chat opens with the question filled in."""
    prompt = (prompt or '').lstrip('\n')     # (a line break at the end: you go on writing there)
    app = claude_app_path() is not None or IS_WINDOWS
    if where == 'web' or not app:
        url = CLAUDE_WEB + ('?q=' + urllib.parse.quote(prompt) if prompt else '')
        if not webbrowser.open(url):
            return False, 'Could not open claude.ai'
        return True, 'Opened a new chat on claude.ai' + (' with your question' if prompt else '')
    ok, msg = _claude_open()
    if not ok:
        return ok, msg
    if 'claude.ai' in msg:                               # no app after all: the website opened
        return True, msg
    end = time.monotonic() + 15                          # it may still be starting
    while not _claude_in_front():
        if should_stop and should_stop():
            return False, 'Stopped'
        if time.monotonic() > end:
            return False, 'Claude did not come to the front'
        time.sleep(0.2)
    time.sleep(0.8)                                      # let its window settle
    if new_chat:
        ok, msg = _keys('cmd+n' if IS_MAC else 'ctrl+n')
        if not ok:
            return ok, msg
        time.sleep(1.0)
    if not prompt:
        return True, 'Claude is ready' + (' with a new chat' if new_chat else '')
    for i, line in enumerate(prompt.split('\n')):
        if should_stop and should_stop():
            return False, 'Stopped'
        if i:
            ok, msg = _keys('shift+return')              # a new line in the message
            if not ok:
                return ok, msg
        if line:
            ok, msg = _type_text(line)
            if not ok:
                return ok, msg
    if send:
        time.sleep(0.3)
        ok, msg = _keys('return')
        if not ok:
            return ok, msg
        return True, 'Asked Claude'
    return True, 'Typed your question into Claude (not sent)'


# ── sound, the screen and the system ───────────────────────────────────────

def _volume(action: str, level: int) -> Tuple[bool, str]:
    from core import media
    if action == 'set':
        level = max(0, min(100, int(level)))
        media.set_volume(level)
        return True, f'Volume {level}%'
    vol, muted = media.volume()
    if action == 'mute':
        if not muted:
            media.toggle_mute()
        return True, 'Sound muted'
    if action == 'unmute':
        if muted:
            media.toggle_mute()
        return True, 'Sound on'
    new = max(0, min(100, vol + (10 if action == 'up' else -10)))
    media.set_volume(new)
    return True, f'Volume {new}%'


def _media(action: str) -> Tuple[bool, str]:
    from core import media
    action = action if action in MEDIA_ACTIONS else 'playpause'
    if media.control(action):
        return True, MEDIA_ACTIONS[action]
    return False, ('No music app answered' + (' (media keys need Privacy & Security › '
                                               'Accessibility for ST)' if IS_MAC else ''))


def _speak(text: str) -> Tuple[bool, str]:
    text = (text or '').strip()
    if not text:
        return False, 'Nothing to say'
    if IS_MAC:
        r = subprocess.run(['say', '-f', '-'], input=text, text=True, capture_output=True,
                           timeout=600)
        return r.returncode == 0, 'Said it' if r.returncode == 0 else (r.stderr.strip() or 'Could not speak')
    if IS_WINDOWS:
        script = ('Add-Type -AssemblyName System.Speech; '
                  '(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak($env:ST_SAY)')
        r = subprocess.run(['powershell', '-NoProfile', '-Command', script], capture_output=True,
                           text=True, timeout=600, env=dict(os.environ, ST_SAY=text),
                           creationflags=NO_WINDOW)
        return r.returncode == 0, 'Said it' if r.returncode == 0 else (r.stderr.strip()[:160] or 'Could not speak')
    return False, 'Not supported on this system'


def _dark_mode(mode: str) -> Tuple[bool, str]:
    if IS_MAC:
        value = {'dark': 'true', 'light': 'false'}.get(mode, 'not dark mode')
        r = subprocess.run(['osascript', '-e', 'tell application "System Events" to tell '
                            f'appearance preferences to set dark mode to {value}'],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return False, ('macOS did not allow it — allow ST-SoftwareTool to control "System '
                           'Events" in System Settings › Privacy & Security › Automation')
        return True, {'dark': 'Dark mode on', 'light': 'Light mode on'}.get(mode, 'Switched')
    if IS_WINDOWS:
        import winreg
        path = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                light_now = winreg.QueryValueEx(key, 'AppsUseLightTheme')[0]
            except OSError:
                light_now = 1
            light = {'dark': 0, 'light': 1}.get(mode, 0 if light_now else 1)
            for name in ('AppsUseLightTheme', 'SystemUsesLightTheme'):
                winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, light)
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, 'ImmersiveColorSet',
                                                 0x0002, 2000, None)   # tell every app
        return True, 'Light mode on' if light else 'Dark mode on'
    return False, 'Not supported on this system'


def screenshot_path(folder: str) -> str:
    """Where a screenshot step saves its picture (the folder is made if needed)."""
    folder = os.path.expanduser((folder or '').strip() or '~/Desktop')
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, time.strftime('Screenshot %Y-%m-%d at %H.%M.%S.png'))


def _screenshot_mac(folder: str) -> Tuple[bool, str]:
    path = screenshot_path(folder)
    r = subprocess.run(['screencapture', '-x', path], capture_output=True, timeout=60)
    if r.returncode != 0 or not os.path.exists(path):
        return False, ('macOS did not allow the screenshot — allow ST-SoftwareTool in System '
                       'Settings › Privacy & Security › Screen & System Audio Recording')
    return True, f'Saved {path}'


def _lock() -> Tuple[bool, str]:
    if IS_MAC:
        ok, msg = _keys('ctrl+cmd+q')                   # macOS's own Lock Screen shortcut
        return (True, 'Locked the screen') if ok else (ok, msg)
    if IS_WINDOWS:
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return ok, 'Locked the screen' if ok else 'Windows did not lock the screen'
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
        if t in ('keys', 'type_text'):
            target = (step.get('target') or '').strip()
            if target:
                ok, msg = focus_app(target)
                if not ok:
                    return ok, msg
                time.sleep(0.6)                   # let it come to the front
            if t == 'keys':
                return _keys(step.get('keys', ''))
            return _type_text(step.get('text', ''))
        if t == 'claude_open':
            return _claude_open()
        if t == 'claude_ask':
            return _claude_ask(step.get('prompt', ''), bool(step.get('new_chat', True)),
                               bool(step.get('send', True)), step.get('where', 'app'),
                               should_stop)
        if t == 'volume':
            return _volume(step.get('action', 'set'), int(step.get('level', 50)))
        if t == 'media':
            return _media(step.get('action', 'playpause'))
        if t == 'speak':
            return _speak(step.get('text', ''))
        if t == 'dark_mode':
            return _dark_mode(step.get('mode', 'toggle'))
        if t == 'screenshot' and IS_MAC:
            return _screenshot_mac(step.get('folder', ''))
        if t == 'lock':
            return _lock()
        if t in ('st', 'notify', 'clipboard', 'screenshot'):   # done by ST's window (UI thread)
            if ui is None:
                return False, 'Needs the ST window'
            return ui(step)
        return False, f'Unknown step type: {t}'
    except Exception as exc:
        return False, str(exc)
