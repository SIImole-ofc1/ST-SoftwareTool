"""Small bridges to macOS AppKit through the Objective-C runtime (ctypes, no PyObjC).

Used for things Qt can't do on its own: hiding the Dock icon while the app runs in the
menu bar, putting the desktop widget at desktop level, and the native frosted-glass blur
behind the macOS Glass theme and the widget. Every function is a no-op that
returns None/False when not on macOS or when the call fails.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import sys
from typing import Optional

IS_MAC = sys.platform == 'darwin'

# NSApplicationActivationPolicy
REGULAR   = 0   # normal app: Dock icon, app menu
ACCESSORY = 1   # menu-bar app: no Dock icon, windows still allowed

_objc = None


def _runtime():
    global _objc
    if _objc is None:
        lib = ctypes.cdll.LoadLibrary(ctypes.util.find_library('objc'))
        lib.objc_getClass.restype = ctypes.c_void_p
        lib.objc_getClass.argtypes = [ctypes.c_char_p]
        lib.sel_registerName.restype = ctypes.c_void_p
        lib.sel_registerName.argtypes = [ctypes.c_char_p]
        _objc = lib
    return _objc


def _send(restype, *argtypes):
    """objc_msgSend with an exact prototype (required on Apple Silicon)."""
    address = ctypes.cast(_runtime().objc_msgSend, ctypes.c_void_p).value
    return ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(address)


def _sel(name: bytes):
    return _runtime().sel_registerName(name)


def _ns_app():
    return _send(ctypes.c_void_p)(_runtime().objc_getClass(b'NSApplication'),
                                  _sel(b'sharedApplication'))


def set_activation_policy(policy: int) -> bool:
    """REGULAR shows the Dock icon, ACCESSORY hides it (the app keeps running)."""
    if not IS_MAC:
        return False
    try:
        return bool(_send(ctypes.c_bool, ctypes.c_long)(_ns_app(), _sel(b'setActivationPolicy:'),
                                                        policy))
    except Exception:
        return False


def activation_policy() -> Optional[int]:
    if not IS_MAC:
        return None
    try:
        return int(_send(ctypes.c_long)(_ns_app(), _sel(b'activationPolicy')))
    except Exception:
        return None


def activate_app() -> None:
    """Bring this app to the front (needed after switching back from ACCESSORY)."""
    if not IS_MAC:
        return
    try:
        _send(None, ctypes.c_bool)(_ns_app(), _sel(b'activateIgnoringOtherApps:'), True)
    except Exception:
        pass


def deactivate_app() -> None:
    """Step back so the app that was in front before is in front again (menu-bar panel
    closed while ST has no window open)."""
    if not IS_MAC:
        return
    try:
        _send(None)(_ns_app(), _sel(b'deactivate'))
    except Exception:
        pass


def _nsstring(text: str):
    return _send(ctypes.c_void_p, ctypes.c_char_p)(_runtime().objc_getClass(b'NSString'),
                                                   _sel(b'stringWithUTF8String:'),
                                                   text.encode('utf-8'))


def set_file_icon(path: str, image_path: Optional[str]) -> bool:
    """Set the icon Finder, Launchpad and the Dock show for a file or app bundle (what
    "Get Info › paste icon" does). image_path=None removes the custom icon again."""
    if not IS_MAC:
        return False
    try:
        workspace = _send(ctypes.c_void_p)(_runtime().objc_getClass(b'NSWorkspace'),
                                           _sel(b'sharedWorkspace'))
        image = None
        if image_path:
            image = _send(ctypes.c_void_p)(_runtime().objc_getClass(b'NSImage'), _sel(b'alloc'))
            image = _send(ctypes.c_void_p, ctypes.c_void_p)(image, _sel(b'initWithContentsOfFile:'),
                                                            _nsstring(image_path))
            if not image:
                return False
        ok = _send(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(
            workspace, _sel(b'setIcon:forFile:options:'), image, _nsstring(path), 0)
        if image:
            _send(None)(image, _sel(b'release'))
        return bool(ok)
    except Exception:
        return False


def desktop_icon_level() -> int:
    """The window level of Finder's desktop icons."""
    try:
        cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreGraphics'))
        cg.CGWindowLevelForKey.restype = ctypes.c_int32
        cg.CGWindowLevelForKey.argtypes = [ctypes.c_int32]
        return int(cg.CGWindowLevelForKey(18))         # kCGDesktopIconWindowLevelKey
    except (OSError, TypeError, AttributeError):
        return -2147483603                              # its documented value


