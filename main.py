import sys

# "<app> --proc-monitor": run only the Task Manager's process collector (the macOS build
# has no separate proc_monitor binary). Handled before any Qt import so no window, Dock
# icon or UI code is involved.
if __name__ == "__main__" and "--proc-monitor" in sys.argv[1:]:
    from core.proc_monitor import main as _proc_monitor_main
    _proc_monitor_main()
    sys.exit(0)

import os, ctypes


def _use_bundled_certificates() -> None:
    """macOS: Python's OpenSSL does not read the macOS keychain, and the certificate file it
    was built to look for doesn't exist on users' Macs, so every HTTPS request (update check,
    antivirus lookups) failed with CERTIFICATE_VERIFY_FAILED. Point OpenSSL at the certifi
    bundle that ships inside the app. Windows reads its own certificate store and needs nothing."""
    if sys.platform != "darwin" or os.environ.get("SSL_CERT_FILE"):
        return
    try:
        import certifi
        path = certifi.where()
    except Exception:
        return
    if os.path.isfile(path):
        os.environ["SSL_CERT_FILE"] = path   # read by OpenSSL whenever a context is created


_use_bundled_certificates()   # before anything opens a network connection

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QFont, QIcon
from PySide6.QtCore import QPoint, Qt, QTimer
from core.manager import AppManager
from core.commands import CommandProcessor
from core.updater import start_auto_updates
from ui.main_window import MainWindow
from core.osinfo import IS_WINDOWS


