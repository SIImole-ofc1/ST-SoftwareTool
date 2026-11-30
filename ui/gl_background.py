"""Shader backgrounds for the Terminal: Prism and Side rays, after React Bits (WebGL).

Their original shaders run on the graphics chip in a hidden (offscreen) OpenGL context that
never touches the window; each frame comes back as a small picture, which the terminal shows
the same way as the light rays (macOS: a Core Animation layer; elsewhere painted). Without
OpenGL 3.3 (some virtual machines), available() is False and the terminal falls back to the
light rays.

Both classes have the light rays' interface: step(dt, pointer), render(w, h) -> QImage
(premultiplied: light on transparent, or soft ink for light themes), opening (< 1 while the
intro plays), take_state(other), detail (fraction of the size to render at) and fps.
"""
from __future__ import annotations

import math
import random
import sys
from typing import Optional

from PySide6.QtCore import QSize
from PySide6.QtGui import (QColor, QImage, QOffscreenSurface, QOpenGLContext, QSurfaceFormat,
                           QVector2D, QVector3D)

_VERTEX = """#version 330 core
void main() {
  vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
  gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}"""


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


class _Renderer:
    """One hidden OpenGL context, shared by the shader backgrounds."""

    _shared: Optional['_Renderer'] = None
    _failed = False

    @classmethod
    def get(cls) -> Optional['_Renderer']:
        if cls._shared is None and not cls._failed:
            try:
                cls._shared = cls()
            except Exception as exc:
                cls._failed = True
                print(f'[terminal background] OpenGL unavailable: {exc}', file=sys.stderr)
        return cls._shared

    def __init__(self):
        from PySide6.QtOpenGL import QOpenGLVertexArrayObject
        ctx = None
        for version in ((4, 1), (3, 3)):
            fmt = QSurfaceFormat()
            fmt.setVersion(*version)
            fmt.setProfile(QSurfaceFormat.CoreProfile)
            candidate = QOpenGLContext()
            candidate.setFormat(fmt)
            got = candidate.format() if candidate.create() else None
            if got is not None and (got.majorVersion(), got.minorVersion()) >= (3, 3):
                ctx = candidate
                break
        if ctx is None:
            raise RuntimeError('no OpenGL 3.3 context')
        surface = QOffscreenSurface()
        surface.setFormat(ctx.format())
        surface.create()
        if not surface.isValid() or not ctx.makeCurrent(surface):
            raise RuntimeError('no offscreen surface')
        self.ctx, self.surface = ctx, surface
        self.vao = QOpenGLVertexArrayObject()
        self.vao.create()
        self.programs: dict = {}
        self.fbo = None
        ctx.doneCurrent()

    def _program(self, key: str, fragment: str):
        from PySide6.QtOpenGL import QOpenGLShader, QOpenGLShaderProgram
        prog = self.programs.get(key)
        if prog is None:
            prog = QOpenGLShaderProgram()
            if not (prog.addShaderFromSourceCode(QOpenGLShader.Vertex, _VERTEX)
                    and prog.addShaderFromSourceCode(QOpenGLShader.Fragment, fragment)
                    and prog.link()):
                raise RuntimeError(f'shader {key}: {prog.log()}')
            self.programs[key] = prog
        return prog

    def render(self, key: str, fragment: str, w: int, h: int, set_uniforms) -> QImage:
        from PySide6.QtOpenGL import QOpenGLFramebufferObject
        if not self.ctx.makeCurrent(self.surface):
            raise RuntimeError('OpenGL context lost')
        try:
            prog = self._program(key, fragment)
            if self.fbo is None or self.fbo.size() != QSize(w, h):
                self.fbo = QOpenGLFramebufferObject(QSize(w, h))
            f = self.ctx.functions()
            self.fbo.bind()
            f.glViewport(0, 0, w, h)
            f.glClearColor(0.0, 0.0, 0.0, 0.0)
            f.glClear(0x4000)                          # GL_COLOR_BUFFER_BIT
            prog.bind()
            set_uniforms(prog, w, h)
            self.vao.bind()
            f.glDrawArrays(0x0004, 0, 3)               # GL_TRIANGLES: one full-screen triangle
            self.vao.release()
            prog.release()
            img = self.fbo.toImage()
            self.fbo.release()
        finally:
            self.ctx.doneCurrent()
        if img.format() != QImage.Format_ARGB32_Premultiplied:
            img = img.convertToFormat(QImage.Format_ARGB32_Premultiplied)
        return img


