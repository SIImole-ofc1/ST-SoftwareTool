"""Section changes that move (Mac and Windows), after React Bits' PillNav with
hoverEffect="glide", indicator="pill", bounce=0.47:

  * a pill glides under the tab row to the section the mouse is over and rests on the current
    one; its leading edge runs ahead and the trailing edge catches up (it stretches, squashes
    a little and overshoots as it settles), and it gives slightly while pressed
  * a small bar under the current section springs to the new one, stretching with its speed
  * the new section's page slides in from the side you moved toward and fades in

install_all(widget) equips every tab row (QTabWidget) inside `widget`; set_enabled(False)
turns it off. With the system's "reduce motion" on, things jump into place instead.

In the Liquid Glass theme (set_liquid) the pill is a drop of glass instead — a lens with a
bright rim and a sheen that magnifies the section names it passes over — and it is shown even
with the animations off (it then jumps instead of gliding).
"""
from __future__ import annotations

import math
import time
import weakref
from typing import Optional

import shiboken6
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QTabWidget, QWidget

from ui import scroll_fx

ENABLED = True
LIQUID = False          # Liquid Glass theme: the pill is a magnifying glass bubble (lens)
LENS_ZOOM = 1.15        # how much it magnifies the tab name at most (Settings › Glass Look)
LENS_BUBBLE = 0.5       # how roomy the bubble is around the name, 0–1 (Settings › Glass Look)
BOUNCE = 0.25           # how much the pill / bubble overshoots (calm: a little)
STRETCH = 0.35          # how much its leading edge runs ahead
GLIDE_K = 240.0         # spring stiffness of the glide (lower = calmer, slower)
DOT_K = 220.0
HOVER_DWELL_MS = 140    # it follows the pointer only once it rests on a tab this long
PAGE_MS = 240
PAGE_SHIFT = 16

_ALL = weakref.WeakSet()
_hooked_quit = False


def set_enabled(on: bool) -> None:
    global ENABLED
    ENABLED = bool(on)
    for fx in list(_ALL):
        fx.finish_page()
        fx.glide.update()


def set_liquid(on: bool, bubble: float = 0.5, zoom: float = 1.15) -> None:
    global LIQUID, LENS_BUBBLE, LENS_ZOOM
    new = (bool(on), round(bubble, 3), round(zoom, 3))
    if (LIQUID, LENS_BUBBLE, LENS_ZOOM) == new:
        return
    LIQUID, LENS_BUBBLE, LENS_ZOOM = new
    for fx in list(_ALL):
        if fx.alive():
            fx.lens_img = None
            fx._start()
            fx.glide.update()


def _shutdown() -> None:
    for fx in list(_ALL):
        fx.detach()


def install_all(root: QWidget) -> None:
    global _hooked_quit
    app = QApplication.instance()
    if app is not None and not _hooked_quit:
        app.aboutToQuit.connect(_shutdown)
        _hooked_quit = True
    for tabs in ([root] if isinstance(root, QTabWidget) else []) + root.findChildren(QTabWidget):
        if getattr(tabs, '_st_nav', None) is None:
            tabs._st_nav = _TabFx(tabs)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


class _Glide(QWidget):
    """Painted over the tab row; never takes the mouse."""

    def __init__(self, fx: '_TabFx'):
        super().__init__(fx.bar)
        self.fx = fx
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)

    def paintEvent(self, _event) -> None:
        if ENABLED or LIQUID:
            self.fx.paint(self)