def pin_to_desktop(win_id: int) -> Optional[int]:
    """Put a window (Qt winId = its NSView) at desktop level: just above the desktop icons,
    below every window, on all Spaces, outside Mission Control and window cycling.
    Returns the window level now in effect."""
    if not IS_MAC:
        return None
    try:
        window = _send(ctypes.c_void_p)(ctypes.c_void_p(int(win_id)), _sel(b'window'))
        if not window:
            return None
        _send(None, ctypes.c_long)(window, _sel(b'setLevel:'), desktop_icon_level() + 1)
        # CanJoinAllSpaces | Stationary | IgnoresCycle
        _send(None, ctypes.c_ulong)(window, _sel(b'setCollectionBehavior:'), 1 | 16 | 64)
        return int(_send(ctypes.c_long)(window, _sel(b'level')))
    except Exception:
        return None


NOTIFICATION_LEVEL = 25   # NSStatusWindowLevel: above every app window and the Dock


def float_as_notification(win_id: int) -> Optional[int]:
    """Show a window (Qt winId = its NSView) the way macOS shows notification banners: above
    every app's windows, on whichever Space is active (full-screen apps too), not in
    Mission Control or window cycling, and still showing while ST is hidden or in the
    background. Returns the window level now in effect."""
    if not IS_MAC:
        return None
    try:
        window = _send(ctypes.c_void_p)(ctypes.c_void_p(int(win_id)), _sel(b'window'))
        if not window:
            return None
        _send(None, ctypes.c_long)(window, _sel(b'setLevel:'), NOTIFICATION_LEVEL)
        # CanJoinAllSpaces | Stationary | IgnoresCycle | FullScreenAuxiliary
        _send(None, ctypes.c_ulong)(window, _sel(b'setCollectionBehavior:'), 1 | 16 | 64 | 256)
        _send(None, ctypes.c_bool)(window, _sel(b'setCanHide:'), False)
        _send(None, ctypes.c_bool)(window, _sel(b'setHidesOnDeactivate:'), False)
        return int(_send(ctypes.c_long)(window, _sel(b'level')))
    except Exception:
        return None


POPUP_LEVEL = 101   # NSPopUpMenuWindowLevel: like the menus of other menu-bar icons


def show_menu_bar_panel(win_id: int) -> bool:
    """Show a panel (a Qt.Tool window; winId = its NSView) the way menu-bar apps show theirs:
    on the Space the user is on — also over an app in full screen — above every window, with
    the keyboard focus, but WITHOUT making ST the active app. Activating ST made macOS switch
    to ST's own Space (the desktop) and so threw the user out of a full-screen app.
    False if the window isn't a panel this can be done with (then nothing is changed)."""
    if not IS_MAC:
        return False
    try:
        vp = ctypes.c_void_p
        window = _send(vp)(vp(int(win_id)), _sel(b'window'))
        if not window or not _send(ctypes.c_bool, vp)(window, _sel(b'isKindOfClass:'),
                                                      _cls(b'NSPanel')):
            return False
        mask = _send(ctypes.c_ulong)(window, _sel(b'styleMask'))
        # NSWindowStyleMaskNonactivatingPanel: it can take the focus without activating ST
        _send(None, ctypes.c_ulong)(window, _sel(b'setStyleMask:'), mask | (1 << 7))
        # CanJoinAllSpaces | Transient | IgnoresCycle | FullScreenAuxiliary
        _send(None, ctypes.c_ulong)(window, _sel(b'setCollectionBehavior:'), 1 | 8 | 64 | 256)
        _send(None, ctypes.c_long)(window, _sel(b'setLevel:'), POPUP_LEVEL)
        _send(None, ctypes.c_bool)(window, _sel(b'setHidesOnDeactivate:'), False)
        _send(None, vp)(window, _sel(b'makeKeyAndOrderFront:'), None)
        return True
    except Exception as exc:
        print(f'[menu bar] panel not shown natively: {exc}', file=sys.stderr)
        return False