def _set_process_icon(icon_path: str) -> None:
    """Set the taskbar / title-bar icon for this process via Windows API."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('STSoftwareTool.v1')
    except Exception:
        pass
    try:
        # Load the PNG as a Windows HICON and stamp it on the console window
        # (if any) and the hidden Qt message window so it shows immediately.
        LR_LOADFROMFILE = 0x0010
        hicon = ctypes.windll.user32.LoadImageW(
            None, icon_path, 1,  # IMAGE_ICON=1
            0, 0, LR_LOADFROMFILE,
        )
        if hicon:
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                WM_SETICON = 0x0080
                ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, 1, hicon)  # ICON_BIG
                ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, 0, hicon)  # ICON_SMALL
    except Exception:
        pass


def _smoke_test(app, window, seconds: float) -> None:
    """ST_SMOKE_TEST=<seconds>: open every tab, then quit. Exit code 1 if anything raised.
    Used by the build pipeline to prove the packaged app really starts on each OS."""
    import traceback
    errors = []
    # ST_SMOKE_LOG=<file>: also write the SMOKE lines there (a Windows GUI app has no stdout)
    log_path = os.environ.get("ST_SMOKE_LOG")
    if log_path:
        class _Tee:
            def __init__(self, stream):
                self._stream = stream
            def write(self, text):
                try:
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(text)
                except OSError:
                    pass
                if self._stream is not None:
                    try:
                        self._stream.write(text)
                    except Exception:
                        pass
            def flush(self):
                if self._stream is not None:
                    try:
                        self._stream.flush()
                    except Exception:
                        pass
        sys.stdout = _Tee(sys.stdout)
        sys.stderr = _Tee(sys.stderr)
        try:        # a hard crash (fatal error, stack overflow): Python's own report, all threads
            import faulthandler
            _smoke_fault_file = open(log_path + ".crash.txt", "w", encoding="utf-8")
            faulthandler.enable(file=_smoke_fault_file, all_threads=True)
            globals()['_smoke_fault_file'] = _smoke_fault_file
        except Exception:
            pass

    def hook(etype, value, tb):
        errors.append(''.join(traceback.format_exception(etype, value, tb)))
        sys.__excepthook__(etype, value, tb)
    sys.excepthook = hook

    # ST_SMOKE_THEME=<key> (e.g. glass): run the checks and screenshots in that theme
    smoke_theme = os.environ.get("ST_SMOKE_THEME")
    if smoke_theme:
        window._set_theme(smoke_theme)

    def check_glass():
        from ui import glass
        if not glass.is_glass(window.manager.settings.get("theme")):
            return
        native = window._backdrop.native
        print(f"SMOKE glass supported={glass.native_blur_supported()} "
              f"attached={native.attached} visible={native.is_visible()} "
              f"alpha={native.alpha()}", flush=True)
        if glass.native_blur_supported() and not native.is_visible():
            errors.append("macOS Glass theme: the native blur is not behind the window")
        check_liquid()

    def check_liquid():
        # Liquid Glass: its own stylesheet (switches drawn as pictures), and the lens on the
        # tab row — a picture of the row to magnify, and glass actually painted where it rests
        from PySide6.QtGui import QImage
        from ui import glass, liquid_glass, nav_fx
        if window.manager.settings.get("theme") != glass.LIQUID_KEY:
            return
        qss = window.styleSheet()
        switches = [f for f in os.listdir(liquid_glass._IMG_DIR) if f.endswith('.png')] \
            if os.path.isdir(liquid_glass._IMG_DIR) else []
        fx = getattr(window.gui.tabs, '_st_nav', None)
        painted = 0
        was_terminal = window.stack.currentIndex() == 0
        if was_terminal:
            window._go_gui()                       # the tab row must be on screen
            app.processEvents()
        if fx is not None:
            fx._start()
            for _ in range(40):                    # let the lens settle on the current tab
                fx._tick()
            img = QImage(fx.glide.size(), QImage.Format_ARGB32_Premultiplied)
            img.fill(0)
            fx.glide.render(img)
            r = fx.bar.tabRect(fx.bar.currentIndex())
            painted = sum(1 for y in range(r.top(), r.bottom(), 2) for x in range(r.left(), r.right(), 2)
                          if 0 <= x < img.width() and 0 <= y < img.height() and img.pixelColor(x, y).alpha() > 120)
        if was_terminal:
            window._go_terminal()
        print(f"SMOKE liquid flag={nav_fx.LIQUID} switches={len(switches)} "
              f"switch_in_qss={'switch-' in qss} lens_picture={fx is not None and fx.lens_img is not None} "
              f"lens_pixels={painted}", flush=True)
        if not nav_fx.LIQUID or 'switch-' not in qss or not switches:
            errors.append("Liquid Glass: its stylesheet / switches are not in use")
        if fx is None or fx.lens_img is None or painted < 20:
            errors.append("Liquid Glass: the lens on the tab row is not painted")

    def check_notifications():
        # Settings › Notifications › Show a test notification: ST's own popup must really be
        # on screen (macOS: at notification level, above every app's windows)
        from PySide6.QtGui import QGuiApplication
        from ui import toast
        window.test_notification()
        app.processEvents()
        t = toast._open[-1] if toast._open else None
        level = t.float_above_all() if t is not None else None
        area = QGuiApplication.primaryScreen().availableGeometry()
        on_screen = bool(t is not None and t.isVisible() and area.contains(t.frameGeometry()))
        print(f"SMOKE notification visible={bool(t is not None and t.isVisible())} "
              f"on_screen={on_screen} at={t.frameGeometry().getRect() if t is not None else None} "
              f"screen={area.getRect()} mac_level={level}", flush=True)
        if not on_screen:
            errors.append("Notifications: the popup did not appear on screen")
        if sys.platform == "darwin" and app.platformName() == "cocoa" and level != 25:
            errors.append(f"Notifications: the popup is not above other windows (level {level})")
        # What the temperature warning compares with its limit (None = no reading here)
        perf = window.gui._perf
        print(f"SMOKE temperature cpu={perf.cpu_temp()!r} gpu={perf.gpu_details().get('temp_c')!r}",
              flush=True)

    def check_terminal_rays():
        # Settings › Terminal › light rays (on by default). macOS: a Core Animation layer over
        # the terminal — attached, shown, upright, with a picture; elsewhere painted by the
        # terminal itself
        t = window.terminal
        state = t._rays_layer.state() if t._rays_layer is not None else None
        print(f"SMOKE terminal rays on={t._rays is not None} visible={t.isVisible()} "
              f"layer={state}", flush=True)
        if t._rays is None:
            if window.manager.settings.get("theme") != "hc":     # High Contrast has none
                errors.append("Terminal light rays are off by default")
        elif sys.platform == "darwin" and app.platformName() == "cocoa" and t.isVisible():
            if not (state and state.get('attached') and not state.get('hidden')
                    and state.get('has_image') and state.get('upright')):
                errors.append(f"Terminal light rays: the macOS layer is not right ({state})")
        elif t._rays.render(120, 60).isNull():
            errors.append("Terminal light rays: nothing was drawn")
        # The other backgrounds (Prism, Side rays) run on the graphics chip: one frame each
        from ui import gl_background
        gl_ok = gl_background.available()
        lit = {}
        if gl_ok:
            for name, cls in (("prism", gl_background.Prism), ("side_rays", gl_background.SideRays)):
                bg = cls(intro=False)
                bg.step(0.5)
                img = bg.render(160, 90)
                lit[name] = sum(img.pixelColor(x, y).alpha() for x in range(0, 160, 8)
                                for y in range(0, 90, 6)) > 0
        print(f"SMOKE terminal backgrounds opengl={gl_ok} lit={lit}", flush=True)
        if sys.platform == "darwin" and app.platformName() == "cocoa":
            if not gl_ok or not all(lit.values()):
                errors.append(f"Terminal backgrounds: Prism / Side rays not drawn (opengl={gl_ok}, {lit})")

    def check_v1_23():
        # Every clock look draws; Settings has its sections and its search finds things
        from ui.desktop_widgets import ClockWidget
        bad = []
        for key, _label in ClockWidget.LOOKS:
            try:
                c = ClockWidget()
                c.configure(key, True, True, tz_id='Asia/Tokyo')
                if c.grab().isNull():
                    bad.append(key)
                c.deleteLater()
            except Exception as exc:
                bad.append(f"{key}: {exc!r}")
        gui = window.gui
        sections = [gui._settings_nav.item(i).text() for i in range(gui._settings_nav.count())]
        gui._settings_search.setText("clock")
        app.processEvents()
        found = [gui._settings_nav.item(i).text() for i in range(gui._settings_nav.count())
                 if not gui._settings_nav.item(i).isHidden()]
        gui._settings_search.setText("")
        print(f"SMOKE clock looks={len(ClockWidget.LOOKS)} failed={bad} settings_sections={len(sections)} "
              f"search_clock={found}", flush=True)
        if bad:
            errors.append(f"Clock looks failed to draw: {bad}")
        if len(sections) < 6 or not found or not any('Widget' in f for f in found):
            errors.append(f"Settings sections / search not right: {sections} {found}")
        from ui import glass
        if sys.platform == "win32" and glass.is_glass(window.manager.settings.get("theme")):
            print(f"SMOKE windows glass painted={window._win_glass}", flush=True)
            if not window._win_glass:
                errors.append("Windows Glass theme: the frosted backdrop is not painted")
            # switching tabs: the animation's cover must be painted all over (glass) — pixels
            # left transparent show as black on Windows (the black flash between tabs)
            from PySide6.QtGui import QImage, QPainter
            from ui import nav_fx
            fx = getattr(gui.tabs, '_st_nav', None)
            if fx is not None:
                cover = fx.cover
                cover.resize(max(cover.width(), 300), max(cover.height(), 200))
                cover.new = gui.tabs.currentWidget().grab()
                cover.old, cover.t, cover.dx = None, 0.3, 10.0
                img = QImage(cover.size(), QImage.Format_ARGB32_Premultiplied)
                img.fill(0)
                cover.render(img)
                see_through = sum(1 for y in range(0, img.height(), 7) for x in range(0, img.width(), 7)
                                  if img.pixelColor(x, y).alpha() < 250)
                cover.old = cover.new = None
                print(f"SMOKE windows tab switch see_through_pixels={see_through}", flush=True)
                if see_through:
                    errors.append("Windows Glass: switching tabs would flash black (the animation "
                                  "leaves pixels unpainted)")

    def visit_tabs():
        check_glass()
        check_notifications()
        check_terminal_rays()
        check_v1_23()
        from PySide6.QtGui import QFontInfo
        from core.osinfo import mac_app_bundle, own_executable
        print(f"SMOKE executable={sys.executable!r} own={own_executable()!r} "
              f"bundle={mac_app_bundle()!r} task_cmd={window.gui._task_backend._cmd!r}",
              flush=True)
        # The app's pictures: sealed in one file inside a built app, and readable by it
        from core import vault
        logo_ok = not vault.pixmap('STsoftwareterminalLOGO.png.png').isNull()
        icon_ok = vault.data('app-icon-light.png') is not None
        loose = [n for n in ('app-icon-light.png', 'STsoftwareterminalLOGO.png.png',
                             'app-icon-special.png') if os.path.isfile(os.path.join(vault.ASSETS, n))]
        print(f"SMOKE vault packed={vault.packed()} logo={logo_ok} icon={icon_ok} loose_files={loose}",
              flush=True)
        if not logo_ok or not icon_ok:
            errors.append("The app's pictures could not be read")
        if "__compiled__" in globals() and (not vault.packed() or loose):
            errors.append("A built app must carry its pictures sealed (assets/app.pack), not loose")
        if os.environ.get("ST_SMOKE_TOR"):
            # The VPN's Tor: found, prepared like a connect does, and able to run
            import subprocess
            from core import vpn_manager
            tor = vpn_manager.TorVpnManager().find_tor()
            version = ''
            if tor:
                if sys.platform == "darwin":
                    vpn_manager._prepare_bundled_tor(tor)
                try:
                    version = subprocess.run([tor, '--version'], capture_output=True, text=True,
                                             timeout=20).stdout.strip().splitlines()[0]
                except Exception as exc:
                    version = f'failed: {exc}'
            print(f"SMOKE tor={tor!r} version={version!r}", flush=True)
            if not tor or not version.startswith('Tor version'):
                errors.append(f"VPN: Tor not found or not runnable ({tor}, {version})")
            elif not window.gui._vpn_view.is_connected():
                # Start Tor the way ST-VPN does, without touching the network settings (resume),
                # and load a page through it. Only Tor not starting is an error here: reaching
                # the Tor network can fail on a busy test machine.
                import time
                mgr = vpn_manager.TorVpnManager()
                t0 = time.monotonic()
                ok, err = mgr.resume()
                ip = mgr.fetch_ips()[0] if ok else ''
                read = len(mgr._tor_log)
                print(f"SMOKE vpn tor connected={ok} in {time.monotonic() - t0:.0f}s "
                      f"tor_ip={ip!r} log_lines_read={read} error={err.splitlines()[0] if err else ''!r}",
                      flush=True)
                if mgr._proc is not None:
                    mgr._stop_process_monitor()
                    mgr._close_control()
                    mgr._kill_tor()
                if not read:
                    errors.append(f"VPN: Tor did not start ({err[:200]})")
        if os.environ.get("ST_SMOKE_HTTPS"):
            # The real update check, over HTTPS, as the user's app does it
            from core import updater
            print(f"SMOKE ssl cert file={os.environ.get('SSL_CERT_FILE')!r}", flush=True)
            result, _asset, detail = updater._fetch_latest()
            print(f"SMOKE update check -> {result!r} {detail!r}", flush=True)
            if result == updater._ERROR:
                errors.append(f"Update check failed: {detail}")
        for family in ("Consolas", "Segoe UI"):
            info = QFontInfo(QFont(family, 9))
            print(f"SMOKE font '{family}' -> '{info.family()}' fixedPitch={info.fixedPitch()}",
                  flush=True)
        tabs = window.gui.tabs
        for i in range(tabs.count()):
            tabs.setCurrentIndex(i)
            app.processEvents()
            print(f"SMOKE tab {i}: {tabs.tabText(i)}", flush=True)

    def finish():
        print(f"SMOKE {'FAILED' if errors else 'OK'} ({len(errors)} error(s))", flush=True)
        for e in errors:
            print(e, flush=True)
        if os.environ.get("ST_SMOKE_UNINSTALL") and not errors:
            # Settings › Delete ST-SoftwareTool, as if confirmed (the build pipeline then
            # checks the app and its data are really gone)
            print("SMOKE uninstall: starting", flush=True)
            window.uninstall_app()
            print("SMOKE uninstall: did not exit", flush=True)
            os._exit(1)
        window._force_quit = True
        window.gui.cleanup()
        os._exit(1 if errors else 0)

    # ST_SMOKE_SHELL=1: run real shell commands through the terminal (output, cd, exit code)
    def check_shell():
        sh = window.terminal._shell
        home = sh.cwd
        out, codes = [], []
        sh.output.connect(lambda text, err: out.append(text))
        sh.finished.connect(lambda code: codes.append(code))
        steps = ["echo st-shell-ok", "cd ..", "exit 3" if sys.platform != "win32" else "cmd /c exit 3"]

        def step(i=0):
            if sh.is_running():
                QTimer.singleShot(200, lambda: step(i))
                return
            if i == len(steps):
                ok = (any("st-shell-ok" in t for t in out) and codes[:1] == [0]
                      and sh.cwd != home and codes[2:3] == [3])
                print(f"SMOKE shell={sh.shell_name()} out={out!r} codes={codes} cwd={sh.cwd!r} "
                      f"ok={ok}", flush=True)
                if not ok:
                    errors.append("Terminal: shell commands did not run as expected")
                return
            sh.run(steps[i])
            QTimer.singleShot(300, lambda: step(i + 1))
        step()

    if os.environ.get("ST_SMOKE_SHELL"):
        QTimer.singleShot(1200, check_shell)

    # ST_SMOKE_SHOTS=<folder>: afterwards show each tab for a few seconds (so lists that
    # load in the background can fill) and save a screenshot of the window, then quit.
    shots_dir = os.environ.get("ST_SMOKE_SHOTS")

    def shoot(i: int = 0):
        import re
        tabs = window.gui.tabs
        if i >= tabs.count():
            # Every tab has now had time to load: the Task Manager must list processes
            model = getattr(window.gui, '_proc_model', None)
            rows = model.rowCount() if model is not None else -1
            print(f"SMOKE task manager rows={rows}", flush=True)
            if rows == 0:
                errors.append("Task Manager listed no processes")
            finish()
            return
        tabs.setCurrentIndex(i)
        waited = [0]

        def grab():
            # The Task Manager's first list can take a while (slow machines, antivirus
            # scanning): wait for it, up to 20 s
            model = getattr(window.gui, '_proc_model', None)
            if (i == window.gui._task_tab_idx and model is not None and model.rowCount() == 0
                    and waited[0] < 16):
                waited[0] += 1
                QTimer.singleShot(1000, grab)
                return
            name = re.sub(r'[^A-Za-z0-9]+', '-', tabs.tabText(i)).strip('-').lower()
            path = os.path.join(shots_dir, f"tab-{i:02d}-{name}.png")
            window.grab().save(path)
            print(f"SMOKE screenshot {path}", flush=True)
            shoot(i + 1)
        QTimer.singleShot(4000, grab)

    # ST_SMOKE_WIDGET=1 (macOS): turn on the desktop Performance widget, check macOS put it at
    # desktop level, and screenshot it half under the app window (it must sit behind it).
    def check_widget():
        import subprocess
        from ui.perf_widget import pin_to_desktop
        w = window._perf_widget
        if w is None:
            errors.append("Desktop widget did not open")
            return
        expected = None
        try:
            import ctypes, ctypes.util
            cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library('CoreGraphics'))
            cg.CGWindowLevelForKey.restype = ctypes.c_int32
            expected = cg.CGWindowLevelForKey(18) + 1
        except Exception:
            pass
        level = pin_to_desktop(w)
        print(f"SMOKE widget level={level} expected={expected} size={w.width()}x{w.height()}",
              flush=True)
        print(f"SMOKE widget blur attached={w.backdrop.attached} visible={w.backdrop.is_visible()} "
              f"alpha={w.backdrop.alpha()} gloss={w._gloss} tint={w._tint:.2f}", flush=True)
        if not w.backdrop.is_visible():
            errors.append("Desktop widget: the native blur is not behind it")
        # A click on the widget opens the app; a drag moves it and (by default) snaps it onto
        # Apple's desktop widget grid
        from PySide6.QtTest import QTest
        from ui.desktop_widgets import CELL, EDGE
        window.hide()
        start = w.pos()

        def drag(dx, dy):
            QTest.mousePress(w, Qt.LeftButton, Qt.NoModifier, QPoint(60, 60))
            QTest.mouseMove(w, QPoint(60 + dx, 60 + dy))
            QTest.mouseRelease(w, Qt.LeftButton, Qt.NoModifier, QPoint(60 + dx, 60 + dy))
        w.snap_enabled = False
        drag(30, 15)
        dragged = w.pos() != start and window.isHidden()
        w.snap_enabled = True
        drag(-260, 230)
        area = w.screen().availableGeometry()
        x, y = w.x(), w.y()
        on_grid = (((x - area.left() - EDGE) % CELL == 0 or (area.right() + 1 - EDGE - w.width() - x) % CELL == 0)
                   and (y - area.top() - EDGE) % CELL == 0)
        w.move(start)
        QTest.mouseClick(w, Qt.LeftButton, Qt.NoModifier, QPoint(60, 60))
        app.processEvents()
        print(f"SMOKE widget drag_moves={dragged} snaps_to_grid={on_grid} at=({x},{y}) "
              f"click_opens={window.isVisible()}", flush=True)
        if not dragged or not on_grid or not window.isVisible():
            errors.append("Desktop widget: click should open the app, drag should move it and snap it to the grid")
        # The other widgets draw (and screenshot them)
        for kind in ('clock', 'network', 'music'):
            window._set_widget(kind, True)
            other = window._widgets.get(kind)
            app.processEvents()
            ok = other is not None and other.isVisible() and not other.grab().isNull()
            print(f"SMOKE widget {kind} shown={ok} size={other.width() if other else 0}x"
                  f"{other.height() if other else 0} pos={other.pos().toTuple() if other else None}", flush=True)
            if not ok:
                errors.append(f"Desktop widget '{kind}' did not open")
            elif shots_dir:
                other.grab().save(os.path.join(shots_dir, f"widget-{kind}.png"))
        # Music & Audio reads macOS's Now Playing through the helper the app ships
        from core import media
        helper = media.helper_path()
        answer = media._helper('get') if helper else None
        print(f"SMOKE nowplaying helper={helper!r} answers={answer is not None} "
              f"now_playing={media.now_playing().get('state')}", flush=True)
        if getattr(sys, 'frozen', False) or '__compiled__' in globals():
            if not helper:
                errors.append("Now Playing helper missing from the app")
        if level is None or level != expected:
            errors.append(f"Desktop widget not at desktop level ({level} != {expected})")
        if not shots_dir:
            return
        w.grab().save(os.path.join(shots_dir, "widget.png"))
        # Small app window with the widget half under its right edge: the covered half must
        # be hidden, the other half visible on the desktop.
        saved = window.geometry()
        window.setGeometry(40, 80, 560, 420)
        w.move(window.frameGeometry().right() - 150, window.frameGeometry().top() + 100)
        window.raise_()

        def capture():
            subprocess.run(['screencapture', '-x', os.path.join(shots_dir, 'desktop-with-widget.png')],
                           timeout=20)
            window.setGeometry(saved)
        QTimer.singleShot(1500, capture)

    # Windows: the four desktop widgets — shown, tool windows (no taskbar button) kept below
    # the app's own window — and the Music & Audio helper (Windows' media controls + volume)
    def check_widgets_windows():
        import ctypes
        import time
        from PySide6.QtGui import QGuiApplication
        from core import media, media_win
        from ui.desktop_widgets import KINDS
        for kind in KINDS:
            window._set_widget(kind, True)
        app.processEvents()
        user32 = ctypes.windll.user32
        user32.GetWindow.restype = ctypes.c_void_p
        user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]

        def below(low, high):            # is `low` further down the z-order than `high`?
            h = user32.GetWindow(high, 2)          # GW_HWNDNEXT
            for _ in range(20000):
                if not h:
                    return False
                if h == low:
                    return True
                h = user32.GetWindow(h, 2)
            return False
        window.showNormal()
        window.raise_()
        app.processEvents()
        main_hwnd = int(window.winId())
        for kind in KINDS:
            w = window._widgets.get(kind)
            if w is None:
                errors.append(f"Windows desktop widget '{kind}' did not open")
                continue
            hwnd = int(w.winId())
            shown = w.isVisible() and not w.grab().isNull()
            on_screen = QGuiApplication.screenAt(w.geometry().center()) is not None
            toolwin = bool(user32.GetWindowLongW(hwnd, -20) & 0x80)     # WS_EX_TOOLWINDOW
            under_app = below(hwnd, main_hwnd)
            print(f"SMOKE windows widget {kind} shown={shown} on_screen={on_screen} "
                  f"no_taskbar_button={toolwin} below_app_window={under_app} "
                  f"pos={w.pos().toTuple()}", flush=True)
            if not (shown and on_screen and toolwin and under_app):
                errors.append(f"Windows desktop widget '{kind}': shown={shown} on_screen={on_screen} "
                              f"no_taskbar_button={toolwin} below_app_window={under_app}")
            elif shots_dir:
                w.grab().save(os.path.join(shots_dir, f"widget-{kind}.png"))
        info = media_win.helper_info()
        np, vol = media.now_playing(), media.volume()
        print(f"SMOKE windows music helper running={info.get('running')} media={info.get('media')} "
              f"audio={info.get('audio')} error={info.get('error')!r} now_playing={np.get('state')} "
              f"volume={vol}", flush=True)
        if not info.get('running'):
            errors.append("Music & Audio: the Windows media helper did not start")
        for kind in KINDS:
            window._set_widget(kind, False)
        # Automation › Run with shortcut: a system-wide shortcut fires when its keys are pressed
        from core.hotkeys import HotkeyManager
        from core import automation as auto
        fired = []
        hk = window._smoke_hotkeys = HotkeyManager()      # kept: Windows may still call it
        hk.pressed.connect(fired.append)
        problems = hk.set({'smoke': 'ctrl+alt+shift+f9'})
        auto._keys('ctrl+alt+shift+f9')
        t0 = time.monotonic()
        while not fired and time.monotonic() - t0 < 3:
            app.processEvents()
            time.sleep(0.02)
        hk.clear()
        print(f"SMOKE windows hotkey registered={not problems} fired={fired == ['smoke']} "
              f"problems={problems}", flush=True)
        if problems:
            errors.append(f"Automation shortcut could not be registered on Windows ({problems})")
        elif fired != ['smoke']:
            # the build machine may not route simulated key presses to hot keys: report only
            print("SMOKE windows hotkey note: registered, but the simulated key press did not "
                  "reach it on this machine", flush=True)

    # The menu-bar popup: open it as a click on the ST logo would, and screenshot it
    def check_popup():
        import subprocess
        window._toggle_popup()          # with another app in front it opens once ST is in front

        def verify():
            popup = window._popup
            print(f"SMOKE popup visible={popup.isVisible()} at={popup.geometry().getRect()} "
                  f"icon={window._tray.geometry().getRect()} theme={popup._theme_key} "
                  f"menubar_icon_template={window._tray.icon().isMask()}", flush=True)
            if not popup.isVisible():
                errors.append("Menu-bar popup did not open")

        def capture():   # once macOS has drawn it
            popup = window._popup
            if shots_dir:
                popup.grab().save(os.path.join(shots_dir, "menubar-popup.png"))
                subprocess.run(['screencapture', '-x',
                                os.path.join(shots_dir, 'desktop-with-popup.png')], timeout=20)
            popup.hide()
        QTimer.singleShot(800, verify)
        QTimer.singleShot(1600, capture)

    # Closing the window (what the red button does) must keep the app in the menu bar with the
    # widget, without a Dock icon; opening the app again must bring the window back.
    def check_background():
        import subprocess
        from core import mac_appkit
        from core.osinfo import mac_app_bundle
        window.enter_background()
        app.processEvents()
        policy = mac_appkit.activation_policy()
        widget_up = window._perf_widget is not None and window._perf_widget.isVisible()
        print(f"SMOKE background hidden={window.isHidden()} dock_policy={policy} "
              f"widget_visible={widget_up}", flush=True)
        if not window.isHidden() or policy != mac_appkit.ACCESSORY or not widget_up:
            errors.append("Closing the window did not leave the app in the menu bar with the widget")
        bundle = mac_app_bundle()
        if bundle:
            subprocess.Popen(['/usr/bin/open', bundle])   # like a click in Launchpad / Finder
        else:
            window._tray_open()                            # running from source: no bundle

        def after_reopen():
            policy = mac_appkit.activation_policy()
            print(f"SMOKE reopen visible={window.isVisible()} dock_policy={policy} "
                  f"via={'open ' + bundle if bundle else 'tray'}", flush=True)
            if not window.isVisible() or policy != mac_appkit.REGULAR:
                errors.append("Opening the app again did not show the window")
        QTimer.singleShot(3000, after_reopen)

    # ST_SMOKE_ICON=light|dark|siimole|auto (macOS): choose the app icon like Settings › App Icon does,
    # then check the Dock / bundle icon. ST_SMOKE_ICON_SHOT=<png> also screenshots the screen.
    icon_choice = os.environ.get("ST_SMOKE_ICON")
    if icon_choice and sys.platform == "darwin":
        def set_icon():
            window.manager.settings['app_icon'] = icon_choice
            window._apply_app_icon()

        def check_icon():
            import subprocess
            from core.osinfo import mac_app_bundle
            bundle = mac_app_bundle()
            custom = bool(bundle) and os.path.exists(os.path.join(bundle, 'Icon\r'))
            style = getattr(window, '_icon_style', None)
            print(f"SMOKE app icon choice={icon_choice!r} style={style!r} "
                  f"bundle_custom_icon={custom}", flush=True)
            from ui.app_icon import CUSTOM, PLAIN
            if icon_choice in PLAIN and style != icon_choice:
                errors.append(f"App icon is {style}, expected {icon_choice}")
            if bundle and custom != (style in CUSTOM):
                errors.append("The app's Finder / Launchpad icon was not updated")
            shot = os.environ.get("ST_SMOKE_ICON_SHOT")
            if shot:
                subprocess.run(['screencapture', '-x', shot], timeout=20)
        QTimer.singleShot(800, set_icon)
        QTimer.singleShot(3000, check_icon)

    if os.environ.get("ST_SMOKE_WIDGET") and sys.platform == "darwin":
        QTimer.singleShot(1000, lambda: window._set_perf_widget(True))
        # One after another, not on fixed times: on a slow machine (a blocked main thread)
        # late timers would otherwise fire inside the widget test and hide the window.
        def popup_then_background():
            check_popup()
            # well after the popup closes: a re-activation within 1 s of that is (on purpose)
            # treated as coming from the popup, not as "open the app again"
            QTimer.singleShot(3500, check_background)

        def widget_then_popup():
            check_widget()
            QTimer.singleShot(3000, popup_then_background)
        QTimer.singleShot(4000, widget_then_popup)

    if sys.platform == "win32":
        QTimer.singleShot(5000, check_widgets_windows)

    QTimer.singleShot(1500, visit_tabs)
    if shots_dir:
        os.makedirs(shots_dir, exist_ok=True)
        window.resize(1280, 800)
        window._go_gui()          # the tabs live on the GUI page, not the terminal
        QTimer.singleShot(int(seconds * 1000), shoot)
    else:
        QTimer.singleShot(int(seconds * 1000), finish)


def main():
    from core import vault                         # the app's pictures are sealed in the app
    if sys.platform == "win32":
        _set_process_icon(vault.file('STsoftwareterminalLOGO.png.png') or '')

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    if IS_WINDOWS:
        app.setFont(QFont("Segoe UI", 9))      # macOS/Linux keep their native UI font
    else:
        # The UI names Windows fonts; map them to native equivalents so the terminal
        # and detail panes stay monospaced on macOS / Linux.
        mono = "Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono"
        ui = "Helvetica Neue" if sys.platform == "darwin" else "DejaVu Sans"
        for win_font in ("Consolas", "Courier New", "Lucida Console"):
            QFont.insertSubstitutions(win_font, [mono, "Courier", "Monospace"])
        QFont.insertSubstitutions("Segoe UI", [ui, "Arial"])

    # macOS: the Dock icon is the rounded light / dark icon set by MainWindow (ui/app_icon.py);
    # this square logo would replace it with a plain square in the Dock.
    if sys.platform != "darwin":
        app.setWindowIcon(vault.icon('STsoftwareterminalLOGO.png.png'))

    manager   = AppManager()
    processor = CommandProcessor(manager)
    window    = MainWindow(manager, processor)
    if sys.platform == "darwin" and "--background" in sys.argv[1:]:
        window.enter_background()   # started at login: menu bar + desktop widget, no window
    else:
        window.show()

    smoke = os.environ.get("ST_SMOKE_TEST")
    if smoke:
        _smoke_test(app, window, float(smoke))
    else:
        start_auto_updates(window)
        if sys.platform == "darwin" and window.isVisible():
            # Once: offer Homebrew to Mac users who don't have it (never installs by itself)
            from ui.homebrew_ui import offer_on_first_launch
            QTimer.singleShot(2500, lambda: offer_on_first_launch(
                window, manager.settings, window._save_settings_quietly))

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
