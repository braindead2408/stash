"""Animated Cairo anime chibi character ('Chompy-chan') that peeks from screen edges/corners and eats dropped items."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass
class Particle:
    x: float
    y: float
    vx: float
    vy: float
    radius: float
    color: tuple[float, float, float]
    kind: str = "dot"  # "dot" | "sparkle" | "heart"
    life: float = 1.0


class CritterAnimator:
    """State machine and 60fps Cairo renderer for the edge-dwelling anime chibi character."""

    EAT_DURATION = 1.25  # seconds

    def __init__(self, side: str) -> None:
        self.side = side  # "left" or "right"
        self.state = "idle"  # idle | peek | hungry | eating
        self.target_y = 300.0
        self.current_y = 300.0
        self.eat_start = 0.0
        self.eat_label = "Link"
        self.eat_kind = "link"
        self.peek_amount = 0.0  # 0..1 slide out from edge
        self.mouth_open = 0.0  # 0..1
        self.particles: list[Particle] = []
        self._last_tick = time.monotonic()
        self._on_eat_done: Optional[Callable[[], None]] = None

    def set_peek(self, y: float) -> None:
        if self.state == "eating":
            return
        self.state = "peek"
        self.target_y = y

    def set_hungry(self, y: float, label: str = "Feed me!") -> None:
        self.state = "hungry"
        self.target_y = y
        self.eat_label = label

    def set_idle(self) -> None:
        if self.state == "eating":
            return
        self.state = "idle"

    def trigger_eat(
        self,
        y: float,
        kind: str,
        label: str,
        on_done: Optional[Callable[[], None]] = None,
    ) -> None:
        self.state = "eating"
        self.target_y = y
        self.current_y = y
        self.eat_start = time.monotonic()
        self.eat_kind = kind
        self.eat_label = label[:22]
        self._on_eat_done = on_done
        self._spawn_burst(y, count=14)

    def _spawn_burst(self, y: float, count: int = 14) -> None:
        palette = [
            (0.98, 0.45, 0.72),  # sakura pink
            (0.45, 0.72, 1.00),  # anime sky blue
            (0.99, 0.82, 0.30),  # gold sparkle
            (0.70, 0.55, 0.99),  # lavender
        ]
        direction = 1.0 if self.side == "left" else -1.0
        for i in range(count):
            angle = -1.05 + (2.1 * i / max(1, count - 1))
            speed = 85.0 + (i % 4) * 42.0
            kind = "heart" if i % 4 == 0 else ("sparkle" if i % 2 == 0 else "dot")
            self.particles.append(
                Particle(
                    x=64.0 if self.side == "left" else -64.0,
                    y=y - 6.0,
                    vx=direction * math.cos(angle) * speed,
                    vy=math.sin(angle) * speed - 45.0,
                    radius=4.5 + (i % 3) * 1.4,
                    color=palette[i % len(palette)],
                    kind=kind,
                    life=1.0,
                )
            )

    def step(self, now: Optional[float] = None) -> bool:
        """Advance animation by dt. Returns True while actively animating."""
        t = now if now is not None else time.monotonic()
        dt = min(0.05, max(0.001, t - self._last_tick))
        self._last_tick = t

        self.current_y += (self.target_y - self.current_y) * min(1.0, dt * 16.0)

        alive: list[Particle] = []
        for p in self.particles:
            p.x += p.vx * dt
            p.y += p.vy * dt
            p.vy += 170.0 * dt
            p.life -= dt * 1.15
            if p.life > 0:
                alive.append(p)
        self.particles = alive

        if self.state == "idle":
            self.peek_amount = max(0.0, self.peek_amount - dt * 5.5)
            self.mouth_open = max(0.0, self.mouth_open - dt * 8.0)
            return self.peek_amount > 0.01 or bool(self.particles)

        if self.state == "peek":
            self.peek_amount = min(0.55, self.peek_amount + dt * 5.5)
            self.mouth_open = max(0.05, self.mouth_open - dt * 6.0)
            return True

        if self.state == "hungry":
            self.peek_amount = min(1.0, self.peek_amount + dt * 8.5)
            wobble = 0.07 * math.sin(t * 10.0)
            self.mouth_open = min(1.0, max(0.75, 0.86 + wobble))
            return True

        if self.state == "eating":
            elapsed = t - self.eat_start
            prog = elapsed / self.EAT_DURATION
            self.peek_amount = 1.0
            if prog < 0.24:
                self.mouth_open = max(0.0, 1.0 - (prog / 0.24))
            elif prog < 0.82:
                chew_phase = (prog - 0.24) / 0.58
                self.mouth_open = 0.22 * abs(math.sin(chew_phase * math.pi * 4.0))
            elif prog < 1.0:
                self.mouth_open = 0.0
            else:
                self.state = "idle"
                self.mouth_open = 0.0
                cb = self._on_eat_done
                self._on_eat_done = None
                if cb:
                    cb()
                return True
            return True

        return False

    def draw(self, cr, width: int, height: int) -> None:
        """Render anime chibi character and particles onto a Cairo context."""
        if self.peek_amount <= 0.01 and not self.particles:
            return

        now = time.monotonic()
        cy = max(56.0, min(float(height) - 56.0, self.current_y))
        is_left = self.side == "left"
        dir_sign = 1.0 if is_left else -1.0

        prog = (
            min(1.0, (now - self.eat_start) / self.EAT_DURATION)
            if self.state == "eating"
            else 0.0
        )

        # Bounce & cheek squash-stretch
        bob_y = 0.0
        scale_x = 1.0
        scale_y = 1.0
        if self.state == "hungry":
            bob_y = 3.0 * math.sin(now * 9.0)
            scale_x = 1.0 + 0.03 * math.sin(now * 9.0)
            scale_y = 1.0 - 0.03 * math.sin(now * 9.0)
        elif self.state == "eating":
            if prog < 0.24:
                scale_x = 1.12
                scale_y = 0.90
            elif prog < 0.82:
                chew = math.sin(((prog - 0.24) / 0.58) * math.pi * 8.0)
                bob_y = -3.0 * abs(chew)
                scale_x = 1.05 + 0.07 * chew
                scale_y = 0.96 - 0.06 * chew
            else:
                bob_y = -5.0 * (1.0 - (prog - 0.82) / 0.18)

        # Slide out from screen edge
        offset_from_edge = -14.0 + self.peek_amount * 72.0
        cx = offset_from_edge if is_left else (width - offset_from_edge)

        # Flying item card arcing into the character's mouth during chomp
        if self.state == "eating" and prog < 0.26:
            fly = prog / 0.26
            item_x = cx + dir_sign * (86.0 * (1.0 - fly) + 12.0)
            item_y = (cy + 10.0) - 26.0 * math.sin(fly * math.pi)
            item_scale = max(0.22, 1.0 - fly * 0.72)
            cr.save()
            cr.translate(item_x, item_y)
            cr.rotate((1.0 - fly) * dir_sign * 0.22)
            cr.scale(item_scale, item_scale)
            _draw_item_pill(cr, self.eat_kind, self.eat_label)
            cr.restore()

        cr.save()
        cr.translate(cx, cy + bob_y)
        cr.scale(dir_sign * scale_x, scale_y)

        # Soft aura glow behind character
        cr.set_source_rgba(0.96, 0.52, 0.78, 0.20 * self.peek_amount)
        cr.arc(0, 0, 48, 0, math.tau)
        cr.fill()

        # Hoodie / shoulders peeking out from edge
        cr.set_source_rgb(0.23, 0.22, 0.36)
        cr.arc(-6, 40, 26, math.pi, math.tau)
        cr.fill()
        # Hoodie collar accent
        cr.set_source_rgb(0.95, 0.48, 0.72)
        cr.set_line_width(3.0)
        cr.arc(-4, 34, 16, math.pi * 1.15, math.pi * 1.85)
        cr.stroke()

        # Back hair silhouette (indigo-violet anime hair)
        cr.set_source_rgb(0.18, 0.16, 0.32)
        cr.arc(-6, -4, 38, 0, math.tau)
        cr.fill()
        # Flowing side hair strand
        cr.move_to(-26, -6)
        cr.curve_to(-34, 16, -24, 34, -14, 38)
        cr.curve_to(-10, 24, -12, 10, -14, -4)
        cr.close_path()
        cr.fill()

        # Neko cat ears on top of head
        for ex, tilt in ((-16, -12), (10, 12)):
            cr.set_source_rgb(0.20, 0.18, 0.36)
            cr.move_to(ex - 11, -24)
            cr.line_to(ex + tilt, -49)
            cr.line_to(ex + 12, -26)
            cr.close_path()
            cr.fill()
            # Inner pink ear
            cr.set_source_rgb(0.96, 0.62, 0.78)
            cr.move_to(ex - 6, -27)
            cr.line_to(ex + tilt * 0.78, -43)
            cr.line_to(ex + 7, -28)
            cr.close_path()
            cr.fill()

        # Chibi anime face (warm porcelain skin, puffing cheeks while chewing)
        cheek_puff = (
            4.5 * abs(math.sin(((prog - 0.24) / 0.58) * math.pi * 4.0))
            if (self.state == "eating" and 0.24 <= prog <= 0.82)
            else 0.0
        )
        cr.set_source_rgb(1.0, 0.91, 0.86)
        cr.save()
        cr.translate(2, 2)
        cr.scale(1.05 + cheek_puff * 0.02, 0.96)
        cr.arc(0, 0, 31, 0, math.tau)
        cr.fill()
        cr.restore()

        # Puffed cheek bump outline when chewing
        if cheek_puff > 0.5:
            cr.set_source_rgb(1.0, 0.88, 0.82)
            cr.arc(20, 12, 11 + cheek_puff * 0.6, 0, math.tau)
            cr.fill()

        # Rosy anime blush + diagonal blush lines
        for bx in (-10, 18):
            cr.set_source_rgba(0.98, 0.48, 0.60, 0.36)
            cr.save()
            cr.translate(bx, 9)
            cr.scale(1.3, 0.75)
            cr.arc(0, 0, 7, 0, math.tau)
            cr.fill()
            cr.restore()
            cr.set_source_rgba(0.95, 0.35, 0.48, 0.55)
            cr.set_line_width(1.2)
            for s in (-3, 0, 3):
                cr.move_to(bx + s - 1, 11)
                cr.line_to(bx + s + 2, 7)
                cr.stroke()

        # Anime eyes
        is_happy_chew = self.state == "eating" and prog >= 0.24
        if is_happy_chew:
            # Cute happy > ᴗ < anime eyes
            cr.set_source_rgb(0.22, 0.16, 0.30)
            cr.set_line_width(2.6)
            cr.set_line_cap(1)
            # Back eye (<)
            cr.move_to(-13, -7)
            cr.line_to(-4, -3)
            cr.line_to(-13, 1)
            cr.stroke()
            # Front eye (>)
            cr.move_to(17, -7)
            cr.line_to(8, -3)
            cr.line_to(17, 1)
            cr.stroke()
        else:
            # Expressive glossy anime eyes
            _draw_anime_eye(cr, -8.0, -3.0, 6.4, 8.2, is_hungry=(self.state == "hungry"))
            _draw_anime_eye(cr, 14.0, -3.0, 7.6, 8.8, is_hungry=(self.state == "hungry"))

        # Cute tiny anime nose dot
        cr.set_source_rgba(0.75, 0.48, 0.46, 0.65)
        cr.arc(6, 4, 1.2, 0, math.tau)
        cr.fill()

        # Expressive anime mouth
        mx, my = 6.0, 14.0
        if self.mouth_open > 0.20:
            # Wide excited anime "ah!" mouth with cute tongue & little fang
            mw = 7.0 + self.mouth_open * 5.0
            mh = 5.0 + self.mouth_open * 8.5
            cr.set_source_rgb(0.58, 0.16, 0.24)
            cr.save()
            cr.translate(mx, my)
            cr.scale(1.0, mh / max(1.0, mw))
            cr.arc(0, 0, mw, 0, math.tau)
            cr.fill()
            cr.restore()

            # Cute pink tongue
            cr.set_source_rgb(0.98, 0.50, 0.62)
            cr.arc(mx + 1, my + mh * 0.42, mw * 0.62, math.pi, math.tau)
            cr.fill()

            # Little anime fang!
            cr.set_source_rgb(1.0, 1.0, 1.0)
            cr.move_to(mx + mw * 0.35, my - mh * 0.65)
            cr.line_to(mx + mw * 0.55, my - mh * 0.15)
            cr.line_to(mx + mw * 0.72, my - mh * 0.60)
            cr.close_path()
            cr.fill()
        elif is_happy_chew:
            # Cute 'w' cat smile while chewing!
            cr.set_source_rgb(0.32, 0.18, 0.26)
            cr.set_line_width(2.0)
            cr.arc(mx - 3.5, my - 1, 3.6, 0.1, math.pi - 0.1)
            cr.stroke()
            cr.arc(mx + 3.5, my - 1, 3.6, 0.1, math.pi - 0.1)
            cr.stroke()
        else:
            # Gentle smile
            cr.set_source_rgb(0.45, 0.24, 0.30)
            cr.set_line_width(1.9)
            cr.arc(mx, my - 2, 4.5, 0.25, math.pi - 0.25)
            cr.stroke()

        # Front anime hair bangs (layered over forehead + glossy hair highlight)
        cr.set_source_rgb(0.22, 0.20, 0.39)
        cr.move_to(-32, -10)
        cr.curve_to(-28, -36, 26, -38, 32, -12)
        cr.curve_to(24, -18, 18, -10, 15, -6)
        cr.curve_to(11, -18, 5, -14, 2, -6)
        cr.curve_to(-2, -18, -9, -14, -12, -5)
        cr.curve_to(-18, -18, -26, -14, -32, -10)
        cr.close_path()
        cr.fill()

        # Anime hair shine arc
        cr.set_source_rgba(0.75, 0.72, 1.0, 0.42)
        cr.set_line_width(3.2)
        cr.arc(0, -14, 20, math.pi * 1.18, math.pi * 1.78)
        cr.stroke()

        # Little chibi hands reaching out excitedly when hungry / eating!
        if self.state in ("hungry", "eating"):
            wave = 4.0 * math.sin(now * 14.0) if self.state == "hungry" else 0.0
            for hy, reach in ((22.0 + wave, 28.0), (30.0 - wave, 24.0)):
                cr.set_source_rgb(1.0, 0.91, 0.86)
                cr.arc(reach, hy, 5.5, 0, math.tau)
                cr.fill()
                cr.set_source_rgba(0.85, 0.65, 0.65, 0.45)
                cr.set_line_width(1.0)
                cr.arc(reach, hy, 5.5, 0, math.tau)
                cr.stroke()

        cr.restore()

        # Particles (sparkles, hearts, dots)
        for p in self.particles:
            px = p.x if is_left else (width + p.x)
            alpha = max(0.0, p.life)
            cr.set_source_rgba(p.color[0], p.color[1], p.color[2], alpha)
            if p.kind == "heart":
                _draw_heart(cr, px, p.y, p.radius * 1.3)
            elif p.kind == "sparkle":
                _draw_sparkle(cr, px, p.y, p.radius * 1.5)
            else:
                cr.arc(px, p.y, p.radius * max(0.3, alpha), 0, math.tau)
                cr.fill()

        # Cute speech bubble
        badge_text = ""
        if self.state == "hungry":
            badge_text = "Feed me~"
        elif self.state == "eating" and prog >= 0.42:
            badge_text = f"Yum! Saved {self.eat_kind}"

        if badge_text:
            cr.save()
            cr.select_font_face("Sans", 0, 1)
            cr.set_font_size(12.5)
            ext = cr.text_extents(badge_text)
            bw = ext.width + 20
            bh = 25
            bx = (cx + 46) if is_left else (cx - 46 - bw)
            bx = max(6.0, min(float(width) - bw - 6.0, bx))
            lift = (prog - 0.42) * 20.0 if self.state == "eating" else 0.0
            by = max(12.0, cy - 58.0 - lift)

            cr.set_source_rgba(0.11, 0.11, 0.15, 0.94)
            _rounded_rect(cr, bx, by, bw, bh, 9)
            cr.fill()
            cr.set_source_rgba(0.96, 0.52, 0.78, 0.85)
            cr.set_line_width(1.4)
            _rounded_rect(cr, bx, by, bw, bh, 9)
            cr.stroke()
            cr.set_source_rgba(0.98, 0.96, 0.99, 1.0)
            cr.move_to(bx + 10, by + 16.5)
            cr.show_text(badge_text)
            cr.restore()


def _draw_anime_eye(cr, x: float, y: float, rx: float, ry: float, is_hungry: bool) -> None:
    # Sclera
    cr.save()
    cr.translate(x, y)
    cr.scale(1.0, ry / rx)
    cr.set_source_rgb(1.0, 1.0, 1.0)
    cr.arc(0, 0, rx, 0, math.tau)
    cr.fill()

    # Colored anime iris (vibrant violet-blue)
    cr.set_source_rgb(0.36, 0.45, 0.96)
    cr.arc(0.9, 0.4, rx * 0.68, 0, math.tau)
    cr.fill()

    # Lower iris bright glow
    cr.set_source_rgb(0.58, 0.78, 1.0)
    cr.arc(0.9, 1.8, rx * 0.44, 0, math.pi)
    cr.fill()

    # Deep pupil
    cr.set_source_rgb(0.08, 0.08, 0.14)
    cr.arc(1.0, 0.2, rx * 0.36, 0, math.tau)
    cr.fill()

    # Classic dual white anime eye highlights
    cr.set_source_rgb(1.0, 1.0, 1.0)
    cr.arc(-1.1, -2.0, rx * 0.26, 0, math.tau)
    cr.fill()
    cr.arc(2.2, 2.2, rx * 0.14, 0, math.tau)
    cr.fill()
    if is_hungry:
        # Extra star glint when excited!
        cr.arc(2.4, -2.2, rx * 0.13, 0, math.tau)
        cr.fill()

    # Thick upper anime eyelash arc
    cr.set_source_rgb(0.14, 0.12, 0.24)
    cr.set_line_width(2.4)
    cr.arc(0, 0, rx + 0.5, math.pi * 1.05, math.pi * 1.95)
    cr.stroke()
    cr.restore()


def _draw_sparkle(cr, x: float, y: float, r: float) -> None:
    cr.move_to(x, y - r)
    cr.line_to(x + r * 0.28, y - r * 0.28)
    cr.line_to(x + r, y)
    cr.line_to(x + r * 0.28, y + r * 0.28)
    cr.line_to(x, y + r)
    cr.line_to(x - r * 0.28, y + r * 0.28)
    cr.line_to(x - r, y)
    cr.line_to(x - r * 0.28, y - r * 0.28)
    cr.close_path()
    cr.fill()


def _draw_heart(cr, x: float, y: float, s: float) -> None:
    cr.save()
    cr.translate(x, y)
    cr.move_to(0, s * 0.35)
    cr.curve_to(-s * 0.9, -s * 0.4, -s * 0.5, -s * 1.05, 0, -s * 0.45)
    cr.curve_to(s * 0.5, -s * 1.05, s * 0.9, -s * 0.4, 0, s * 0.35)
    cr.close_path()
    cr.fill()
    cr.restore()


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, math.pi * 1.5)
    cr.close_path()


def _draw_item_pill(cr, kind: str, label: str) -> None:
    colors = {
        "link": (0.16, 0.78, 0.58),
        "photo": (0.96, 0.46, 0.70),
        "screenshot": (0.30, 0.58, 0.98),
        "note": (0.98, 0.76, 0.24),
        "file": (0.66, 0.52, 0.98),
    }
    r, g, b = colors.get(kind, (0.35, 0.6, 0.96))
    text = label or kind.title()
    cr.select_font_face("Sans", 0, 1)
    cr.set_font_size(12)
    ext = cr.text_extents(text)
    pw = min(132.0, ext.width + 20.0)
    ph = 26.0
    _rounded_rect(cr, -pw / 2, -ph / 2, pw, ph, 9)
    cr.set_source_rgba(0.12, 0.12, 0.16, 0.96)
    cr.fill_preserve()
    cr.set_source_rgb(r, g, b)
    cr.set_line_width(2.0)
    cr.stroke()

    cr.set_source_rgb(0.97, 0.97, 0.99)
    cr.move_to(-pw / 2 + 10, 4)
    cr.show_text(text[:16])