def pressed_mouse_buttons() -> int:
    """The mouse buttons held down right now, anywhere on screen (bit 0: left, 1: right)."""
    if not IS_MAC:
        return 0
    try:
        return int(_send(ctypes.c_ulong)(_cls(b'NSEvent'), _sel(b'pressedMouseButtons')))
    except Exception:
        return 0


def frontmost_app_pid() -> Optional[int]:
    """Process id of the app in front (the one whose menus are in the menu bar)."""
    if not IS_MAC:
        return None
    try:
        ws = _send(ctypes.c_void_p)(_cls(b'NSWorkspace'), _sel(b'sharedWorkspace'))
        app = _send(ctypes.c_void_p)(ws, _sel(b'frontmostApplication'))
        return int(_send(ctypes.c_int)(app, _sel(b'processIdentifier'))) if app else None
    except Exception:
        return None


def activate_pid(pid: int) -> bool:
    """Bring the app with this process id to the front again."""
    if not IS_MAC:
        return False
    try:
        app = _send(ctypes.c_void_p, ctypes.c_int)(
            _cls(b'NSRunningApplication'), _sel(b'runningApplicationWithProcessIdentifier:'), pid)
        return bool(app) and bool(_send(ctypes.c_bool, ctypes.c_ulong)(
            app, _sel(b'activateWithOptions:'), 2))       # NSApplicationActivateIgnoringOtherApps
    except Exception:
        return False


def window_state(win_id: int) -> dict:
    """For checks: where a window is (key, on the active Space, level) and whether ST is the
    active app."""
    out = {}
    if not IS_MAC:
        return out
    try:
        vp = ctypes.c_void_p
        window = _send(vp)(vp(int(win_id)), _sel(b'window'))
        out['key'] = bool(_send(ctypes.c_bool)(window, _sel(b'isKeyWindow')))
        out['visible'] = bool(_send(ctypes.c_bool)(window, _sel(b'isVisible')))
        out['on_active_space'] = bool(_send(ctypes.c_bool)(window, _sel(b'isOnActiveSpace')))
        out['level'] = int(_send(ctypes.c_long)(window, _sel(b'level')))
        out['app_active'] = bool(_send(ctypes.c_bool)(_ns_app(), _sel(b'isActive')))
    except Exception as exc:
        out['error'] = str(exc)
    return out


# ── frosted glass (NSVisualEffectView) ───────────────────────────────────────

class _NSRect(ctypes.Structure):
    _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double),
                ('w', ctypes.c_double), ('h', ctypes.c_double)]


class _NSSize(ctypes.Structure):
    _fields_ = [('w', ctypes.c_double), ('h', ctypes.c_double)]


class _NSEdgeInsets(ctypes.Structure):
    _fields_ = [('top', ctypes.c_double), ('left', ctypes.c_double),
                ('bottom', ctypes.c_double), ('right', ctypes.c_double)]


def _bounds(view) -> _NSRect:
    """[view bounds]. Intel Macs return a 32-byte struct through objc_msgSend_stret."""
    import platform
    name = 'objc_msgSend_stret' if platform.machine() == 'x86_64' else 'objc_msgSend'
    address = ctypes.cast(getattr(_runtime(), name), ctypes.c_void_p).value
    fn = ctypes.CFUNCTYPE(_NSRect, ctypes.c_void_p, ctypes.c_void_p)(address)
    return fn(view, _sel(b'bounds'))


def _cls(name: bytes):
    return _runtime().objc_getClass(name)


def blur_supported() -> bool:
    if not IS_MAC:
        return False
    try:
        return bool(_cls(b'NSVisualEffectView'))
    except Exception:
        return False


