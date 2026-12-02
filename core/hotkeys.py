"""System-wide keyboard shortcuts that run automations (Automation tab › "Run with shortcut").

They work while another app is in front and while ST's window is closed (ST running in the
menu bar / tray):
  macOS:   Carbon's RegisterEventHotKey — the classic hot-key service. It needs no
           Accessibility permission (the app only learns that its own shortcut was pressed).
  Windows: RegisterHotKey; WM_HOTKEY arrives in the GUI thread's message queue and is caught
           with a native event filter.
A shortcut another app already owns can't be taken: set() reports it.
Shortcuts are written like the automation steps': "cmd+shift+1", "ctrl+alt+t".
"""
from __future__ import annotations

import ctypes
import itertools
import sys
import weakref
from typing import Dict, Optional

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QObject, Signal

from core import automation as auto

IS_MAC = sys.platform == 'darwin'
IS_WINDOWS = sys.platform == 'win32'

# Carbon modifier bits
_CARBON_MODS = {'cmd': 0x100, 'command': 0x100, 'shift': 0x200, 'alt': 0x800, 'option': 0x800,
                'opt': 0x800, 'ctrl': 0x1000, 'control': 0x1000}
# RegisterHotKey modifier bits (+ MOD_NOREPEAT 0x4000)
_WIN_MODS = {'alt': 0x1, 'ctrl': 0x2, 'control': 0x2, 'shift': 0x4, 'win': 0x8, 'cmd': 0x8,
             'windows': 0x8}


def _fourcc(s: str) -> int:
    return int.from_bytes(s.encode('ascii'), 'big')


class _WinFilter(QAbstractNativeEventFilter):
    """Windows: catches WM_HOTKEY. ONE for the whole app, installed once and never freed —
    Qt keeps calling a native event filter for every message, so it must outlive every
    HotkeyManager; managers sign up in _MANAGERS (weakly) instead."""

    def nativeEventFilter(self, event_type, message):
        try:
            if bytes(event_type) in (b'windows_generic_MSG', b'windows_dispatcher_MSG'):
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0312:                       # WM_HOTKEY
                    num = int(msg.wParam)
                    for manager in list(_MANAGERS):
                        if num in manager._ids:
                            manager._fire(num)
                    return True, 0
        except Exception:
            pass
        return False, 0


_FILTER: Optional[_WinFilter] = None
_MANAGERS: 'weakref.WeakSet' = weakref.WeakSet()
_NUMBERS = itertools.count(1)            # hot-key ids, unique across all managers


def _win_filter_installed() -> None:
    global _FILTER
    if _FILTER is None:
        _FILTER = _WinFilter()
        QCoreApplication.instance().installNativeEventFilter(_FILTER)


