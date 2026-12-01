"""Small secrets (the Claude API key) kept on this computer only.

macOS: the login Keychain (service "ST-SoftwareTool"). Windows: encrypted with DPAPI for this
Windows user and stored in the settings file — useless anywhere else. Elsewhere: in the
settings file (obfuscated only).
"""
from __future__ import annotations

import base64
import ctypes
import subprocess
import sys

SERVICE = 'ST-SoftwareTool'
IS_MAC = sys.platform == 'darwin'
IS_WINDOWS = sys.platform == 'win32'


def _settings_key(name: str) -> str:
    return f'secret_{name}'


# ── Windows DPAPI ─────────────────────────────────────────────────────────────

if IS_WINDOWS:
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]

    def _blob(data: bytes) -> _BLOB:
        buf = ctypes.create_string_buffer(data, len(data))
        return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    def _dpapi(data: bytes, protect: bool) -> bytes:
        crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
        src, out = _blob(data), _BLOB()
        fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        if protect:
            ok = fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out))
        else:
            ok = fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out))
        if not ok:
            raise OSError('DPAPI failed')
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            kernel32.LocalFree(out.pbData)


def get_secret(name: str, settings: dict) -> str:
    if IS_MAC:
        try:
            r = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', SERVICE,
                                '-a', name, '-w'], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return r.stdout.rstrip('\n')
        except (OSError, subprocess.SubprocessError):
            pass
        return ''
    raw = settings.get(_settings_key(name)) or ''
    if not raw:
        return ''
    try:
        data = base64.b64decode(raw)
        return (_dpapi(data, False) if IS_WINDOWS else data).decode('utf-8')
    except Exception:
        return ''


def set_secret(name: str, value: str, settings: dict) -> bool:
    if IS_MAC:
        try:
            r = subprocess.run(['/usr/bin/security', 'add-generic-password', '-U', '-s', SERVICE,
                                '-a', name, '-w', value], capture_output=True, timeout=10)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    data = value.encode('utf-8')
    try:
        stored = _dpapi(data, True) if IS_WINDOWS else data
    except Exception:
        return False
    settings[_settings_key(name)] = base64.b64encode(stored).decode('ascii')
    return True


def delete_secret(name: str, settings: dict) -> None:
    if IS_MAC:
        try:
            subprocess.run(['/usr/bin/security', 'delete-generic-password', '-s', SERVICE,
                            '-a', name], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    settings.pop(_settings_key(name), None)