_accent_cache = (-1e9, None)


def accent_color() -> Optional[str]:
    """The accent colour chosen in System Settings › Appearance, as '#rrggbb'. Widgets ask on
    every repaint, so the answer is kept for a few seconds."""
    global _accent_cache
    if not IS_MAC:
        return None
    import time
    when, value = _accent_cache
    if time.monotonic() - when < 5:
        return value
    value = _ask_accent_color()
    _accent_cache = (time.monotonic(), value)
    return value


def _ask_accent_color() -> Optional[str]:
    try:
        color = _send(ctypes.c_void_p)(_cls(b'NSColor'), _sel(b'controlAccentColor'))
        srgb = _send(ctypes.c_void_p)(_cls(b'NSColorSpace'), _sel(b'sRGBColorSpace'))
        color = _send(ctypes.c_void_p, ctypes.c_void_p)(color, _sel(b'colorUsingColorSpace:'), srgb)
        if not color:
            return None
        parts = [_send(ctypes.c_double)(color, _sel(name))
                 for name in (b'redComponent', b'greenComponent', b'blueComponent')]
        return '#' + ''.join(f'{max(0, min(255, round(c * 255))):02x}' for c in parts)
    except Exception:
        return None


class LightLayer:
    """A Core Animation layer over part of a Qt window that shows a small image, scaled up and
    blended by the graphics chip: the Terminal's light rays (ui/light_rays.py), animated
    without repainting the terminal (a full Qt repaint of a Retina window costs ~8 ms a frame).
    Layers take no mouse events, so clicks, selection and scrolling still reach Qt below."""

    _PREMULTIPLIED_FIRST = 2          # kCGImageAlphaPremultipliedFirst
    _BYTE_ORDER_32_LITTLE = 2 << 12   # kCGBitmapByteOrder32Little: QImage ARGB32 in memory

    def __init__(self):
        self._layer = None
        self._host = None
        self._failed = False
        self._cg = self._cf = self._cs = None
        self._frame = None

    @property
    def attached(self) -> bool:
        return self._layer is not None

    def attach(self, win_id: int) -> bool:
        """Add the layer to the window's content (the QNSView of a top-level window)."""
        if self._layer is not None:
            return True
        if self._failed or not IS_MAC:
            return False
        try:
            vp = ctypes.c_void_p
            cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreGraphics'))
            cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreFoundation'))
            cf.CFDataCreate.restype = vp
            cf.CFDataCreate.argtypes = [vp, ctypes.c_char_p, ctypes.c_long]
            cf.CFRelease.argtypes = [vp]
            cg.CGDataProviderCreateWithCFData.restype = vp
            cg.CGDataProviderCreateWithCFData.argtypes = [vp]
            cg.CGDataProviderRelease.argtypes = [vp]
            cg.CGColorSpaceCreateWithName.restype = vp
            cg.CGColorSpaceCreateWithName.argtypes = [vp]
            cg.CGImageCreate.restype = vp
            cg.CGImageCreate.argtypes = [ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t,
                                         ctypes.c_size_t, ctypes.c_size_t, vp, ctypes.c_uint32,
                                         vp, vp, ctypes.c_bool, ctypes.c_int32]
            cg.CGImageRelease.argtypes = [vp]
            srgb = vp.in_dll(cg, 'kCGColorSpaceSRGB')
            self._cs = cg.CGColorSpaceCreateWithName(srgb)
            self._cg, self._cf = cg, cf

            view = vp(int(win_id))
            _send(None, ctypes.c_bool)(view, _sel(b'setWantsLayer:'), True)
            host = _send(vp)(view, _sel(b'layer'))
            if not host:
                raise OSError('the window has no layer')
            layer = _send(vp)(_cls(b'CALayer'), _sel(b'layer'))
            layer = _send(vp)(layer, _sel(b'retain'))
            _send(None, ctypes.c_double)(layer, _sel(b'setZPosition:'), 1000.0)   # above Qt
            _send(None, vp)(layer, _sel(b'setContentsGravity:'), _nsstring('resize'))
            self._begin()
            _send(None, ctypes.c_bool)(layer, _sel(b'setHidden:'), True)
            _send(None, vp)(host, _sel(b'addSublayer:'), layer)
            # Qt's view counts from the top (a flipped layer), which would draw the picture
            # upside down — the light rising from the bottom. Flipping this layer as well
            # cancels that out (checked: contentsAreFlipped turns False).
            if _send(ctypes.c_bool)(layer, _sel(b'contentsAreFlipped')):
                _send(None, ctypes.c_bool)(layer, _sel(b'setGeometryFlipped:'), True)
            self._commit()
            self._layer, self._host = layer, host
            return True
        except Exception as exc:
            self._failed = True
            print(f'[rays] native layer unavailable: {exc}', file=sys.stderr)
            return False

    def _begin(self):
        tx = _cls(b'CATransaction')
        _send(None)(tx, _sel(b'begin'))
        _send(None, ctypes.c_bool)(tx, _sel(b'setDisableActions:'), True)   # no fades / slides

    def _commit(self):
        _send(None)(_cls(b'CATransaction'), _sel(b'commit'))

    def set_frame(self, x: float, y: float, w: float, h: float) -> None:
        """Where it covers, in the window's (Qt, top-left) coordinates, in points."""
        if self._layer is None or (x, y, w, h) == self._frame:
            return
        self._frame = (x, y, w, h)
        flipped = bool(_send(ctypes.c_bool)(self._host, _sel(b'isGeometryFlipped')))
        if not flipped:                                   # Cocoa layers count y from the bottom
            y = _bounds(self._host).h - y - h
        self._begin()
        _send(None, _NSRect)(self._layer, _sel(b'setFrame:'), _NSRect(x, y, w, h))
        self._commit()

    def set_image(self, image, fade: float = 0.0) -> None:
        """A QImage in Format_ARGB32_Premultiplied (small: the layer scales it up). fade: the
        graphics chip cross-fades from the previous image over this many seconds, so a few
        new images a second still look like smooth motion."""
        if self._layer is None:
            return
        w, h, bpl = image.width(), image.height(), image.bytesPerLine()
        raw = bytes(image.constBits())[:bpl * h]
        data = self._cf.CFDataCreate(None, raw, len(raw))
        provider = self._cg.CGDataProviderCreateWithCFData(data)
        cgimage = self._cg.CGImageCreate(w, h, 8, 32, bpl, self._cs,
                                         self._PREMULTIPLIED_FIRST | self._BYTE_ORDER_32_LITTLE,
                                         provider, None, True, 0)
        if fade > 0:
            tx = _cls(b'CATransaction')
            _send(None)(tx, _sel(b'begin'))
            _send(None, ctypes.c_double)(tx, _sel(b'setAnimationDuration:'), float(fade))
            linear = _send(ctypes.c_void_p, ctypes.c_void_p)(
                _cls(b'CAMediaTimingFunction'), _sel(b'functionWithName:'), _nsstring('linear'))
            _send(None, ctypes.c_void_p)(tx, _sel(b'setAnimationTimingFunction:'), linear)
        else:
            self._begin()
        _send(None, ctypes.c_void_p)(self._layer, _sel(b'setContents:'), cgimage)
        self._commit()
        self._cg.CGImageRelease(cgimage)
        self._cg.CGDataProviderRelease(provider)
        self._cf.CFRelease(data)

    def set_look(self, opacity: float, additive: bool) -> None:
        """How strongly it shows, and whether it adds light (plus) or lays on ink (normal)."""
        if self._layer is None:
            return
        self._begin()
        _send(None, ctypes.c_float)(self._layer, _sel(b'setOpacity:'), float(opacity))
        _send(None, ctypes.c_void_p)(self._layer, _sel(b'setCompositingFilter:'),
                                     _nsstring('plusL') if additive else None)
        self._commit()

    def set_visible(self, visible: bool) -> None:
        if self._layer is None:
            return
        self._begin()
        _send(None, ctypes.c_bool)(self._layer, _sel(b'setHidden:'), not visible)
        self._commit()

    def state(self) -> dict:
        """For checks: attached, shown, frame, whether it has an image and its opacity."""
        if self._layer is None:
            return {'attached': False}
        sup = _send(ctypes.c_void_p)(self._layer, _sel(b'superlayer'))
        return {'attached': bool(sup),
                'hidden': bool(_send(ctypes.c_bool)(self._layer, _sel(b'isHidden'))),
                'frame': tuple(round(v, 1) for v in (lambda r: (r.x, r.y, r.w, r.h))(
                    _bounds_of(self._layer, b'frame'))),
                'has_image': bool(_send(ctypes.c_void_p)(self._layer, _sel(b'contents'))),
                'opacity': round(float(_send(ctypes.c_float)(self._layer, _sel(b'opacity'))), 2),
                'host_flipped': bool(_send(ctypes.c_bool)(self._host, _sel(b'isGeometryFlipped'))),
                'upright': not bool(_send(ctypes.c_bool)(self._layer, _sel(b'contentsAreFlipped')))}

    def detach(self) -> None:
        if self._layer is None:
            return
        try:
            self._begin()
            _send(None)(self._layer, _sel(b'removeFromSuperlayer'))
            self._commit()
            _send(None)(self._layer, _sel(b'release'))
        except Exception:
            pass
        self._layer = self._host = None
        self._frame = None