class HotkeyManager(QObject):
    """Owns the registered shortcuts; pressed(key) fires with the key given to set()."""
    pressed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ids: Dict[int, str] = {}          # numeric id -> key (automation id)
        self._refs: Dict[int, object] = {}      # numeric id -> Carbon ref (macOS)
        self._installed = False
        self._handler = None                    # keeps the C callback alive
        _MANAGERS.add(self)

    # ── public ────────────────────────────────────────────────────────────────

    def set(self, shortcuts: Dict[str, str]) -> Dict[str, str]:
        """Replace all shortcuts: {key: "cmd+shift+1"}. Returns {key: problem} for the ones
        that couldn't be registered."""
        self.clear()
        problems = {}
        for key, text in shortcuts.items():
            if not text:
                continue
            err = self._register(key, text)
            if err:
                problems[key] = err
        return problems

    def clear(self) -> None:
        for num in list(self._ids):
            self._unregister(num)
        self._ids.clear()
        self._refs.clear()

    # ── platform ──────────────────────────────────────────────────────────────

    def _register(self, key: str, text: str) -> Optional[str]:
        try:
            mods, name = auto.parse_keys(text)
        except ValueError as exc:
            return str(exc)
        if not mods and name not in {f'f{i}' for i in range(1, 13)}:
            return 'Use at least one of cmd / ctrl / option / shift (or a function key)' if IS_MAC \
                else 'Use at least one of Ctrl / Alt / Shift / Win (or a function key)'
        num = next(_NUMBERS)
        if IS_MAC:
            err = self._mac_register(num, mods, name)
        elif IS_WINDOWS:
            err = self._win_register(num, mods, name)
        else:
            err = 'Not supported on this system'
        if err is None:
            self._ids[num] = key
        return err

    def _unregister(self, num: int) -> None:
        try:
            if IS_MAC and num in self._refs:
                _carbon().UnregisterEventHotKey(self._refs.pop(num))
            elif IS_WINDOWS:
                ctypes.windll.user32.UnregisterHotKey(None, num)
        except Exception:
            pass

    def _fire(self, num: int) -> None:
        key = self._ids.get(num)
        if key is not None:
            self.pressed.emit(key)

    # macOS ------------------------------------------------------------------

    def _mac_install(self) -> bool:
        if self._installed:
            return True
        c = _carbon()
        if c is None:
            return False

        def handler(_call_ref, event, _user):
            hk = _EventHotKeyID()
            if c.GetEventParameter(event, _fourcc('----'), _fourcc('hkid'), None,
                                   ctypes.sizeof(hk), None, ctypes.byref(hk)) == 0:
                self._fire(int(hk.id))
            return 0
        self._handler = _HANDLER(handler)
        spec = _EventTypeSpec(_fourcc('keyb'), 5)                # kEventHotKeyPressed
        ref = ctypes.c_void_p()
        if c.InstallEventHandler(c.GetApplicationEventTarget(), self._handler, 1,
                                 ctypes.byref(spec), None, ctypes.byref(ref)) != 0:
            return False
        self._installed = True
        return True

    def _mac_register(self, num: int, mods, name: str) -> Optional[str]:
        if not self._mac_install():
            return 'macOS did not allow keyboard shortcuts'
        code = auto._MAC_KEYS.get(name)
        if code is None:
            return f'Unknown key "{name}"'
        flags = 0
        for m in mods:
            flags |= _CARBON_MODS[m]
        c = _carbon()
        ref = ctypes.c_void_p()
        status = c.RegisterEventHotKey(code, flags, _EventHotKeyID(_fourcc('STsw'), num),
                                       c.GetApplicationEventTarget(), 0, ctypes.byref(ref))
        if status != 0:
            return 'Another app already uses this shortcut' if status == -9878 else \
                f'macOS refused this shortcut ({status})'
        self._refs[num] = ref
        return None

    # Windows ----------------------------------------------------------------

    def _win_register(self, num: int, mods, name: str) -> Optional[str]:
        _win_filter_installed()
        vk = auto.win_vk(name)
        if vk is None:
            return f'Unknown key "{name}"'
        flags = 0x4000                                           # MOD_NOREPEAT
        for m in mods:
            flags |= _WIN_MODS[m]
        if not ctypes.windll.user32.RegisterHotKey(None, num, flags, vk):
            return 'Another app already uses this shortcut'
        return None


# ── Carbon (macOS) ────────────────────────────────────────────────────────────

class _EventHotKeyID(ctypes.Structure):
    _fields_ = [('signature', ctypes.c_uint32), ('id', ctypes.c_uint32)]


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [('eventClass', ctypes.c_uint32), ('eventKind', ctypes.c_uint32)]


_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
_CARBON = None


def _carbon():
    global _CARBON
    if _CARBON is None and IS_MAC:
        try:
            c = ctypes.cdll.LoadLibrary('/System/Library/Frameworks/Carbon.framework/Carbon')
            vp = ctypes.c_void_p
            c.GetApplicationEventTarget.restype = vp
            c.InstallEventHandler.argtypes = [vp, _HANDLER, ctypes.c_ulong,
                                              ctypes.POINTER(_EventTypeSpec), vp, ctypes.POINTER(vp)]
            c.InstallEventHandler.restype = ctypes.c_int32
            c.RegisterEventHotKey.argtypes = [ctypes.c_uint32, ctypes.c_uint32, _EventHotKeyID, vp,
                                              ctypes.c_uint32, ctypes.POINTER(vp)]
            c.RegisterEventHotKey.restype = ctypes.c_int32
            c.UnregisterEventHotKey.argtypes = [vp]
            c.UnregisterEventHotKey.restype = ctypes.c_int32
            c.GetEventParameter.argtypes = [vp, ctypes.c_uint32, ctypes.c_uint32, vp, ctypes.c_ulong,
                                            vp, ctypes.POINTER(_EventHotKeyID)]
            c.GetEventParameter.restype = ctypes.c_int32
            _CARBON = c
        except OSError:
            _CARBON = None
    return _CARBON
