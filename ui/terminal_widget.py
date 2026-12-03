from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QTextEdit, QLineEdit, QCompleter,
                               QFrame, QApplication)
from PySide6.QtCore import Qt, Signal, QEvent, QThread, QTimer, QRect, QRectF
from PySide6.QtGui import QFont, QColor, QTextCursor, QFontMetrics, QPainter
import re
import time
import os
import subprocess
import sys
from core.osinfo import IS_MAC, IS_WINDOWS, NO_WINDOW
from .shell_runner import ShellRunner, needs_real_terminal
from core.updater import APP_VERSION
from . import glass

# Dark  —  Black & Green
_D = {
    "bg":      "#000000",
    "input_bg":"#0a0a0a",
    "border":  "#1a3a1a",
    "text":    "#00ff41",
    "prompt":  "#00ff41",
    "success": "#00cc33",
    "error":   "#ff3333",
    "info":    "#4a7a4a",
    "warn":    "#ccaa00",
}

# Dark  —  Black & White
_DW = {
    "bg":      "#000000",
    "input_bg":"#0d0d0d",
    "border":  "#333333",
    "text":    "#ffffff",
    "prompt":  "#ffffff",
    "success": "#cccccc",
    "error":   "#ff4444",
    "info":    "#888888",
    "warn":    "#ffcc00",
}

# Light  —  Black on Grey
_L = {
    "bg":      "#c0c0c0",
    "input_bg":"#b0b0b0",
    "border":  "#808080",
    "text":    "#000000",
    "prompt":  "#000000",
    "success": "#004400",
    "error":   "#cc0000",
    "info":    "#333333",
    "warn":    "#886600",
}

# Windows 95  —  Classic
_W95 = {
    "bg":      "#000080",
    "input_bg":"#00006a",
    "border":  "#c0c0c0",
    "text":    "#c0c0c0",
    "prompt":  "#ffff00",
    "success": "#00ff00",
    "error":   "#ff6666",
    "info":    "#00ffff",
    "warn":    "#ffff00",
}

# High Contrast
_HC = {
    "bg":      "#000000",
    "input_bg":"#000000",
    "border":  "#ffffff",
    "text":    "#ffffff",
    "prompt":  "#ffff00",
    "success": "#00ff00",
    "error":   "#ff0000",
    "info":    "#00ffff",
    "warn":    "#ff8800",
}

_PALETTES = {
    "dark":    _D,
    "dark_bw": _DW,
    "light":   _L,
    "hc":      _HC,
    "win95":   _W95,
}

# Light rays behind the terminal (ui/light_rays.py), per theme: the light's colour, how
# strongly it shows, and whether it adds light (dark backgrounds) or is laid on as soft
# ink (light backgrounds). High Contrast has none: it must stay plain.
_RAYS = {
    "dark":    dict(color="#b6ffc8", opacity=0.55, ink=False, atmosphere=0.6),
    "dark_bw": dict(color="#ffffff", opacity=0.50, ink=False, atmosphere=0.0, saturation=0.0),
    "light":   dict(color="#1d3f73", opacity=0.30, ink=True,  atmosphere=0.0),
    "win95":   dict(color="#ffffff", opacity=0.42, ink=False, atmosphere=1.0),
    "glass_dark":  dict(color="#ffffff", opacity=0.50, ink=False, atmosphere=1.0),
    "glass_light": dict(color="#1d3f73", opacity=0.22, ink=True,  atmosphere=0.0),
}
_RAYS_MAX_FPS = 30
_RAYS_MIN_FPS = 8
_RAYS_CPU_BUDGET = 0.08   # the rays may use at most ~8% of one CPU core: slower machines,
                          # bigger windows and Retina screens get fewer frames, never more load
_RAYS_LAYER_FPS = 8       # macOS: new pictures a second; the graphics chip cross-fades
                          # between them, so the motion stays smooth at a fraction of the CPU


BACKGROUNDS = ("light_rays", "prism", "side_rays", "none")
# How strongly the shader backgrounds show (they are brighter than the soft light rays):
# on dark backgrounds they add light, on light ones they are laid on as ink
_GL_OPACITY = {"prism": (0.8, 0.55), "side_rays": (0.95, 0.75)}