def available() -> bool:
    return _Renderer.get() is not None


def _f(prog, name: str, value: float) -> None:
    prog.setUniformValue1f(name, float(value))


# ── Prism ─────────────────────────────────────────────────────────────────────

_PRISM = """#version 330 core
uniform vec2 uResolution;
uniform vec3 uRay0;
uniform vec3 uRay1;
uniform vec3 uRay2;
uniform float uGlow;
uniform vec2 uOffset;
uniform float uColorFreq;
uniform float uCenterShift;
uniform float uInvBaseHalf;
uniform float uInvHeight;
uniform float uMinAxis;
uniform float uPxScale;
uniform float uSaturation;
uniform float uLight;
out vec4 outColor;

const vec4 PHASE_COS = vec4(1.0, 0.5403023058681398, -0.4161468365471424, -0.9899924966004454);
const vec4 PHASE_SIN = vec4(0.0, 0.8414709848078965, 0.9092974268256817, 0.1411200080598672);

float pyramid(vec3 p) {
  vec3 q = vec3(abs(p.x) * uInvBaseHalf, abs(p.y) * uInvHeight, abs(p.z) * uInvBaseHalf);
  return max((q.x + q.y + q.z - 1.0) * uMinAxis * 0.5773502691896258, -p.y);
}

vec3 grade(vec3 col) {
  col = clamp(col, 0.0, 1.0);
  float L = dot(col, vec3(0.2126, 0.7152, 0.0722));
  return clamp(mix(vec3(L), col, uSaturation), 0.0, 1.0);
}

void main() {
  mat3 ray = mat3(uRay0, uRay1, uRay2);
  vec2 f = (gl_FragCoord.xy - 0.5 * uResolution - uOffset) * uPxScale;
  vec3 origin = ray * vec3(f, 0.0);
  vec3 axis = ray[2];
  float z = 5.0;
  vec4 o = vec4(0.0);
  for (int i = 0; i < 100; i++) {
    vec3 p = origin + axis * z;
    float d = 0.1 + 0.2 * abs(pyramid(p + vec3(0.0, uCenterShift, 0.0)));
    z -= d;
    float phase = (p.y + z) * uColorFreq;
    vec4 band = sin(phase) * PHASE_COS + cos(phase) * PHASE_SIN + 1.0;
    o += band / d;
  }
  vec4 raw = o * o * uGlow / 1e5;
  vec4 e = exp(2.0 * raw);
  vec4 mapped = (e - 1.0) / (e + 1.0);
  if (uLight > 0.5) {
    float peak = max(raw.r, max(raw.g, raw.b));
    vec3 hue = grade(raw.rgb / max(peak, 1e-6));
    vec3 ink = pow(hue, vec3(1.5)) * 0.86;
    float cover = clamp(max(mapped.r, max(mapped.g, mapped.b)) * mapped.a * 0.95, 0.0, 1.0);
    outColor = vec4(ink * cover, cover);
  } else {
    outColor = vec4(grade(mapped.rgb) * mapped.a, mapped.a);
  }
}"""


def _rotation(yaw: float, pitch: float, roll: float) -> list:
    cy, sy = math.cos(yaw), math.sin(yaw)
    cx, sx = math.cos(pitch), math.sin(pitch)
    cz, sz = math.cos(roll), math.sin(roll)
    return [cy * cz + sy * sx * sz, cx * sz, -sy * cz + cy * sx * sz,
            -cy * sz + sy * sx * cz, cx * cz, sy * sz + cy * sx * cz,
            sy * cx, -sx, cy * cx]


def _multiply(a: list, b: list) -> list:
    out = [0.0] * 9
    for c in range(3):
        for r in range(3):
            out[c * 3 + r] = a[r] * b[c * 3] + a[3 + r] * b[c * 3 + 1] + a[6 + r] * b[c * 3 + 2]
    return out


