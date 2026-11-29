"""macOS CPU / GPU temperatures from the Apple Silicon thermal sensors (ctypes, no root).

The sensors are read through IOKit's HID event system, the same way menu-bar monitors
like Stats do it: every temperature sensor is a HID service on usage page 0xff00, usage 5,
and its current value comes from a temperature event. Intel Macs don't list their
sensors there, so read() returns None for them.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import sys
import threading
from typing import Dict, List, Optional, Tuple

IS_MAC = sys.platform == 'darwin'

_UTF8 = 0x08000100           # kCFStringEncodingUTF8
_SINT32 = 3                  # kCFNumberSInt32Type
_TEMPERATURE = 15            # kIOHIDEventTypeTemperature
_FIELD = _TEMPERATURE << 16  # IOHIDEventFieldBase(kIOHIDEventTypeTemperature)

_lock = threading.Lock()
_state: Optional[Tuple] = None     # (iokit, cf, [(name, service)]) once set up
_failed = False


def _setup():
    vp = ctypes.c_void_p
    iokit = ctypes.cdll.LoadLibrary(ctypes.util.find_library('IOKit'))
    cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreFoundation'))

    cf.CFStringCreateWithCString.restype = vp
    cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFNumberCreate.restype = vp
    cf.CFNumberCreate.argtypes = [vp, ctypes.c_long, vp]
    cf.CFDictionaryCreate.restype = vp
    cf.CFDictionaryCreate.argtypes = [vp, vp, vp, ctypes.c_long, vp, vp]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [vp]
    cf.CFArrayGetValueAtIndex.restype = vp
    cf.CFArrayGetValueAtIndex.argtypes = [vp, ctypes.c_long]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFStringGetCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFRetain.restype = vp
    cf.CFRetain.argtypes = [vp]
    cf.CFRelease.argtypes = [vp]

    iokit.IOHIDEventSystemClientCreate.restype = vp
    iokit.IOHIDEventSystemClientCreate.argtypes = [vp]
    iokit.IOHIDEventSystemClientSetMatching.argtypes = [vp, vp]
    iokit.IOHIDEventSystemClientCopyServices.restype = vp
    iokit.IOHIDEventSystemClientCopyServices.argtypes = [vp]
    iokit.IOHIDServiceClientCopyProperty.restype = vp
    iokit.IOHIDServiceClientCopyProperty.argtypes = [vp, vp]
    iokit.IOHIDServiceClientCopyEvent.restype = vp
    iokit.IOHIDServiceClientCopyEvent.argtypes = [vp, ctypes.c_int64, ctypes.c_int32,
                                                  ctypes.c_int64]
    iokit.IOHIDEventGetFloatValue.restype = ctypes.c_double
    iokit.IOHIDEventGetFloatValue.argtypes = [vp, ctypes.c_int32]

    def cfstr(text: str):
        return cf.CFStringCreateWithCString(None, text.encode(), _UTF8)

    def cfnum(value: int):
        v = ctypes.c_int32(value)
        return cf.CFNumberCreate(None, _SINT32, ctypes.byref(v))

    keys = (vp * 2)(cfstr('PrimaryUsagePage'), cfstr('PrimaryUsage'))
    vals = (vp * 2)(cfnum(0xff00), cfnum(5))
    matching = cf.CFDictionaryCreate(
        None, keys, vals, 2,
        ctypes.addressof(vp.in_dll(cf, 'kCFTypeDictionaryKeyCallBacks')),
        ctypes.addressof(vp.in_dll(cf, 'kCFTypeDictionaryValueCallBacks')))

    client = iokit.IOHIDEventSystemClientCreate(None)   # kept for the life of the app
    if not client:
        raise OSError('no HID event system')
    iokit.IOHIDEventSystemClientSetMatching(client, matching)
    services = iokit.IOHIDEventSystemClientCopyServices(client)

    product = cfstr('Product')
    buf = ctypes.create_string_buffer(256)
    sensors: List[Tuple[str, int]] = []
    for i in range(cf.CFArrayGetCount(services) if services else 0):
        service = cf.CFArrayGetValueAtIndex(services, i)
        name_ref = iokit.IOHIDServiceClientCopyProperty(service, product)
        if not name_ref:
            continue
        ok = cf.CFStringGetCString(name_ref, buf, len(buf), _UTF8)
        cf.CFRelease(name_ref)
        if ok:
            sensors.append((buf.value.decode('utf-8', 'replace'), cf.CFRetain(service)))
    if services:
        cf.CFRelease(services)
    return iokit, cf, sensors


def _kind(name: str) -> Optional[str]:
    """Which part a sensor measures: 'cpu', 'gpu' or None (battery, SSD, charger, ...)."""
    n = name.lower()
    if 'gpu' in n:
        return 'gpu'
    # Die sensors ("PMU tdie3") and the CPU clusters ("pACC MTR Temp Sensor2")
    if 'tdie' in n or 'acc mtr' in n or 'soc mtr' in n:
        return 'cpu'
    return None


def read() -> Dict[str, Optional[float]]:
    """{'cpu': hottest CPU sensor in °C, 'gpu': hottest GPU sensor}; None when unknown."""
    global _state, _failed
    out: Dict[str, Optional[float]] = {'cpu': None, 'gpu': None}
    if not IS_MAC or _failed:
        return out
    with _lock:
        try:
            if _state is None:
                _state = _setup()
            iokit, cf, sensors = _state
            for name, service in sensors:
                kind = _kind(name)
                if kind is None:
                    continue
                event = iokit.IOHIDServiceClientCopyEvent(service, _TEMPERATURE, 0, 0)
                if not event:
                    continue
                value = iokit.IOHIDEventGetFloatValue(event, _FIELD)
                cf.CFRelease(event)
                if 0.0 < value < 150.0 and (out[kind] is None or value > out[kind]):
                    out[kind] = round(value, 1)
        except Exception:
            _failed = True
    return out