class _Cover(QWidget):
    """Over the pages during a change: the old page fading out, the new one sliding in — two
    pictures, so nothing has to be laid out or painted again while it moves. Clicks go through
    to the real page underneath."""

    def __init__(self, tabs: QTabWidget):
        super().__init__(tabs)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        # It paints every pixel itself, so Qt doesn't repaint the page under it each frame
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.old: Optional[QPixmap] = None
        self.new: Optional[QPixmap] = None
        self.t = 1.0
        self.dx = 0.0
        self.hide()

    def paintEvent(self, _event) -> None:
        if self.new is None:
            return
        e = 1 - (1 - self.t) ** 4                       # ease out
        p = QPainter(self)
        win = self.window()
        backdrop = getattr(win, 'paint_glass_backdrop', None)
        if win.testAttribute(Qt.WA_TranslucentBackground):
            # macOS Glass: the window is see-through, the desktop's blur shows behind the pages
            # — under the window's tint, painted again here (or the pages would flash untinted)
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.fillRect(self.rect(), Qt.transparent)
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
            if backdrop is not None:
                backdrop(p, self)
        elif backdrop is None or not backdrop(p, self):
            # (Windows Glass: the window's own frosted backdrop is painted under the pages — a
            # plain fill would be the Glass theme's transparent colour, which shows as black)
            p.fillRect(self.rect(), self.palette().window().color())
        if self.old is not None and e < 1:
            p.setOpacity(1 - e)
            p.drawPixmap(QPointF(-self.dx * 0.35 * e, 0), self.old)
        p.setOpacity(min(1.0, self.t * 1.6))
        p.drawPixmap(QPointF(self.dx * (1 - e), 0), self.new)