class Prism:
    """A glowing, slowly turning prism of spectral light."""

    detail = 0.4          # rendered at 0.4 of the size (the glow is soft) …
    fps = 10              # … 10 times a second on macOS, cross-faded by the graphics chip

    def __init__(self, ink: bool = False, glow: float = 1.0, scale: float = 3.6,
                 height: float = 3.5, base_width: float = 5.5, time_scale: float = 0.5,
                 color_frequency: float = 1.0, saturation: float = 1.5,
                 hover_strength: float = 2.0, inertia: float = 0.05, intro: bool = True):
        self.ink = ink
        self.glow, self.scale = max(0.0, glow), max(0.1, scale)
        self.height, self.base_width = max(0.1, height), max(0.1, base_width)
        self.time_scale, self.color_frequency = max(0.0, time_scale), max(0.0, color_frequency)
        self.saturation, self.hover_strength = max(0.0, saturation), max(0.0, hover_strength)
        self.inertia = _clamp(inertia, 0.001, 1.0)
        self.time = 0.0
        self.opening = 0.0 if intro else 1.0
        self.pose = [0.0, 0.0, 0.0]                  # yaw, pitch, roll

    available = staticmethod(available)

    def take_state(self, other) -> None:
        if isinstance(other, Prism):
            self.time, self.opening, self.pose = other.time, other.opening, list(other.pose)

    def step(self, dt: float, pointer=None) -> None:
        dt = _clamp(dt, 0.001, 0.25)
        self.time += dt
        if self.opening < 1.0:
            self.opening = min(1.0, self.opening + dt / 1.4)
        reach = 0.09 * self.hover_strength
        yaw = pitch = 0.0
        if pointer is not None:                      # tilt toward the mouse
            x, y = pointer[0] * 2.0 - 1.0, pointer[1] * 2.0 - 1.0
            yaw, pitch = -_clamp(x, -1, 1) * reach, _clamp(y, -1, 1) * reach
        follow = 1.0 - (1.0 - self.inertia) ** (dt * 60.0)
        self.pose[0] += (yaw - self.pose[0]) * follow
        self.pose[1] += (pitch - self.pose[1]) * follow
        self.pose[2] += (0.0 - self.pose[2]) * (1.0 - 0.9 ** (dt * 60.0))

    def render(self, w: int, h: int) -> QImage:
        renderer = _Renderer.get()
        if renderer is None:
            raise RuntimeError('OpenGL unavailable')
        t = self.time * self.time_scale
        c0, c1, c2 = math.cos(t), math.cos(t + 33.0), math.cos(t + 11.0)
        m = _multiply(_rotation(*self.pose), [c0, 0, c2, 0, 1, 0, c1, 0, c0])
        half = self.base_width * 0.5
        ignite = self.opening * self.opening * (3.0 - 2.0 * self.opening)

        def uniforms(prog, w, h):
            prog.setUniformValue('uResolution', QVector2D(w, h))
            prog.setUniformValue('uRay0', QVector3D(m[0], m[1], m[2]))
            prog.setUniformValue('uRay1', QVector3D(m[3], m[4], m[5]))
            prog.setUniformValue('uRay2', QVector3D(m[6], m[7], m[8]))
            prog.setUniformValue('uOffset', QVector2D(0.0, 0.0))
            _f(prog, 'uGlow', self.glow * ignite * ignite)
            _f(prog, 'uColorFreq', self.color_frequency)
            _f(prog, 'uCenterShift', self.height * 0.25)
            _f(prog, 'uInvBaseHalf', 1.0 / half)
            _f(prog, 'uInvHeight', 1.0 / self.height)
            _f(prog, 'uMinAxis', min(half, self.height))
            _f(prog, 'uPxScale', 1.0 / (h * 0.1 * self.scale))
            _f(prog, 'uSaturation', self.saturation)
            _f(prog, 'uLight', 1.0 if self.ink else 0.0)
        return renderer.render('prism', _PRISM, max(1, int(w)), max(1, int(h)), uniforms)


# ── Side rays ─────────────────────────────────────────────────────────────────