def background_choice(settings: dict) -> tuple:
    """Settings › Terminal: (background, movement) — background one of BACKGROUNDS,
    movement "animated" or "still". Older settings had terminal_rays on / off."""
    kind = settings.get("terminal_background")
    if kind not in BACKGROUNDS:
        off = settings.get("terminal_rays_mode") == "off" or settings.get("terminal_rays") is False
        kind = "none" if off else "light_rays"
    motion = settings.get("terminal_bg_motion")
    if motion not in ("animated", "still"):
        motion = "still" if settings.get("terminal_rays_mode") == "still" else "animated"
    return kind, motion


def rays_mode(settings: dict) -> str:
    """Movement of the background ("animated" / "still"), or "off" with no background."""
    kind, motion = background_choice(settings)
    return "off" if kind == "none" else motion


def _qcolor(css: str) -> QColor:
    """A QColor from "#rrggbb" or the glass theme's "rgba(r, g, b, a)" (a: 0–255)."""
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+))?\s*\)", css or "")
    if m:
        a = m.group(4)
        alpha = 255 if a is None else (int(float(a) * 255) if float(a) <= 1 and "." in a
                                       else int(float(a)))
        return QColor(int(m.group(1)), int(m.group(2)), int(m.group(3)), max(0, min(255, alpha)))
    return QColor(css)


_FONT = QFont("Consolas", 10)

# Padded to the box's inner width so the right border stays lined up for any version number
_BANNER_TITLE = f"ST-SoftwareTool  v{APP_VERSION}".ljust(29)

_BANNER = f"""\
  ╔══════════════════════════════════════════════════╗
  ║                                                  ║
  ║   ██████╗ ████████╗                              ║
  ║  ██╔════╝    ██╔══╝                              ║
  ║   ╚█████╗    ██║    {_BANNER_TITLE}║
  ║    ╚═══██╗   ██║    For Windows and macOS        ║
  ║  ██████╔╝    ██║                                 ║
  ║  ╚═════╝     ╚═╝                                 ║
  ║                                                  ║
  ╚══════════════════════════════════════════════════╝"""


class _YtWorker(QThread):
    progress = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, url: str, dest_dir: str, exe_path: str):
        super().__init__()
        self._url = url
        self._dest_dir = dest_dir
        self._exe = exe_path

    def run(self):
        if not os.path.exists(self._exe):
            self.finished.emit(False, f"yt-dlp not found at: {self._exe}")
            return

        outtmpl = os.path.join(self._dest_dir, "%(title)s.%(ext)s")
        cmd = [
            self._exe,
            "--format", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--output", outtmpl,
            "--newline",
            "--no-warnings",
            "--",  # everything after this is a URL, never a yt-dlp option
            self._url,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=NO_WINDOW,
            )
            title = ""
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                if "[download]" in line and "%" in line:
                    self.progress.emit(f"  {line.strip()}")
                elif "[download] Destination:" in line:
                    fname = os.path.basename(line.split("Destination:", 1)[1].strip())
                    if not title:  # keep first (video) filename, not the audio fragment
                        title = os.path.splitext(fname)[0]
                    self.progress.emit(f"  Saving: {fname}")
                elif "[Merger]" in line or "[ffmpeg]" in line:
                    self.progress.emit("  Merging audio and video...")
            proc.wait()
            if proc.returncode == 0:
                self.finished.emit(True, f"Done! Saved to Pictures: {title or 'video'}")
            else:
                self.finished.emit(False, "Download failed. Check the URL and try again.")
        except Exception as exc:
            self.finished.emit(False, f"Download error: {exc}")