class _TabFx(QObject):
    def __init__(self, tabs: QTabWidget):
        super().__init__(tabs)
        # (before the event filter is installed: it reads them)
        self.lens_img: Optional[QPixmap] = None  # Liquid Glass: the tab row, for the lens
        self._lens_stale = True                  # … to be pictured again on the next frame
        self._picturing = False
        self._pending_hover = -1
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(HOVER_DWELL_MS)
        self._hover_timer.timeout.connect(self._apply_hover)
        self.tabs = tabs
        self.bar = tabs.tabBar()
        self.bar.setMouseTracking(True)
        self.bar.installEventFilter(self)
        self.glide = _Glide(self)
        self.glide.setGeometry(self.bar.rect())
        self.glide.show()                     # children added to a shown parent start hidden
        self.glide.raise_()
        self.s = dict(x0=0.0, x1=0.0, v0=0.0, v1=0.0, alpha=0.0, pop=1.0, press=1.0, pv=0.0,
                      dot=0.0, dv=0.0, dalpha=0.0, hover=-1, pressing=False)
        self.prev = tabs.currentIndex()
        self.page = None            # start time of the page change running now
        self.cover = _Cover(tabs)
        self._detached = False
        self._last = time.monotonic()
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self._drawn = QRect()                   # where the pill / dot were last painted
        tabs.currentChanged.connect(self._changed)
        _ALL.add(self)
        self._start()

    def alive(self) -> bool:
        return not self._detached and shiboken6.isValid(self.tabs) and shiboken6.isValid(self.bar)

    def detach(self) -> None:
        self._detached = True
        self.timer.stop()
        try:
            self.bar.removeEventFilter(self)
        except RuntimeError:
            pass

    # events -------------------------------------------------------------------

    def eventFilter(self, obj, event) -> bool:
        if self._picturing:
            return False                 # events sent while the lens pictures the row
        kind = event.type()
        if kind == QEvent.MouseMove:
            hover = self.bar.tabAt(event.position().toPoint())
            if hover != self.s['hover']:
                # follow the pointer only once it rests on a tab: sweeping across the row
                # doesn't drag the pill / bubble along (calmer)
                self._pending_hover = hover
                self._hover_timer.start()
            else:
                self._hover_timer.stop()
        elif kind in (QEvent.Leave, QEvent.Hide):
            self._hover_timer.stop()
            self.s['hover'] = -1
            self.s['pressing'] = False
            self._start()
        elif kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self._hover_timer.stop()
            self.s['hover'] = self.bar.tabAt(event.position().toPoint())   # a click: right away
            self.s['pressing'] = True
            self._start()
        elif kind == QEvent.MouseButtonRelease:
            self.s['pressing'] = False
            self._start()
        elif kind in (QEvent.Resize, QEvent.LayoutRequest, QEvent.Show):
            self.glide.setGeometry(self.bar.rect())
            self.glide.raise_()
            self._start()
        elif LIQUID and kind in (QEvent.StyleChange, QEvent.FontChange, QEvent.PaletteChange):
            QTimer.singleShot(0, self._restart)         # the lens shows the names restyled
        return False

    def _restart(self) -> None:
        if self.alive():
            self._start()

    def _apply_hover(self) -> None:
        if self.alive() and self.s['hover'] != self._pending_hover:
            self.s['hover'] = self._pending_hover
            self._start()

    # page change --------------------------------------------------------------

    def _changed(self, index: int) -> None:
        if not self.alive():
            return
        old_index, self.prev = self.prev, index
        direction = 1 if index > old_index else -1
        self.finish_page()
        self._start()
        page = self.tabs.widget(index)
        old = self.tabs.widget(old_index) if 0 <= old_index < self.tabs.count() else None
        if not ENABLED or scroll_fx.REDUCED or page is None or not self.tabs.isVisible():
            return
        stack = page.parentWidget()
        if stack is None or page.width() < 2:
            return
        # one picture of each page (the old one still has its size and contents)
        self.cover.old = old.grab() if old is not None and old.size() == page.size() else None
        self.cover.new = page.grab()
        self.cover.dx = direction * PAGE_SHIFT
        self.cover.t = 0.0
        self.cover.setGeometry(stack.geometry().translated(0, 0) if stack.parentWidget() is self.tabs
                               else page.geometry())
        self.cover.show()
        self.cover.raise_()
        self.page = time.monotonic()

    def finish_page(self) -> None:
        if self.page is None:
            return
        self.page = None
        if shiboken6.isValid(self.cover):
            self.cover.hide()
            self.cover.old = self.cover.new = None

    def _step_page(self) -> bool:
        t = (time.monotonic() - self.page) * 1000 / PAGE_MS
        if t >= 1:
            self.finish_page()
            return False
        self.cover.t = t
        self.cover.update()
        return True

    # the pill and the dot -------------------------------------------------------

    def _rect(self, index: int) -> Optional[QRectF]:
        if index < 0 or index >= self.bar.count():
            return None
        r = self.bar.tabRect(index)
        return QRectF(r) if not r.isEmpty() else None

    def _glide_index(self) -> int:
        return self.s['hover'] if self.s['hover'] >= 0 else self.bar.currentIndex()

    def _step(self, dt: float) -> bool:
        s = self.s
        reduce = scroll_fx.REDUCED or not ENABLED
        busy = False
        zeta = 1 - 0.55 * BOUNCE
        target = self._rect(self._glide_index())
        if target is not None:
            t0, t1 = target.left(), target.right()
            if s['alpha'] < 0.02:
                s.update(x0=t0, x1=t1, v0=0.0, v1=0.0, pop=0.9)
            if reduce:
                s.update(x0=t0, x1=t1, v0=0.0, v1=0.0)
            else:
                base = GLIDE_K
                direction = math.copysign(1, (t0 + t1) / 2 - (s['x0'] + s['x1']) / 2) \
                    if abs((t0 + t1) / 2 - (s['x0'] + s['x1']) / 2) > 0.01 else 0
                lead, trail = base * (1 + 0.9 * STRETCH), base * (1 - 0.5 * STRETCH)
                k0 = lead if direction < 0 else trail if direction > 0 else base
                k1 = lead if direction > 0 else trail if direction < 0 else base
                steps = max(1, math.ceil(dt / (1 / 240)))
                h = dt / steps
                for _ in range(steps):
                    s['v0'] += (-k0 * (s['x0'] - t0) - 2 * zeta * math.sqrt(k0) * s['v0']) * h
                    s['x0'] += s['v0'] * h
                    s['v1'] += (-k1 * (s['x1'] - t1) - 2 * zeta * math.sqrt(k1) * s['v1']) * h
                    s['x1'] += s['v1'] * h
            s['alpha'] += (1 - s['alpha']) * (1 if reduce else 1 - math.exp(-dt / 0.06))
            busy |= (abs(s['x0'] - t0) > 0.05 or abs(s['x1'] - t1) > 0.05 or abs(s['v0']) > 0.5
                     or abs(s['v1']) > 0.5 or s['alpha'] < 0.999)
        else:
            s['alpha'] += (0 - s['alpha']) * (1 if reduce else 1 - math.exp(-dt / 0.07))
            busy |= s['alpha'] > 0.002
        s['pop'] += (1 - s['pop']) * (1 if reduce else 1 - math.exp(-dt / 0.09))
        busy |= abs(1 - s['pop']) > 0.001
        press_to = 0.97 if s['pressing'] else 1.0           # gives a little, softly
        if reduce:
            s['press'], s['pv'] = press_to, 0.0
        else:
            s['pv'] += (-420 * (s['press'] - press_to) - 36 * s['pv']) * dt
            s['press'] += s['pv'] * dt
        busy |= abs(s['press'] - press_to) > 0.0005 or abs(s['pv']) > 0.01

        active = self._rect(self.bar.currentIndex())
        if active is not None:
            center = active.center().x()
            if s['dalpha'] < 0.02:
                s['dot'], s['dv'] = center, 0.0
            if reduce:
                s['dot'], s['dv'] = center, 0.0
            else:
                k = DOT_K
                steps = max(1, math.ceil(dt / (1 / 240)))
                h = dt / steps
                for _ in range(steps):
                    s['dv'] += (-k * (s['dot'] - center) - 2 * (1 - 0.5 * BOUNCE) * math.sqrt(k) * s['dv']) * h
                    s['dot'] += s['dv'] * h
            s['dalpha'] += (1 - s['dalpha']) * (1 if reduce else 1 - math.exp(-dt / 0.1))
            busy |= abs(s['dot'] - center) > 0.05 or abs(s['dv']) > 0.5 or s['dalpha'] < 0.999
        return busy

    def _lens_geometry(self) -> Optional[tuple]:
        """Liquid Glass: (rect, zoom) of the bubble as it is drawn now — used for painting it
        and for repainting where it was, so no edge of it is ever left behind."""
        s = self.s
        target = self._rect(self._glide_index())
        if s['alpha'] <= 0.01 or target is None:
            return None
        width = max(0.0, s['x1'] - s['x0'])
        scale = s['press'] * s['pop']
        squash = 1 - _clamp((width / max(target.width(), 1) - 1) * 0.3, 0, 0.14)
        cx = (s['x0'] + s['x1']) / 2
        cy = target.center().y()
        h = (target.height() - 4) * (0.80 + 0.20 * LENS_BUBBLE) * scale * squash
        # The name must fit inside the bubble: never narrower than the name with some room,
        # and the name is magnified only as far as it still fits (tight tabs: not)
        name = self._name_width(self._glide_index())
        pad = max(5.0, h * (0.22 + 0.16 * LENS_BUBBLE))
        w = max(width * scale - 2, name + 2 * pad)
        zoom = max(1.0, min(LENS_ZOOM, (w - 2 * pad) / max(1.0, name)))
        return QRectF(cx - w / 2, cy - h / 2, w, h), zoom

    def _areas(self) -> QRect:
        """Where the pill and the dot are now (tab-bar coordinates, with room for the pen)."""
        s, area = self.s, QRect()
        target = self._rect(self._glide_index())
        lens = self._lens_geometry() if LIQUID else None
        if lens is not None:
            # the whole bubble with its shadow and rim (it can be wider than the pill)
            area = lens[0].adjusted(-8, -6, 8, 8).toAlignedRect()
        elif s['alpha'] > 0.01 and target is not None:
            area = QRect(int(s['x0']) - 12, int(target.top()) - 6,
                         int(s['x1'] - s['x0']) + 24, int(target.height()) + 12)
        active = self._rect(self.bar.currentIndex())
        if s['dalpha'] > 0.01 and active is not None:
            w = 16 * 3.2 + 8
            area = area.united(QRect(int(s['dot'] - w / 2), int(active.bottom()) - 6, int(w), 10))
        return area

    def _repaint(self) -> None:
        now = self._areas()
        area = self._drawn.united(now) if not self._drawn.isNull() else now
        self._drawn = now
        self.glide.update(area if not area.isNull() else self.glide.rect())

    def _name_width(self, index: int) -> float:
        """Width of a tab's name (and icon) as the tab row draws it."""
        if index < 0 or index >= self.bar.count():
            return 0.0
        w = float(self.bar.fontMetrics().horizontalAdvance(self.bar.tabText(index).replace('&&', '&')))
        if not self.bar.tabIcon(index).isNull():
            w += self.bar.iconSize().width() + 4
        return w

    def _render_bar(self) -> None:
        """Liquid Glass: a picture of the tab row (without the lens) for the lens to magnify.
        Only from the frame timer, never while an event is being handled: picturing a row can
        make Qt send it resize / layout events, which must not start another picture."""
        if not LIQUID or not self.alive():
            self.lens_img = None
            return
        if self._picturing or not self.bar.isVisible() or self.bar.width() < 1:
            return                        # (a hidden row is pictured when it is shown)
        self._picturing = True
        try:
            dpr = self.bar.devicePixelRatioF()
            img = QPixmap(round(self.bar.width() * dpr), round(self.bar.height() * dpr))
            img.setDevicePixelRatio(dpr)
            img.fill(Qt.transparent)
            self.bar.render(img, QPoint(), QRegion(), QWidget.RenderFlag(0))   # not its children
            self.lens_img = img
            self._lens_stale = False
        finally:
            self._picturing = False

    def _paint_lens(self, p: QPainter, rect: QRectF, alpha: float, accent: QColor,
                    dark: bool, zoom: float = LENS_ZOOM) -> None:
        """A drop of glass: soft shadow, a clear body that magnifies the names under it, a
        sheen on top, light caught at the bottom and a bright rim."""
        r = rect.height() / 2
        body = QPainterPath()
        body.addRoundedRect(rect, r, r)
        p.setPen(Qt.NoPen)
        for i, a in enumerate((0.10, 0.06, 0.03)):                 # shadow
            sh = QPainterPath()
            grow = 0.8 + i * 1.1
            sh.addRoundedRect(rect.adjusted(-grow, 1.2 - grow + i * 0.6, grow, 1.6 + grow + i * 0.6),
                              r + grow, r + grow)
            p.fillPath(sh, QColor(0, 0, 0, round(255 * a * alpha * (2.2 if dark else 1.0))))
        g = QLinearGradient(rect.topLeft(), rect.bottomLeft())     # the glass itself
        if dark:
            base = QColor(78, 78, 86)
            stops = ((0, 0.90), (0.5, 0.82), (1, 0.88))
        else:
            base = QColor(255, 255, 255)
            stops = ((0, 0.90), (0.5, 0.78), (1, 0.86))
        for pos, a in stops:
            c = QColor(base)
            c.setAlphaF(a * alpha)
            g.setColorAt(pos, c)
        p.fillPath(body, g)
        tint = QColor(accent)
        tint.setAlphaF(0.10 * alpha)
        p.fillPath(body, tint)
        if self.lens_img is not None:                              # what is under it, magnified
            p.save()
            p.setClipPath(body)
            p.setOpacity(alpha)
            c = rect.center()
            p.translate(c)
            p.scale(zoom, zoom)
            p.translate(-c)
            p.drawPixmap(QPointF(0, 0), self.lens_img)
            p.restore()
        sheen = QPainterPath()                                     # the sheen on top
        top = rect.adjusted(2, 1.5, -2, -rect.height() * 0.52)
        sheen.addRoundedRect(top, top.height() / 2, top.height() / 2)
        sg = QLinearGradient(top.topLeft(), top.bottomLeft())
        sg.setColorAt(0, QColor(255, 255, 255, round((150 if dark else 200) * alpha)))
        sg.setColorAt(1, QColor(255, 255, 255, 0))
        p.fillPath(sheen, sg)
        caustic = QLinearGradient(rect.left(), 0, rect.right(), 0)  # light caught at the bottom
        for pos, a in ((0, 0.0), (0.5, 0.55), (1, 0.0)):
            c = QColor(accent).lighter(160)
            c.setAlphaF(a * alpha)
            caustic.setColorAt(pos, c)
        p.setPen(QPen(caustic, 1.6))
        p.setBrush(Qt.NoBrush)
        p.drawArc(rect.adjusted(r * 0.6, rect.height() * 0.35, -r * 0.6, -1.2), -20 * 16, -140 * 16)
        rim = QLinearGradient(rect.topLeft(), rect.bottomRight())    # the bright rim
        rim.setColorAt(0, QColor(255, 255, 255, round(250 * alpha)))
        rim.setColorAt(0.45, QColor(255, 255, 255, round((40 if dark else 70) * alpha)))
        rim.setColorAt(1, QColor(255, 255, 255, round(200 * alpha)))
        p.setPen(QPen(rim, 1.3))
        p.drawRoundedRect(rect.adjusted(0.6, 0.6, -0.6, -0.6), r - 0.6, r - 0.6)
        edge = QColor(0, 0, 0, round((70 if dark else 28) * alpha))   # the edge bends the light
        p.setPen(QPen(edge, 0.8))
        p.drawRoundedRect(rect.adjusted(-0.4, -0.4, 0.4, 0.4), r + 0.4, r + 0.4)

    def paint(self, widget: QWidget) -> None:
        s = self.s
        accent = widget.palette().highlight().color()
        p = QPainter(widget)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        target = self._rect(self._glide_index())
        if LIQUID:                       # the bubble only (no pill, no dot)
            lens = self._lens_geometry()
            if lens is not None:
                dark = widget.palette().windowText().color().lightness() > 128
                self._paint_lens(p, lens[0], s['alpha'], accent, dark, lens[1])
            return
        if s['alpha'] > 0.01 and target is not None:
            width = max(0.0, s['x1'] - s['x0'])
            scale = s['press'] * s['pop']
            squash = 1 - _clamp((width / max(target.width(), 1) - 1) * 0.3, 0, 0.14)
            cx = (s['x0'] + s['x1']) / 2
            cy = target.center().y()
            w = width * scale - 6
            h = (target.height() - 8) * scale * squash
            rect = QRectF(cx - w / 2, cy - h / 2, w, h)
            fill = QColor(accent)
            fill.setAlphaF(0.20 * s['alpha'])
            line = QColor(accent).lighter(140)
            line.setAlphaF(0.55 * s['alpha'])
            p.setBrush(fill)
            p.setPen(QPen(line, 1.2))
            p.drawRoundedRect(rect, h / 2, h / 2)
        active = self._rect(self.bar.currentIndex())
        if s['dalpha'] > 0.01 and active is not None:
            pull = _clamp(abs(s['dv']) / 700, 0, 2.2)
            w = 16 * (1 + pull)
            dot = QColor(accent)
            dot.setAlphaF(s['dalpha'])
            p.setPen(Qt.NoPen)
            p.setBrush(dot)
            p.drawRoundedRect(QRectF(s["dot"] - w / 2, active.bottom() - 2.5, w, 3), 1.5, 1.5)

    # driver -------------------------------------------------------------------

    def _start(self) -> None:
        self._lens_stale = True           # (pictured on the next frame, see _render_bar)
        if not self.timer.isActive():
            self._last = time.monotonic()
            self.timer.start()

    def _tick(self) -> None:
        if not self.alive():
            self.timer.stop()
            return
        now = time.monotonic()
        dt = min(0.05, now - self._last) or 1 / 60
        self._last = now
        busy = self._step(dt)
        if LIQUID and (busy or self._lens_stale):
            self._render_bar()                  # the names under the lens may have changed
        if self.page is not None:
            busy |= self._step_page()
        self._repaint()
        if not busy:
            self.timer.stop()