_SIDE = """#version 330 core
uniform vec2 uResolution;
uniform float uTime;
uniform vec3 uColorA;
uniform vec3 uColorB;
uniform float uBlend;
uniform float uIntensity;
uniform float uSpread;
uniform float uDensity;
uniform float uSharpness;
uniform float uFalloff;
uniform float uGlow;
uniform float uSaturation;
uniform float uReveal;
uniform float uLight;
uniform vec3 uFrame;
uniform float uAim;
uniform vec3 uFocus;
out vec4 fragColor;

float hash(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
  return fract(p.x * p.y);
}

float noise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = p - i;
  vec2 w = f * f * f * (f * (f * 6.0 - 15.0) + 10.0);
  float a = hash(i);
  float b = hash(i + vec2(1.0, 0.0));
  float c = hash(i + vec2(0.0, 1.0));
  float d = hash(i + vec2(1.0, 1.0));
  return mix(mix(a, b, w.x), mix(c, d, w.x), w.y);
}

float shafts(float u, float t, float seed, float aa) {
  float sway = 0.4 * sin(t * 0.31 + seed) + 0.24 * sin(t * 0.17 + seed * 2.3);
  float n = 0.7 * noise(vec2(u + sway + seed, t * 0.3))
          + 0.3 * noise(vec2(u * 2.4 + sway * 1.5 + seed * 1.7, t * 0.45 + 3.0));
  float width = mix(0.5, 0.1, uSharpness);
  float s = mix(smoothstep(0.5 - width, 0.5 + width, n), 0.5, aa);
  return mix(0.05, 1.0, s);
}

void main() {
  float aspect = uResolution.x / uResolution.y;
  vec2 q = (gl_FragCoord.xy - 0.5 * uResolution) / uResolution.y;
  if (uFrame.x > 0.5) q.x = -q.x;
  if (uFrame.y > 0.5) q.y = -q.y;
  vec2 source = uFrame.z > 0.5 ? vec2(aspect * 0.5 + 0.42, 0.3) : vec2(aspect * 0.5 + 0.1, 0.62);
  float heading = (uFrame.z > 0.5 ? 3.42 : -2.48) + uAim + 0.035 * sin(uTime * 0.21);
  vec2 v = q - source;
  float r = length(v);
  float angle = mod(atan(v.y, v.x) - heading + 3.14159265, 6.28318531) - 3.14159265;
  float t = uTime;
  float u = angle * uDensity;
  float aa = smoothstep(0.12, 0.45, fwidth(u));
  float offset = uSpread * 0.22;
  float fanA = exp(-pow((angle + offset) / uSpread, 2.0) * 1.4);
  float fanB = exp(-pow((angle - offset) / (uSpread * 1.15), 2.0) * 1.4);
  float focus = 1.0 + uFocus.z * exp(-pow((angle - uFocus.x) / uFocus.y, 2.0));
  float lightA = fanA * shafts(u, t, 0.0, aa) * focus;
  float lightB = fanB * shafts(u * 0.83, t * 0.6, 17.0, aa) * focus;
  float reach = 1.0 / (1.0 + pow(r / 0.4, uFalloff));
  vec3 glowColor = mix(uColorA, uColorB, uBlend);
  vec3 light = (uColorA * lightA * (1.0 - uBlend) + uColorB * lightB * uBlend) * 2.0 * reach;
  light += glowColor * uGlow * exp(-pow(r / 0.4, 2.0));
  light *= uIntensity * (1.0 - smoothstep(uReveal * 2.6 - 0.45, uReveal * 2.6, r))
         * smoothstep(0.0, 0.35, uReveal);
  float gray = dot(light, vec3(0.2126, 0.7152, 0.0722));
  light = max(mix(vec3(gray), light, uSaturation), 0.0);
  float peak = max(light.r, max(light.g, light.b));
  if (uLight > 0.5) {
    vec3 ink = pow(light / max(peak, 1e-4), vec3(2.0)) * 0.75;
    float alpha = clamp(pow(1.0 - exp(-peak * 2.6), 2.5) * 0.9, 0.0, 1.0);
    fragColor = vec4(pow(ink, vec3(1.0 / 2.2)) * alpha, alpha);
    return;
  }
  float mapped = 1.0 - exp(-peak);
  vec3 tone = light * (mapped / max(peak, 1e-4));
  tone = mix(tone, vec3(mapped), smoothstep(0.7, 1.0, mapped) * 0.55);
  vec3 shown = clamp(tone, 0.0, 1.0);
  float alpha = max(shown.r, max(shown.g, shown.b));
  fragColor = vec4(min(shown * alpha, vec3(alpha)), alpha);
}"""


def _wrap(angle: float) -> float:
    return ((angle + math.pi) % math.tau) - math.pi