_COMMAND_HINTS = [
    ">_/help:show",
    ">_/app:list",
    ">_/app:list_pinned",
    ">_/app:list_cat(\"\")",
    ">_/from:open_app(\"\")",
    ">_/from:add_app(\"\")",
    ">_/from:remove_app(\"\")",
    ">_/from:pin_app(\"\")",
    ">_/from:unpin_app(\"\")",
    ">_/from:rename_app(\"\", \"\")",
    ">_/find:search(\"\")",
    ">_/find:info(\"\")",
    ">_/cat:list",
    ">_/sys:scan",
    ">_/sys:clear",
    ">_/sys:exit",
    ">_/cut:close_app(\"\")",
    ">_/out:min_app(\"\")",
    ">_/gui:on_[True]",
    ">_/gui:on_[False]",
    ">_/look=gui:theme_1",
    ">_/look=gui:theme_2",
    ">_/look=gui:theme_3",
    ">_/look=gui:theme_4",
    ">_/look=gui:theme_5",
    ">_/look=gui:theme_6",
    ">_/look=gui:theme_7",
    ">_/brew:install",
    ">_/from_youtube+URL={}_download:to_Pictures",
]


class TerminalWidget(QWidget):
    switch_to_gui  = Signal()
    exit_app       = Signal()
    theme_changed  = Signal(str)

    def __init__(self, manager, processor, parent=None):
        super().__init__(parent)
        self.manager   = manager
        self.processor = processor
        self._history: list[str] = []
        self._hist_idx: int = 0
        self._theme = manager.settings.get("theme", "dark")
        self._palette = self._palette_for(self._theme)
        self._suggestions_enabled = manager.settings.get("terminal_suggestions", True)
        self._yt_workers: list = []  # keep references so GC doesn't kill active threads

        self._shell = ShellRunner(self)
        self._shell.output.connect(self._on_shell_output)
        self._shell.finished.connect(self._on_shell_finished)
        self._shell_stopped = False

        self._rays = None            # LightRays while they are on (see _configure_rays)
        self._rays_img = None        # the current frame, re-rendered after each step
        self._rays_style = {}
        self._rays_clock = 0.0
        self._rays_timer = QTimer(self)
        self._rays_timer.setInterval(1000 // _RAYS_MAX_FPS)
        self._rays_timer.timeout.connect(self._rays_tick)
        self._rays_cost = 0.0        # ms per frame (moving average), sets the frame rate
        self._rays_layer = None      # macOS: the Core Animation layer that shows them
        self._rays_kind = "none"     # which background: see background_choice()

        self._build_ui()
        self._setup_completer()
        self._apply_theme()
        self._show_banner()
        self._configure_rays()
        app = QApplication.instance()
        if app is not None:
            app.applicationStateChanged.connect(lambda *_: self._sync_rays())

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Fixed-height banner — always pinned at top, never scrolls away
        self.banner_area = QTextEdit(readOnly=True)
        self.banner_area.setFont(_FONT)
        self.banner_area.setFrameShape(QFrame.NoFrame)
        self.banner_area.setCursorWidth(0)
        self.banner_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.banner_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        n_banner_lines = _BANNER.count('\n') + 1
        fm = QFontMetrics(_FONT)
        self.banner_area.setFixedHeight(fm.lineSpacing() * n_banner_lines + 18)
        root.addWidget(self.banner_area)

        # Scrollable command output
        self.output = QTextEdit(readOnly=True)
        self.output.setFont(_FONT)
        self.output.setFrameShape(QFrame.NoFrame)
        self.output.setCursorWidth(0)
        self.output.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.output.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        root.addWidget(self.output)

        bar = QHBoxLayout()
        bar.setContentsMargins(6, 4, 6, 4)
        bar.setSpacing(0)

        self.input_field = QLineEdit()
        self.input_field.setFont(_FONT)
        self.input_field.setPlaceholderText(
            "type a shell command (ls, cd, brew …)  or  >_/help:show")
        self.input_field.returnPressed.connect(self._on_enter)
        self.input_field.installEventFilter(self)
        bar.addWidget(self.input_field)

        root.addLayout(bar)

    def _setup_completer(self):
        self._completer = QCompleter(_COMMAND_HINTS, self)
        self._completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._completer.setCompletionMode(QCompleter.PopupCompletion)
        self._completer.setFilterMode(Qt.MatchContains)
        if self._suggestions_enabled:
            self.input_field.setCompleter(self._completer)

    def set_suggestions_enabled(self, enabled: bool):
        self._suggestions_enabled = enabled
        self.input_field.setCompleter(self._completer if enabled else None)

    def _palette_for(self, theme: str) -> dict:
        if glass.is_glass(theme):
            # the prompt in the Glass Look's button colour
            lk = glass.look(self.manager.settings, theme)
            return glass.terminal_palette(accent=glass.look_accent(lk, glass.is_dark()))
        return _PALETTES.get(theme, _D)

    def _apply_theme(self):
        p = self._palette
        if glass.is_glass(self._theme):
            self._apply_glass_theme(p)
            return
        txt_style = f"""
            QTextEdit {{
                background: transparent;
                color: {p['text']};
                border: none;
                padding: 8px;
            }}
        """
        self.banner_area.setStyleSheet(txt_style)
        self.output.setStyleSheet(txt_style)
        self.input_field.setStyleSheet(f"""
            QLineEdit {{
                background-color: {p['input_bg']};
                color: {p['text']};
                border: none;
                border-top: 1px solid {p['border']};
                padding: 6px 10px;
                selection-background-color: {p['border']};
            }}
        """)
        self.setStyleSheet(f"background-color: {p['input_bg']};")

    def _apply_glass_theme(self, p: dict):
        # Transparent panes so the window's frosted glass shows through. Scoped by
        # object name so the colour doesn't stack up on every child widget.
        self.setObjectName("stTerminal")
        self.setStyleSheet(f"#stTerminal {{ background: transparent; }}")
        txt_style = f"""
            QTextEdit {{
                background: transparent;
                color: {p['text']};
                border: none;
                padding: 10px 12px;
                selection-background-color: {p['select']};
            }}
        """
        self.banner_area.setStyleSheet(txt_style)
        self.output.setStyleSheet(txt_style)
        self.input_field.setStyleSheet(f"""
            QLineEdit {{
                background: {p['input_bg']};
                color: {p['text']};
                border: 1px solid {p['border']};
                border-radius: 9px;
                padding: 7px 12px;
                selection-background-color: {p['select']};
            }}
            QLineEdit:focus {{ border: 1px solid {p['prompt']}; }}
        """)

    def set_theme(self, theme: str, keep_output: bool = False):
        self._theme = theme
        self._palette = self._palette_for(theme)
        self._apply_theme()
        self._configure_rays()
        self.update()
        if keep_output:
            self._render_banner()
        else:
            self._show_banner()  # re-render so text colors update (char format overrides stylesheet)

    def _show_banner(self):
        self._render_banner()
        self.output.clear()

    def _render_banner(self):
        self.banner_area.clear()
        cur = self.banner_area.textCursor()
        cur.movePosition(QTextCursor.End)
        self.banner_area.setTextCursor(cur)
        fmt = self.banner_area.currentCharFormat()
        fmt.setForeground(QColor(self._color("text")))
        self.banner_area.setCurrentCharFormat(fmt)
        self.banner_area.insertPlainText(_BANNER)

    # ── output helpers ────────────────────────────────────────────────────────

    def _color(self, kind: str) -> str:
        return self._palette.get(kind, self._palette["text"])

    def _write(self, text: str, color: str = ""):
        try:
            cur = self.output.textCursor()
            cur.movePosition(QTextCursor.End)
            self.output.setTextCursor(cur)
            fmt = self.output.currentCharFormat()
            fmt.setForeground(QColor(color or self._color("text")))
            self.output.setCurrentCharFormat(fmt)
            self.output.insertPlainText(text + "\n")
            sb = self.output.verticalScrollBar()
            sb.setValue(sb.maximum())
        except RuntimeError:
            pass  # widget was destroyed (e.g. app closed mid-download)

    # ── command handling ──────────────────────────────────────────────────────

    def _on_enter(self):
        raw = self.input_field.text().strip()
        if self._shell.is_running():
            # A command is running: the line is its input (e.g. an answer to y/n)
            self.input_field.clear()
            self._write(raw, self._color("info"))
            self._shell.send_input(raw)
            return
        if not raw:
            return
        self.input_field.clear()

        if not raw.startswith(">_/"):
            self._run_shell(raw)
            return

        if not (self._history and self._history[-1] == raw):
            self._history.append(raw)
        self._hist_idx = len(self._history)

        self._write(f"> {raw}", self._color("prompt"))

        result = self.processor.process_script(raw)

        action = result.action
        if action == "clear":
            self._show_banner()
            return
        if action == "switch_gui":
            if result.message:
                self._write(result.message, self._color("info"))
            self.switch_to_gui.emit()
            return
        if action == "exit":
            self._write(result.message, self._color("info"))
            self.exit_app.emit()
            return
        if action == "scan":
            self._write(result.message, self._color("info"))
            self._run_scan()
            return
        if action.startswith("theme_"):
            theme = action.split("_", 1)[1]
            self.set_theme(theme)
            self.theme_changed.emit(theme)
            return
        if action == "brew_install":
            self._install_homebrew()
            return
        if action == "youtube_download":
            self._write(result.message, self._color("info"))
            self._run_yt_download(result.data["url"])
            return

        if result.message:
            ink = self._color("text") if result.success else self._color("error")
            for line in result.message.splitlines():
                self._write(line, ink)

        self._write("")

    # ── shell commands ────────────────────────────────────────────────────────

    def _run_shell(self, command: str):
        if not (self._history and self._history[-1] == command):
            self._history.append(command)
        self._hist_idx = len(self._history)
        self._write(f"{self._shell.display_cwd()} $ {command}", self._color("prompt"))

        first = command.split()[0] if command.split() else ""
        if first in ("clear", "cls"):
            self._show_banner()
            return
        if IS_MAC and first == "brew":
            from core import homebrew
            if not homebrew.is_installed():
                self._write("Homebrew isn't installed yet.  Type  >_/brew:install  to install it "
                            "(or use Settings › Homebrew).", self._color("warn"))
                self._write("")
                return
        if needs_real_terminal(command):
            self._write(f"'{first}' needs a full terminal window — "
                        f"{self._shell.open_in_terminal(command)}", self._color("info"))
            self._write("")
            return
        self._shell_stopped = False
        self._shell.run(command)
        self.input_field.setPlaceholderText("running…  Ctrl+C stops it · Enter sends input")

    def _on_shell_output(self, text: str, is_err: bool):
        self._write(text, self._color("error") if is_err else self._color("text"))

    def _on_shell_finished(self, code: int):
        if self._shell_stopped:
            self._write("^C  stopped", self._color("warn"))
        elif code != 0:
            self._write(f"[exit {code}]", self._color("error"))
        self._write("")
        self.input_field.setPlaceholderText(
            "type a shell command (ls, cd, brew …)  or  >_/help:show")

    def open_folder(self, folder: str):
        """Make folder the shell's working folder (File Manager › Open in ST Terminal)."""
        if self._shell.is_running():
            self._write("A command is still running — the folder changes when it finishes.",
                        self._color("warn"))
            return
        if os.path.isdir(folder):
            self._shell.cwd = folder
            self._write(f"Now in  {self._shell.display_cwd()}", self._color("info"))
            self._write("")

    def _stop_shell(self):
        if self._shell.is_running():
            self._shell_stopped = True
            self._shell.stop()

    def _install_homebrew(self):
        from ui.homebrew_ui import install_homebrew
        install_homebrew(self, on_message=lambda ok, msg: (
            self._write(msg, self._color("success") if ok else self._color("error")),
            self._write("")))

    def _run_scan(self):
        try:
            self._write("Scanning registry, Start Menu and all user desktops…", self._color("info"))
            found = self.manager.scan_all()
            self._write(f"Found {len(found)} programs total.", self._color("info"))
            added = skipped = 0
            for name, path, cat in found:
                ok, _ = self.manager.add_app(name, path, cat)
                if ok:
                    added += 1
                else:
                    skipped += 1
            self._write(
                f"Imported {added} new apps. {skipped} already registered.",
                self._color("success"),
            )
        except Exception as exc:
            self._write(f"Scan error: {exc}", self._color("error"))
        self._write("")

    def _run_yt_download(self, url: str):
        if self._yt_workers:
            self._write("A download is already in progress. Please wait.", self._color("warn"))
            return

        pictures = os.path.join(os.path.expanduser("~"), "Pictures")
        os.makedirs(pictures, exist_ok=True)

        # Locate yt-dlp: next to the app binary when compiled, in tools/ in dev
        yt_name = "yt-dlp.exe" if IS_WINDOWS else "yt-dlp_macos" if IS_MAC else "yt-dlp"
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        exe_path = os.path.join(exe_dir, "tools", yt_name)
        if not os.path.exists(exe_path):
            exe_path = os.path.normpath(
                os.path.join(os.path.dirname(__file__), "..", "tools", yt_name)
            )
        if not os.path.exists(exe_path) and not IS_WINDOWS:
            import shutil
            exe_path = shutil.which("yt-dlp") or exe_path   # e.g. installed with Homebrew
        if os.path.exists(exe_path) and not IS_WINDOWS and not os.access(exe_path, os.X_OK):
            try:
                os.chmod(exe_path, 0o755)
            except OSError:
                pass

        worker = _YtWorker(url, pictures, exe_path)
        self._yt_workers.append(worker)

        def _on_progress(line: str):
            self._write(line, self._color("info"))

        def _on_done(success: bool, msg: str):
            ink = self._color("success") if success else self._color("error")
            self._write(msg, ink)
            self._write("")
            if worker in self._yt_workers:
                self._yt_workers.remove(worker)
            worker.deleteLater()

        worker.progress.connect(_on_progress)
        worker.finished.connect(_on_done)
        worker.start()

    # ── keyboard history navigation ───────────────────────────────────────────

    # ── background: theme colour and the light rays ──────────────────────────
    #
    # macOS: the rays are a Core Animation layer over the text area (core/mac_appkit.py
    # LightLayer); each frame only hands it a small new picture, the graphics chip scales and
    # blends it — the terminal itself is not repainted. Elsewhere (and if that layer can't be
    # made) the terminal paints them, at a frame rate that keeps within _RAYS_CPU_BUDGET.

    def _text_rect(self) -> QRect:
        """Where the banner and the output are: the part with the rays."""
        return self.banner_area.geometry().united(self.output.geometry())

    def _layer_on(self) -> bool:
        layer = self._rays_layer
        return self._rays is not None and layer is not None and layer.attached

    def paintEvent(self, event):
        p = QPainter(self)
        text = self._text_rect()
        if not glass.is_glass(self._theme):
            p.fillRect(self.rect(), _qcolor(self._palette["input_bg"]))   # around the input
        if (self._rays is not None and not self._layer_on()
                and text.width() > 0 and text.height() > 0):
            # one ready-made image (background + light): a plain copy, the cheapest draw
            frame = self._rays_frame(text.width(), text.height())
            p.setCompositionMode(QPainter.CompositionMode_Source if self._rays_opaque
                                 else QPainter.CompositionMode_SourceOver)
            p.drawImage(QRectF(text), frame)
        else:
            p.fillRect(text, _qcolor(self._palette["bg"]))
        p.end()

    @property
    def _rays_opaque(self) -> bool:
        return _qcolor(self._palette["bg"]).alpha() == 255

    def _rays_small_size(self, text: QRect):
        return max(64, text.width() // 3), max(32, text.height() // 3)

    def _rays_frame(self, w: int, h: int):
        """Background and light as one image at the terminal's size (not the Retina size:
        soft light needs no more), rendered at a third of that and scaled up once per step."""
        img = self._rays_img
        if img is not None and img.width() == w and img.height() == h:
            return img
        from PySide6.QtGui import QImage
        small = self._render_bg(max(64, int(w * self._rays.detail)),
                                max(32, int(h * self._rays.detail)))
        bg = _qcolor(self._palette["bg"])
        base = QImage(small.size(), QImage.Format_ARGB32_Premultiplied)
        base.fill(bg)
        q = QPainter(base)
        q.setOpacity(self._bg_opacity())
        q.setCompositionMode(QPainter.CompositionMode_SourceOver if self._rays_style.get("ink")
                             else QPainter.CompositionMode_Plus)
        q.drawImage(0, 0, small)
        q.end()
        img = self._rays_img = base.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        return img

    def _configure_rays(self):
        """Settings › Terminal › background (light rays / Prism / Side rays / none), and the
        theme's look of it."""
        from ui import light_rays
        key = self._theme
        if glass.is_glass(key):
            key = "glass_dark" if glass.is_dark() else "glass_light"
        kind, _motion = background_choice(self.manager.settings)
        style = _RAYS.get(key) if kind != "none" else None
        old = self._rays
        new = None
        if style is not None and kind in ("prism", "side_rays"):
            from ui import gl_background
            cls = gl_background.Prism if kind == "prism" else gl_background.SideRays
            if cls.available():
                new = cls(ink=bool(style.get("ink")))
            else:
                kind = "light_rays"             # no OpenGL here: the light rays instead
        if style is not None and new is None:
            params = {k: v for k, v in style.items() if k not in ("opacity", "ink")}
            if style.get("ink"):
                params["glow"] = 0.25           # a dark glow would smudge the top lines
            else:
                params["glow"] = 0.35           # softer than the original: text sits on top
            params.setdefault("speed", 0.7)
            new = light_rays.LightRays(**params)
        if new is not None and old is not None:
            new.take_state(old)                 # same background: carry on, no second intro
        self._rays = new
        self._rays_kind = kind if new is not None else "none"
        self._rays_style = style or {}
        self._rays_img = None
        self._rays_cost = 0.0
        self._apply_layer_look()
        self._sync_rays()
        self.update()

    def _bg_opacity(self) -> float:
        pair = _GL_OPACITY.get(self._rays_kind)
        if pair is None:
            return self._rays_style.get("opacity", 0.5)
        return pair[1] if self._rays_style.get("ink") else pair[0]

    def _render_bg(self, w: int, h: int):
        """A frame of the background; if the graphics chip fails, switch to the light rays."""
        try:
            return self._rays.render(w, h)
        except Exception as exc:
            print(f"[terminal background] {exc} — using the light rays", file=sys.stderr)
            self.manager.settings["terminal_background"] = "light_rays"
            self._configure_rays()
            return self._rays.render(w, h)

    def reload_background(self, *_):
        """Settings › Terminal changed (saved by the caller)."""
        self._configure_rays()

    def set_light_rays(self, on: bool):
        """Turn the background on (light rays) or off (saved by the caller)."""
        self.manager.settings["terminal_background"] = "light_rays" if on else "none"
        self.manager.settings["terminal_rays"] = bool(on)
        self._configure_rays()

    def refresh_light_rays(self):
        """Performance mode / Animations changed: move or hold still accordingly."""
        self._sync_rays()

    # macOS layer

    def _ensure_layer(self) -> bool:
        if not IS_MAC or QApplication.platformName() != "cocoa":
            return False
        if self._rays_layer is None:
            from core import mac_appkit
            self._rays_layer = mac_appkit.LightLayer()
        if not self._rays_layer.attached:
            win = self.window()
            if not win.isVisible() or not self._rays_layer.attach(int(win.winId())):
                return False
            self._apply_layer_look()
            self.update()                       # from now on the terminal paints no rays
        return True

    def _apply_layer_look(self):
        layer = self._rays_layer
        if layer is None or not layer.attached:
            return
        if self._rays is None:
            layer.set_visible(False)
            return
        layer.set_look(self._bg_opacity(),
                       additive=not self._rays_style.get("ink"))

    def _update_layer(self, fade: float = 0.0):
        """Keep the layer over the text area and give it the current frame (a quarter of the
        size: the graphics chip scales the soft light up smoothly)."""
        text = self._text_rect()
        if text.width() <= 0 or text.height() <= 0:
            return
        top_left = self.mapTo(self.window(), text.topLeft())
        self._rays_layer.set_frame(top_left.x(), top_left.y(), text.width(), text.height())
        self._rays_layer.set_image(
            self._render_bg(max(48, int(text.width() * self._rays.detail)),
                            max(24, int(text.height() * self._rays.detail))), fade)

    # moving or holding still

    def _rays_should_move(self) -> bool:
        from ui import perf_mode
        app = QApplication.instance()
        return (self._rays is not None and self.isVisible()
                and not (self.window().windowState() & Qt.WindowMinimized)
                and app is not None and app.applicationState() == Qt.ApplicationActive
                and perf_mode.animations_on(self.manager.settings)
                and rays_mode(self.manager.settings) == "animated")

    def _sync_rays(self):
        from ui import perf_mode
        if (self._rays is not None and self._rays.opening < 1.0
                and (not perf_mode.animations_on(self.manager.settings)
                     or rays_mode(self.manager.settings) != "animated")):
            self._rays.opening = 1.0            # a still frame: show it complete
            self._rays_img = None
        shown = self._rays is not None and self.isVisible()
        if shown and self._ensure_layer():
            self._update_layer()                # the current (or still) frame
            self._rays_layer.set_visible(True)
        elif self._rays_layer is not None and self._rays_layer.attached:
            self._rays_layer.set_visible(False)
        if self._rays_should_move():
            if not self._rays_timer.isActive():
                self._rays_clock = time.monotonic()
                self._rays_timer.start()
        else:
            self._rays_timer.stop()
            self.update(self._text_rect())

    def _rays_tick(self):
        if not self._rays_should_move():
            self._rays_timer.stop()
            return
        now = time.monotonic()
        dt, self._rays_clock = now - self._rays_clock, now
        text = self._text_rect()
        self._rays.step(dt, None)               # smooth motion only: it never follows the mouse
        self._rays_img = None
        # Draw the frame right away so it can be timed, then pick the frame rate that keeps
        # the rays within the CPU budget
        t0 = time.perf_counter()
        layer = self._layer_on()
        if layer:
            self._update_layer(fade=self._rays_timer.interval() / 1000.0)
        else:
            self.repaint(text)
        cost = (time.perf_counter() - t0) * 1000.0
        self._rays_cost = cost if self._rays_cost == 0.0 else self._rays_cost * 0.85 + cost * 0.15
        fastest = 1000 / (getattr(self._rays, "fps", _RAYS_LAYER_FPS) if layer else _RAYS_MAX_FPS)
        interval = int(max(fastest, min(1000 / _RAYS_MIN_FPS, self._rays_cost / _RAYS_CPU_BUDGET)))
        if abs(interval - self._rays_timer.interval()) > 4:
            self._rays_timer.setInterval(interval)

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_rays()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._rays_timer.stop()
        if self._rays_layer is not None and self._rays_layer.attached:
            self._rays_layer.set_visible(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rays_img = None
        if self._layer_on() and self.isVisible():
            self._update_layer()

    def eventFilter(self, obj, event):
        if obj is self.input_field and event.type() == QEvent.KeyPress:
            key = event.key()
            # Ctrl+C (the Control key, also on a Mac keyboard) stops the running command
            mods = event.modifiers()
            ctrl = (mods & Qt.MetaModifier) if IS_MAC else (mods & Qt.ControlModifier)
            if key == Qt.Key_C and ctrl and self._shell.is_running():
                self._stop_shell()
                return True
            if key == Qt.Key_Up:
                if self._hist_idx > 0:
                    self._hist_idx -= 1
                    self.input_field.setText(self._history[self._hist_idx])
                return True
            if key == Qt.Key_Down:
                if self._hist_idx < len(self._history) - 1:
                    self._hist_idx += 1
                    self.input_field.setText(self._history[self._hist_idx])
                else:
                    self._hist_idx = len(self._history)
                    self.input_field.clear()
                return True
        return super().eventFilter(obj, event)

    def focus_input(self):
        self.input_field.setFocus()