def _bounds_of(obj, selector: bytes) -> _NSRect:
    """A CGRect-returning getter ([layer frame], [view bounds] …), Intel-safe."""
    import platform
    name = 'objc_msgSend_stret' if platform.machine() == 'x86_64' else 'objc_msgSend'
    address = ctypes.cast(getattr(_runtime(), name), ctypes.c_void_p).value
    fn = ctypes.CFUNCTYPE(_NSRect, ctypes.c_void_p, ctypes.c_void_p)(address)
    return fn(obj, _sel(selector))


class BlurBackdrop:
    """Native frosted glass behind a top-level Qt window — the blur macOS uses for sidebars,
    Control Center and widgets. Qt paints on top of it, so the window must be translucent
    (Qt.WA_TranslucentBackground) and paint only see-through colours where the blur should show.

    mask_png: optional PNG (e.g. a rounded rectangle) that limits the blur to its opaque
    pixels; cap_inset is the corner size in points that stays unstretched (a 9-slice image).
    """

    _UNDER_WINDOW  = 21        # NSVisualEffectMaterialUnderWindowBackground
    _HUD           = 13        # NSVisualEffectMaterialHUDWindow
    _BEHIND_WINDOW = 0         # NSVisualEffectBlendingModeBehindWindow
    _ACTIVE        = 1         # stay frosted while the app is in the background
    _SIZABLE       = 2 | 16    # NSViewWidthSizable | NSViewHeightSizable
    _BELOW         = -1        # NSWindowBelow

    def __init__(self, material: str = 'window', mask_png: Optional[bytes] = None,
                 mask_scale: float = 2.0, cap_inset: float = 0.0):
        self._material = self._HUD if material == 'hud' else self._UNDER_WINDOW
        self._mask_png, self._mask_scale, self._cap = mask_png, mask_scale, cap_inset
        self._view = None
        self._window = None
        self._failed = False

    @property
    def attached(self) -> bool:
        return self._view is not None

    def attach(self, win_id: int) -> bool:
        """Put the blur view behind the window's content. Needs the native window to exist
        (call after show). Safe to call again; it attaches once."""
        if self._view is not None:
            return True
        if self._failed or not blur_supported():
            return False
        try:
            window = _send(ctypes.c_void_p)(ctypes.c_void_p(int(win_id)), _sel(b'window'))
            if not window:
                return False
            content = _send(ctypes.c_void_p)(window, _sel(b'contentView'))
            frame = _send(ctypes.c_void_p)(content, _sel(b'superview'))
            view = _send(ctypes.c_void_p)(_cls(b'NSVisualEffectView'), _sel(b'alloc'))
            view = _send(ctypes.c_void_p, _NSRect)(view, _sel(b'initWithFrame:'), _bounds(frame))
            _send(None, ctypes.c_ulong)(view, _sel(b'setAutoresizingMask:'), self._SIZABLE)
            _send(None, ctypes.c_long)(view, _sel(b'setBlendingMode:'), self._BEHIND_WINDOW)
            _send(None, ctypes.c_long)(view, _sel(b'setMaterial:'), self._material)
            _send(None, ctypes.c_long)(view, _sel(b'setState:'), self._ACTIVE)
            if self._mask_png:
                image = self._mask_image()
                if image:
                    _send(None, ctypes.c_void_p)(view, _sel(b'setMaskImage:'), image)
            _send(None, ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p)(
                frame, _sel(b'addSubview:positioned:relativeTo:'), view, self._BELOW, content)
            _send(None, ctypes.c_bool)(window, _sel(b'setOpaque:'), False)
            _send(None, ctypes.c_void_p)(window, _sel(b'setBackgroundColor:'),
                                         _send(ctypes.c_void_p)(_cls(b'NSColor'), _sel(b'clearColor')))
            self._view, self._window = view, window
            return True
        except Exception as exc:
            self._failed = True
            print(f'[glass] native blur unavailable: {exc}', file=sys.stderr)
            return False

    def _mask_image(self):
        data = ctypes.create_string_buffer(self._mask_png, len(self._mask_png))
        nsdata = _send(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(
            _cls(b'NSData'), _sel(b'dataWithBytes:length:'), data, len(self._mask_png))
        image = _send(ctypes.c_void_p)(_cls(b'NSImage'), _sel(b'alloc'))
        image = _send(ctypes.c_void_p, ctypes.c_void_p)(image, _sel(b'initWithData:'), nsdata)
        if not image:
            return None
        # Point size = pixel size / scale, so a 2x PNG stays sharp on Retina screens.
        rep = _send(ctypes.c_void_p)(image, _sel(b'representations'))
        first = _send(ctypes.c_void_p)(rep, _sel(b'firstObject'))
        px_w = _send(ctypes.c_long)(first, _sel(b'pixelsWide'))
        px_h = _send(ctypes.c_long)(first, _sel(b'pixelsHigh'))
        _send(None, _NSSize)(image, _sel(b'setSize:'),
                             _NSSize(px_w / self._mask_scale, px_h / self._mask_scale))
        c = self._cap
        _send(None, _NSEdgeInsets)(image, _sel(b'setCapInsets:'), _NSEdgeInsets(c, c, c, c))
        _send(None, ctypes.c_long)(image, _sel(b'setResizingMode:'), 1)   # stretch the middle
        return image

    def update(self, visible: bool, alpha: float = 1.0, dark: Optional[bool] = None,
               transparent_titlebar: Optional[bool] = None) -> bool:
        """Show / hide the blur and set its strength (alpha 0 = clear, 1 = fully frosted)."""
        if self._view is None:
            return False
        try:
            _send(None, ctypes.c_bool)(self._view, _sel(b'setHidden:'), not visible)
            if transparent_titlebar is not None:
                _send(None, ctypes.c_bool)(self._window, _sel(b'setTitlebarAppearsTransparent:'),
                                           bool(transparent_titlebar))
            if not visible:
                return True
            _send(None, ctypes.c_double)(self._view, _sel(b'setAlphaValue:'),
                                         max(0.0, min(1.0, float(alpha))))
            appearance = None
            if dark is not None:
                name = 'NSAppearanceNameDarkAqua' if dark else 'NSAppearanceNameAqua'
                appearance = _send(ctypes.c_void_p, ctypes.c_void_p)(
                    _cls(b'NSAppearance'), _sel(b'appearanceNamed:'), _nsstring(name))
            _send(None, ctypes.c_void_p)(self._view, _sel(b'setAppearance:'), appearance)
            return True
        except Exception as exc:
            print(f'[glass] backdrop update failed: {exc}', file=sys.stderr)
            return False

    def set_blur_radius(self, radius: float) -> bool:
        """How strongly the desktop behind is blurred (points; macOS's own is 30)."""
        return self.set_filter_value('gaussianBlur', 'inputRadius', max(0.0, float(radius)))

    def set_saturation(self, amount: float) -> bool:
        """How colourful the blurred desktop is (macOS's own is about 2.4; 0 = grey)."""
        return self.set_filter_value('colorSaturate', 'inputAmount', max(0.0, float(amount)))

    def filter_value(self, name: str, key: str) -> Optional[float]:
        """The current value of a backdrop filter's input (None if there is no such filter)."""
        layer = self._backdrop_layer(name)
        if not layer:
            return None
        try:
            v = _send(ctypes.c_void_p, ctypes.c_void_p)(layer, _sel(b'valueForKeyPath:'),
                                                       _nsstring(f'filters.{name}.{key}'))
            return float(_send(ctypes.c_double)(v, _sel(b'doubleValue'))) if v else None
        except Exception:
            return None

    def set_filter_value(self, name: str, key: str, value: float) -> bool:
        """Set an input of one of the blur's filters. There is no public setting for them: the
        blur is a CABackdropLayer inside the effect view with filters "gaussianBlur" (inputRadius)
        and "colorSaturate" (inputAmount). Only changed when that filter is really there (asking
        for a key path that doesn't exist would raise an Objective-C exception), so on a macOS
        that builds it differently this simply returns False."""
        layer = self._backdrop_layer(name)
        if not layer:
            return False
        try:
            number = _send(ctypes.c_void_p, ctypes.c_double)(_cls(b'NSNumber'), _sel(b'numberWithDouble:'),
                                                             float(value))
            _send(None, ctypes.c_void_p, ctypes.c_void_p)(layer, _sel(b'setValue:forKeyPath:'), number,
                                                          _nsstring(f'filters.{name}.{key}'))
            return True
        except Exception as exc:
            print(f'[glass] {name}.{key} not set: {exc}', file=sys.stderr)
            return False

    def _backdrop_layer(self, filter_name: str):
        """The CABackdropLayer of the blur, if it has a filter named `filter_name`."""
        if self._view is None:
            return None
        try:
            vp = ctypes.c_void_p
            objc = _runtime()
            objc.object_getClassName.restype = ctypes.c_char_p
            objc.object_getClassName.argtypes = [vp]

            def items(array):
                n = _send(ctypes.c_ulong)(array, _sel(b'count')) if array else 0
                return [_send(vp, ctypes.c_ulong)(array, _sel(b'objectAtIndex:'), i) for i in range(n)]

            def backdrop(layer, depth=0):
                if not layer or depth > 6:
                    return None
                if objc.object_getClassName(layer) == b'CABackdropLayer':
                    return layer
                for sub in items(_send(vp)(layer, _sel(b'sublayers'))):
                    found = backdrop(sub, depth + 1)
                    if found:
                        return found
                return None

            layer = backdrop(_send(vp)(self._view, _sel(b'layer')))
            if not layer:
                return None
            want = filter_name.encode()
            for f in items(_send(vp)(layer, _sel(b'filters'))):
                if not _send(ctypes.c_bool, vp)(f, _sel(b'respondsToSelector:'), _sel(b'name')):
                    continue
                name = _send(vp)(f, _sel(b'name'))
                text = _send(ctypes.c_char_p)(name, _sel(b'UTF8String')) if name else None
                if text == want:
                    return layer
            return None
        except Exception as exc:
            print(f'[glass] blur layer not found: {exc}', file=sys.stderr)
            return None

    def is_visible(self) -> Optional[bool]:
        """For checks: whether the blur view is attached and shown (None = not attached)."""
        if self._view is None:
            return None
        return not bool(_send(ctypes.c_bool)(self._view, _sel(b'isHidden')))

    def alpha(self) -> Optional[float]:
        if self._view is None:
            return None
        return float(_send(ctypes.c_double)(self._view, _sel(b'alphaValue')))