class SideRays:
    """Two fans of warm and cool light shining in from the top-right corner, shimmering and
    swaying."""

    detail = 0.3          # soft beams: 0.3 of the size is plenty
    fps = 8
    _SOURCE, _HEADING = (0.1, 0.62), -2.48          # 'top-right'

    def __init__(self, ink: bool = False, color_a: str = '#FFC46B', color_b: str = '#96c8ff',
                 blend: float = 0.6, speed: float = 2.5, intensity: float = 2.0,
                 spread: float = 2.0, density: float = 5.0, sharpness: float = 0.5,
                 falloff: float = 1.6, glow: float = 1.0, saturation: float = 1.0,
                 mouse_influence: float = 0.5, intro: bool = True):
        self.ink = ink
        ca, cb = QColor(color_a), QColor(color_b)
        self.color_a = (ca.redF(), ca.greenF(), ca.blueF())
        self.color_b = (cb.redF(), cb.greenF(), cb.blueF())
        self.blend = _clamp(blend, 0.0, 1.0)
        self.speed = max(0.0, speed) * 0.4
        self.intensity = max(0.0, intensity) * 0.75
        self.spread = _clamp(spread, 0.1, 8.0) * 0.225
        self.density = _clamp(density, 1.0, 40.0)
        self.sharpness = _clamp(sharpness, 0.0, 1.0)
        self.falloff = _clamp(falloff, 0.2, 6.0)
        self.glow = max(0.0, glow) * 1.2
        self.saturation = max(0.0, saturation)
        self.influence = _clamp(mouse_influence, 0.0, 1.0)
        self.time = random.random() * 100.0
        self.opening = 0.0 if intro else 1.0
        self.aim, self.velocity = 0.0, 0.0
        self.focus_angle, self.focus_strength = 0.0, 0.0
        self._aspect = 16 / 9

    available = staticmethod(available)

    def take_state(self, other) -> None:
        if isinstance(other, SideRays):
            self.time, self.opening = other.time, other.opening
            self.aim, self.velocity = other.aim, other.velocity
            self.focus_angle, self.focus_strength = other.focus_angle, other.focus_strength

    def _pointer_angle(self, pointer) -> float:
        x = (pointer[0] - 0.5) * self._aspect
        y = 0.5 - pointer[1]
        sx, sy = self._aspect * 0.5 + self._SOURCE[0], self._SOURCE[1]
        return _wrap(math.atan2(y - sy, x - sx) - self._HEADING)

    def step(self, dt: float, pointer=None) -> None:
        dt = _clamp(dt, 0.0, 0.25)
        self.time += dt * self.speed
        if self.opening < 1.0:
            self.opening = min(1.0, self.opening + dt / 1.6)
        tracking = pointer is not None and self.influence > 0
        pointed = self._pointer_angle(pointer) if tracking else 0.0
        target = _clamp(pointed, -self.spread, self.spread) * self.influence if tracking else 0.0
        focus_target = self.influence if tracking else 0.0
        ease = 1.0 - math.exp(-dt * 6.0)
        if tracking:
            self.focus_angle += (_clamp(pointed - self.aim, -self.spread * 1.5, self.spread * 1.5)
                                 - self.focus_angle) * ease
        self.focus_strength += (focus_target - self.focus_strength) * ease
        # a spring, so the rays lean over smoothly (in small steps: frames can be far apart)
        steps = max(1, int(dt / 0.016))
        h = dt / steps
        for _ in range(steps):
            self.velocity += ((target - self.aim) * 18.0 - self.velocity * 2.0 * math.sqrt(18.0)) * h
            self.aim += self.velocity * h

    def render(self, w: int, h: int) -> QImage:
        renderer = _Renderer.get()
        if renderer is None:
            raise RuntimeError('OpenGL unavailable')
        w, h = max(1, int(w)), max(1, int(h))
        self._aspect = w / h
        reveal = 1.0 - (1.0 - self.opening) ** 3

        def uniforms(prog, w, h):
            prog.setUniformValue('uResolution', QVector2D(w, h))
            _f(prog, 'uTime', self.time)
            prog.setUniformValue('uColorA', QVector3D(*self.color_a))
            prog.setUniformValue('uColorB', QVector3D(*self.color_b))
            _f(prog, 'uBlend', self.blend)
            _f(prog, 'uIntensity', self.intensity)
            _f(prog, 'uSpread', self.spread)
            _f(prog, 'uDensity', self.density)
            _f(prog, 'uSharpness', self.sharpness)
            _f(prog, 'uFalloff', self.falloff)
            _f(prog, 'uGlow', self.glow)
            _f(prog, 'uSaturation', self.saturation)
            _f(prog, 'uReveal', reveal)
            _f(prog, 'uLight', 1.0 if self.ink else 0.0)
            prog.setUniformValue('uFrame', QVector3D(0.0, 0.0, 0.0))
            _f(prog, 'uAim', self.aim)
            prog.setUniformValue('uFocus', QVector3D(self.focus_angle, max(0.06, self.spread * 0.25),
                                                     self.focus_strength * 1.4))
        return renderer.render('side_rays', _SIDE, w, h, uniforms)
