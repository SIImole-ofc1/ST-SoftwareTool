"""Light rays behind the Terminal — after React Bits' LightRays (a WebGL shader), drawn with Qt.

A beam of light shafts falls from just above the top edge:
- the shafts are a conical gradient around the light source whose stops follow the same
  sum-of-sines pattern as the original shader, so they drift and shimmer over time;
- a drifting angular "haze" breaks them up a little, like dust in the air;
- a radial gradient fades them with distance, and grows them in when the terminal first
  appears ("intro");
- the light cools toward blue as it travels ("atmosphere"), with a soft glow at the source;
- the beam turns a little toward the mouse. There is no click effect.

It is rendered small (about a third of the size) and drawn scaled up, so it costs little.
TerminalWidget decides when it moves (not while hidden, in the background or in Performance
mode — then it shows a still frame).
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QConicalGradient, QImage, QPainter, QRadialGradient


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else hi if v > hi else v


def _smoothstep(e0: float, e1: float, x: float) -> float:
    if e1 == e0:
        return 1.0 if x >= e1 else 0.0
    t = _clamp((x - e0) / (e1 - e0))
    return t * t * (3.0 - 2.0 * t)


def _smoother(t: float) -> float:
    x = _clamp(t)
    return x * x * x * (x * (x * 6.0 - 15.0) + 10.0)


def _rgb(color: str):
    c = QColor(color)
    return (c.redF(), c.greenF(), c.blueF()) if c.isValid() else (1.0, 1.0, 1.0)


_WHITE = [QColor(255, 255, 255, a) for a in range(256)]   # white at every brightness, made once


class LightRays:
    """State and drawing of the rays. step() advances them, render() draws a frame."""

    detail = 0.25        # rendered at a quarter of the size (soft light: scaled up smoothly)
    fps = 8              # macOS: new frames a second, cross-faded by the graphics chip

    def __init__(self, color: str = '#ffffff', speed: float = 1.0, spread: float = 0.5,
                 length: float = 3.0, density: float = 1.0, sharpness: float = 0.35,
                 glow: float = 0.6, haze: float = 0.25, atmosphere: float = 1.0,
                 intensity: float = 1.0, fade: float = 1.0, saturation: float = 1.0,
                 influence: float = 0.1, intro: bool = True, stops: int = 360):
        self.color = _rgb(color)
        self.speed = max(0.0, speed)
        self.spread = max(0.001, spread)
        self.length = max(0.01, length)
        self.density = _clamp(density, 0.1, 6.0)
        self.sharpness = _clamp(sharpness)
        self.glow = max(0.0, glow)
        self.haze = _clamp(haze)
        self.atmosphere = _clamp(atmosphere)
        self.intensity = max(0.0, intensity)
        self.fade = max(0.01, fade)
        self.saturation = max(0.0, saturation)
        self.influence = _clamp(influence)
        self.stops = max(36, int(stops))
        self.time = 0.0
        self.opening = 0.0 if intro else 1.0          # 0 → 1 while the rays grow in
        self.aim = [0.5, 0.5]                         # where the beam points (eases to the mouse)

    _dir_cache: dict = {}

    @classmethod
    def _dirs(cls, n: int):
        """Where each of the n + 1 gradient stops points on screen (y down), made once."""
        dirs = cls._dir_cache.get(n)
        if dirs is None:
            dirs = cls._dir_cache[n] = [(math.cos(math.tau * i / n), -math.sin(math.tau * i / n))
                                        for i in range(n + 1)]
        return dirs

    def take_state(self, other) -> None:
        """Carry on from another instance (theme changed): same moment, no second intro."""
        if isinstance(other, LightRays):
            self.time, self.opening, self.aim = other.time, other.opening, list(other.aim)

    def step(self, dt: float, pointer=None) -> None:
        """Advance by dt seconds. pointer: the mouse as (x, y) fractions of the area, or None."""
        dt = _clamp(dt, 0.0, 0.05)
        self.time += dt * self.speed
        if self.opening < 1.0:
            self.opening = min(1.0, self.opening + dt / 1.8)
        tx, ty = pointer if pointer is not None else (0.5, 0.5)
        k = 1.0 - math.exp(-dt / 0.2) if dt > 0 else 0.0
        self.aim[0] += (tx - self.aim[0]) * k
        self.aim[1] += (ty - self.aim[1]) * k

    def _tint(self, near: float):
        """The light's colour at a distance: warm white near the source, cooler and dimmer
        far away (atmosphere), then saturation and the chosen colour."""
        a = self.atmosphere
        base = [0.9 * (1 - a) + (b + near * m) * a for b, m in ((0.1, 0.8), (0.3, 0.6), (0.5, 0.5))]
        gray = 0.299 * base[0] + 0.587 * base[1] + 0.114 * base[2]
        return [max(0.0, gray + (c - gray) * self.saturation) * k
                for c, k in zip(base, self.color)]

    def render(self, w: int, h: int) -> QImage:
        """The light for an area of w × h pixels (premultiplied ARGB; draw it scaled up)."""
        w, h = max(1, int(w)), max(1, int(h))
        img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
        sx, sy = 0.5 * w, -0.2 * h                     # the source: above the top edge
        reach = float(max(w, h))
        dx, dy = 0.0, 1.0                               # straight down …
        if self.influence > 0:                          # … turned a little toward the mouse
            mx, my = self.aim[0] * w - sx, self.aim[1] * h - sy
            ml = math.hypot(mx, my) or 1.0
            bx, by = dx + (mx / ml - dx) * self.influence, dy + (my / ml - dy) * self.influence
            bl = math.hypot(bx, by) or 1.0
            dx, dy = bx / bl, by / bl
        t, dens = self.time, self.density
        edge = 0.5 + (0.08 - 0.5) * self.sharpness

        eased = 1.0 - (1.0 - self.opening) ** 3
        intro_x, intro_y = eased * 2.6, _smoother(self.opening / 0.5)

        def reveal(depth: float) -> float:
            return self.intensity * intro_y * (1.0 - _smoothstep(intro_x - 0.35, intro_x, depth))

        p = QPainter(img)
        # 1. the shafts: brightness by direction around the source (the hot loop: kept lean —
        #    directions and colours are made once, the maths is written out)
        n = self.stops
        dirs = self._dirs(n)
        white = _WHITE
        sin, cos, atan2, floor = math.sin, math.cos, math.atan2, math.floor
        inv_spread = 1.0 / self.spread
        sharp, haze = self.sharpness, self.haze
        lo, hi = 0.62 - edge, 0.62 + edge
        span = hi - lo
        ta, tb = t * 1.5, t * 1.1
        ka, kb, kc, kd = 36.2214 * dens, 21.11349 * dens, 22.3991 * dens, 18.0234 * dens
        hz = t * 0.035
        stops = []
        append = stops.append
        for i in range(n + 1):
            vx, vy = dirs[i]
            c = vx * dx + vy * dy                       # cos of the angle to the beam
            if c <= 0.0:
                append((i / n, white[0]))
                continue
            sa = 0.75 + 0.15 * sin(c * ka + ta) + 0.2 * cos(-c * kb + ta)
            sb = 0.75 + 0.15 * sin(c * kc + tb) + 0.2 * cos(-c * kd + tb)
            sa = 0.0 if sa < 0.0 else 1.0 if sa > 1.0 else sa
            sb = 0.0 if sb < 0.0 else 1.0 if sb > 1.0 else sb
            if sharp > 0.0:                             # crisper shaft edges
                ua = (sa - lo) / span
                ua = 0.0 if ua < 0.0 else 1.0 if ua > 1.0 else ua
                ub = (sb - lo) / span
                ub = 0.0 if ub < 0.0 else 1.0 if ub > 1.0 else ub
                sa += (ua * ua * (3.0 - 2.0 * ua) - sa) * sharp
                sb += (ub * ub * (3.0 - 2.0 * ub) - sb) * sharp
            a = (c ** inv_spread) * (0.5 * sa + 0.4 * sb)
            if haze > 0.0:                              # drifting dust breaks the shafts up
                drift = atan2(dx * vy - dy * vx, c) * 2.2 + hz
                fog = 0.0
                for scale, off, weight in ((3.0, 0.0, 0.65), (7.0, 4.1, 0.35)):
                    x = drift * scale + off
                    j = floor(x)
                    f = x - j
                    w = f * f * f * (f * (f * 6.0 - 15.0) + 10.0)
                    h0 = (sin(j * 127.1) * 43758.5453) % 1.0
                    h1 = (sin((j + 1.0) * 127.1) * 43758.5453) % 1.0
                    fog += weight * (h0 + (h1 - h0) * w)
                a *= 1.0 + (0.25 + 1.2 * fog - 1.0) * haze
            k = int(255 * a)
            append((i / n, white[0 if k < 0 else 255 if k > 255 else k]))
        cone = QConicalGradient(QPointF(sx, sy), 0.0)
        cone.setStops(stops)
        p.fillRect(img.rect(), cone)

        # 2. fade with distance (length, fade) and the intro, as a mask
        radius = reach * 2.2
        mask = QRadialGradient(QPointF(sx, sy), radius)
        mstops = []
        for i in range(33):
            s = i / 32
            d = s * radius
            length_f = _clamp(1.0 - d / (reach * self.length))
            fade_f = _clamp(1.0 - d / (reach * self.fade), 0.5, 1.0)
            mstops.append((s, QColor(0, 0, 0, int(255 * _clamp(length_f * fade_f
                                                               * reveal(d / reach))))))
        mask.setStops(mstops)
        p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        p.fillRect(img.rect(), mask)

        # 3. colour: cooler with distance (keeps each shaft's brightness)
        tint = QRadialGradient(QPointF(sx, sy), max(1.0, 1.2 * h))
        tstops = []
        for i in range(9):
            s = i / 8
            r, g, b = self._tint(_clamp(1.2 - 1.2 * s))
            tstops.append((s, QColor.fromRgbF(min(1.0, r), min(1.0, g), min(1.0, b), 1.0)))
        tint.setStops(tstops)
        p.setCompositionMode(QPainter.CompositionMode_SourceAtop)
        p.fillRect(img.rect(), tint)

        # 4. the glow around the source
        if self.glow > 0.0:
            glow = QRadialGradient(QPointF(sx, sy), reach * 1.2)
            gstops = []
            r, g, b = self._tint(1.0)
            for i in range(17):
                s = i / 16
                depth = s * 1.2
                src = math.exp(-depth * depth * 9.0) * 0.9 + math.exp(-depth * 3.2) * 0.25
                a = _clamp(self.glow * src * reveal(depth))
                gstops.append((s, QColor.fromRgbF(min(1.0, r), min(1.0, g), min(1.0, b), a)))
            glow.setStops(gstops)
            p.setCompositionMode(QPainter.CompositionMode_Plus)
            p.fillRect(img.rect(), glow)
        p.end()
        return img
