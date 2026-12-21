"""A small SVG toolkit: UniFi-style tokens, Inter as outlines, cards and wires.

GitHub shows the SVGs through ``<img>`` and serves the raw file under a policy
that blocks fonts, so text is drawn from glyph outlines (each glyph once in
``<defs>``) and the words themselves go into ``<title>`` and ``<desc>``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import cache
from itertools import combinations, pairwise, product
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from xml.sax.saxutils import escape

import uharfbuzz as hb

if TYPE_CHECKING:
    from collections.abc import Sequence

type Point = tuple[float, float]
type Anchor = Literal["start", "middle", "end"]

FONT_DIR = Path(os.environ.get("INTER_DIR", "/usr/share/fonts/opentype/inter"))
FEATURES = {"cv05": True, "ss03": True}
# Glyph outlines are stored on this em size, with one decimal.
EM = 100
ARROW = 11.0
PILL_PAD = 22
CORNER = 13


@dataclass(frozen=True)
class Theme:
    """Colours of one theme; the values are the page's shared tokens."""

    name: str
    page: str
    group: str
    card: str
    muted: str
    line: str
    line_strong: str
    text: str
    text_2: str
    text_3: str
    blue: str
    blue_soft: str
    green: str
    green_soft: str
    amber: str
    amber_soft: str
    red: str
    red_soft: str
    on_blue: str
    # Device drawings.
    metal: str
    metal_edge: str
    glass: str
    screen: str
    screen_line: str
    body: str
    body_edge: str
    display: str
    shadow: float


LIGHT = Theme(
    name="light",
    page="#FFFFFF",
    group="#F9FAFA",
    card="#FFFFFF",
    muted="#F4F5F6",
    line="#E4E5E7",
    line_strong="#CBCED2",
    text="#212327",
    text_2="#50565E",
    text_3="#808893",
    blue="#006FFF",
    blue_soft="#E5F1FF",
    green="#38CC65",
    green_soft="#E7FAED",
    amber="#F5A524",
    amber_soft="#FEF4E2",
    red="#F03A3E",
    red_soft="#FEEBEC",
    on_blue="#FFFFFF",
    metal="#E4E5E7",
    metal_edge="#B6B9BF",
    glass="#131416",
    screen="#1C1E21",
    screen_line="#42474D",
    body="#2E3237",
    body_edge="#212327",
    display="#11263F",
    shadow=0.08,
)
DARK = Theme(
    name="dark",
    page="#0D1117",
    group="#131416",
    card="#1C1E21",
    muted="#131416",
    line="#2E3237",
    line_strong="#42474D",
    text="#F9FAFA",
    text_2="#B6B9BF",
    text_3="#808893",
    blue="#4797FF",
    blue_soft="#11263F",
    green="#38CC65",
    green_soft="#12301C",
    amber="#F5A524",
    amber_soft="#36270C",
    red="#F36267",
    red_soft="#3A1719",
    on_blue="#0D1117",
    metal="#B6B9BF",
    metal_edge="#808893",
    glass="#0D1117",
    screen="#1C1E21",
    screen_line="#42474D",
    body="#2E3237",
    body_edge="#808893",
    display="#11263F",
    shadow=0.45,
)


@dataclass(frozen=True)
class Box:
    """A rectangle with the anchor points the layouts need."""

    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        """Horizontal centre."""
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        """Vertical centre."""
        return self.y + self.h / 2

    @property
    def right(self) -> float:
        """Right edge."""
        return self.x + self.w

    @property
    def bottom(self) -> float:
        """Bottom edge."""
        return self.y + self.h

    def overlaps(self, other: Box) -> bool:
        """Whether two boxes share any area."""
        return (
            self.x < other.right
            and other.x < self.right
            and self.y < other.bottom
            and other.y < self.bottom
        )


@dataclass(frozen=True)
class Type:
    """A text style."""

    size: float
    weight: str = "Regular"

    @property
    def font(self) -> hb.Font:
        """The HarfBuzz font of this weight."""
        return _font(self.weight)


H1 = Type(28, "SemiBold")
H2 = Type(24, "SemiBold")
BODY = Type(20)
STRONG = Type(19, "SemiBold")


@cache
def _font(weight: str) -> hb.Font:
    blob = hb.Blob.from_file_path(FONT_DIR / f"Inter-{weight}.otf")
    return hb.Font(hb.Face(blob))


@cache
def shape(text: str, weight: str) -> tuple[tuple[tuple[int, float], ...], float]:
    """Return (glyph id, x) pairs and the advance width, both per em unit."""
    font = _font(weight)
    buffer = hb.Buffer()
    buffer.add_str(text)
    buffer.guess_segment_properties()
    hb.shape(font, buffer, FEATURES)
    glyphs, x = [], 0.0
    for info, pos in zip(buffer.glyph_infos, buffer.glyph_positions, strict=True):
        glyphs.append((info.codepoint, x))
        x += pos.x_advance / font.face.upem
    return tuple(glyphs), x


def measure(text: str, style: Type) -> float:
    """Width of a text run in pixels."""
    return shape(text, style.weight)[1] * style.size


def num(value: float, places: int = 1) -> str:
    """Format a coordinate as short as possible."""
    out = f"{value:.{places}f}"
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return "0" if out in {"-0", ""} else out


@cache
def outline(glyph: int, weight: str) -> str:
    """Path data of one glyph on the ``EM`` grid, in relative commands."""
    font = _font(weight)
    scale = EM / font.face.upem
    pen, parts = [0.0, 0.0], []

    def put(command: str, *points: Point) -> None:
        coords = ""
        for px, py in points:
            for value, origin in ((px * scale, pen[0]), (-py * scale, pen[1])):
                item = num(round(value, 1) - origin)
                coords += item if item[0] == "-" or not coords else f" {item}"
        pen[:] = round(points[-1][0] * scale, 1), round(-points[-1][1] * scale, 1)
        parts.append((command.lower() if parts else command) + coords)

    funcs = hb.DrawFuncs()
    funcs.set_move_to_func(lambda x, y, _: put("M", (x, y)))
    funcs.set_line_to_func(lambda x, y, _: put("L", (x, y)))
    funcs.set_cubic_to_func(
        lambda ax, ay, bx, by, x, y, _: put("C", (ax, ay), (bx, by), (x, y))
    )
    funcs.set_close_path_func(lambda _: parts.append("z"))
    font.draw_glyph(glyph, funcs, None)
    return "".join(parts)


def rounded(points: Sequence[Point], radius: float) -> str:
    """Path data of a polyline with rounded corners."""
    d = [f"M{num(points[0][0])} {num(points[0][1])}"]
    for before, corner, after in zip(points, points[1:], points[2:], strict=False):
        ends = []
        for other in (before, after):
            dx, dy = other[0] - corner[0], other[1] - corner[1]
            length = abs(dx) + abs(dy)
            r = min(radius, length / 2)
            ends.append((corner[0] + dx / length * r, corner[1] + dy / length * r))
        (ax, ay), (bx, by) = ends
        d.append(
            f"L{num(ax)} {num(ay)}Q{num(corner[0])} {num(corner[1])}"
            f" {num(bx)} {num(by)}"
        )
    d.append(f"L{num(points[-1][0])} {num(points[-1][1])}")
    return "".join(d)


def resting_dots(points: Sequence[Point]) -> tuple[int, int]:
    """Pick start and spacing of the dots so they rest clear of corners and ends.

    Viewers that do not animate show this frame.
    """
    stops, total = [0.0], 0.0
    for (ax, ay), (bx, by) in pairwise(points):
        total += abs(bx - ax) + abs(by - ay)
        stops.append(total)

    def clearance(option: tuple[int, int]) -> float:
        dots = range(option[0], int(total), option[1])
        return min(abs(dot - stop) for dot in dots for stop in stops)

    options = product(range(8, min(60, int(total))), range(40, 61))
    return max((o for o in options if o[0] < o[1]), key=clearance)


@dataclass(frozen=True)
class Wire:
    """How a connection looks."""

    color: str
    dashed: bool = False
    arrow: bool = True
    flow: bool = True


@dataclass
class Canvas:
    """Collects markup, the glyphs it uses and the text boxes for checks."""

    theme: Theme
    width: float
    height: float
    title: str
    desc: str
    items: list[str] = field(default_factory=list)
    defs: list[str] = field(default_factory=list)
    glyphs: dict[tuple[int, str], str] = field(default_factory=dict)
    texts: list[tuple[str, Box]] = field(default_factory=list)

    def add(self, markup: str) -> None:
        """Append raw markup."""
        self.items.append(markup)

    def rect(
        self,
        box: Box,
        fill: str,
        *,
        r: float = 0,
        stroke: str | None = None,
        extra: str = "",
    ) -> None:
        """Draw a rectangle; its hairline stays inside the box."""
        if stroke:
            box = Box(box.x + 0.5, box.y + 0.5, box.w - 1, box.h - 1)
            r = max(r - 0.5, 0)
            extra = f' stroke="{stroke}"{extra}'
        radius = f' rx="{num(r)}"' if r else ""
        self.add(
            f'<rect x="{num(box.x)}" y="{num(box.y)}" width="{num(box.w)}"'
            f' height="{num(box.h)}"{radius} fill="{fill}"{extra}/>'
        )

    def circle(self, center: Point, r: float, fill: str, extra: str = "") -> None:
        """Draw a circle."""
        self.add(
            f'<circle cx="{num(center[0])}" cy="{num(center[1])}" r="{num(r)}"'
            f' fill="{fill}"{extra}/>'
        )

    def stroke(self, d: str, color: str, width: float = 2, extra: str = "") -> None:
        """Draw an open line with round ends."""
        self.add(
            f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{num(width)}"'
            f' stroke-linecap="round" stroke-linejoin="round"{extra}/>'
        )

    def text(  # noqa: PLR0913 - two of them are optional keywords
        self,
        at: Point,
        text: str,
        style: Type,
        fill: str,
        *,
        anchor: Anchor = "start",
        room: float | None = None,
    ) -> float:
        """Draw a text run on its baseline and return its width.

        ``room`` is the width it must fit in; a longer text fails the build.
        """
        glyphs, advance = shape(text, style.weight)
        width = advance * style.size
        if room is not None and width > room:
            msg = f"{text!r} is {width:.0f} px wide, room for {room:.0f}"
            raise ValueError(msg)
        x, y = at
        x -= {"start": 0, "middle": width / 2, "end": width}[anchor]
        self.texts.append((text, Box(x, y - 0.74 * style.size, width, style.size)))
        uses = []
        for glyph, offset in glyphs:
            if not outline(glyph, style.weight):
                continue
            key = (glyph, style.weight)
            name = self.glyphs.setdefault(key, f"g{len(self.glyphs)}")
            uses.append(f'<use href="#{name}" x="{num(offset * EM)}"/>')
        self.add(
            f'<g fill="{fill}" transform="translate({num(x, 2)} {num(y, 2)})'
            f' scale({num(style.size / EM, 3)})">{"".join(uses)}</g>'
        )
        return width

    def dot(self, center: Point, color: str, soft: str, r: float = 5) -> None:
        """Draw a status dot with its halo."""
        self.circle(center, r + 4, soft)
        self.circle(center, r, color)

    def card(self, box: Box, *, r: float = 12, stroke: str | None = None) -> None:
        """Draw a card: hairline border and a hint of depth."""
        t = self.theme
        if t is LIGHT:
            self.rect(box, t.line, r=r)
            box = Box(box.x, box.y, box.w, box.h - 2)
        self.rect(box, t.card, r=r, stroke=stroke or t.line)

    def pill(self, center: Point, text: str, color: str, soft: str) -> Box:
        """Draw a small label centred on a point."""
        width = measure(text, STRONG) + PILL_PAD
        box = Box(center[0] - width / 2, center[1] - 17, width, 34)
        self.rect(box, soft, r=17, stroke=color)
        self.text(
            (box.cx, box.cy + 6.8), text, STRONG, self.theme.text, anchor="middle"
        )
        return box

    def wire(self, points: Sequence[Point], look: Wire) -> None:
        """Draw a connection whose tip touches the last point."""
        *_, (px, py), (ex, ey) = points
        length = abs(ex - px) + abs(ey - py)
        ux, uy = (ex - px) / length, (ey - py) / length
        body = list(points)
        if look.arrow:
            body[-1] = (ex - ux * (ARROW - 1), ey - uy * (ARROW - 1))
        d = rounded(body, CORNER)
        if look.dashed:
            flow = ' class="d"' if look.flow else ""
            self.stroke(d, look.color, 2, f' stroke-dasharray="6 9"{flow}')
        else:
            self.stroke(d, look.color, 2)
            if look.flow:
                start, gap = resting_dots(body)
                self.stroke(
                    d,
                    look.color,
                    7,
                    f' class="f" style="--a:{-start}px;--b:{-start - gap}px"'
                    f' stroke-dashoffset="{-start}"'
                    f' stroke-dasharray=".01 {gap - 0.01}"',
                )
        if look.arrow:
            bx, by = ex - ux * ARROW, ey - uy * ARROW
            nx, ny = -uy * 7, ux * 7
            self.add(
                f'<path d="M{num(ex)} {num(ey)}L{num(bx + nx)} {num(by + ny)}'
                f'L{num(bx - nx)} {num(by - ny)}z" fill="{look.color}"/>'
            )

    def check(self) -> None:
        """Fail on text that overlaps other text or leaves the picture."""
        page = Box(0, 0, self.width, self.height)
        for text, box in self.texts:
            if box.x < page.x or box.right > page.right or box.bottom > page.bottom:
                msg = f"{text!r} leaves the picture"
                raise ValueError(msg)
        for (a, box_a), (b, box_b) in combinations(self.texts, 2):
            if box_a.overlaps(box_b):
                msg = f"{a!r} overlaps {b!r}"
                raise ValueError(msg)

    def svg(self) -> str:
        """Return the finished document."""
        self.check()
        glyphs = "".join(
            f'<path id="{name}" d="{outline(*key)}"/>'
            for key, name in self.glyphs.items()
        )
        size = f"{num(self.width)} {num(self.height)}"
        width, height = size.split()
        style = (
            ".f{animation:f 2.2s linear infinite}.d{animation:d 1.2s linear infinite}"
            "@keyframes f{from{stroke-dashoffset:var(--a)}"
            "to{stroke-dashoffset:var(--b)}}"
            "@keyframes d{to{stroke-dashoffset:-15px}}"
            "@media (prefers-reduced-motion:reduce){.f,.d{animation:none}}"
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}"'
            f' height="{height}" viewBox="0 0 {size}" role="img"'
            f' aria-labelledby="t d"><title id="t">{escape(self.title)}</title>'
            f'<desc id="d">{escape(self.desc)}</desc><style>{style}</style>'
            f"<defs>{glyphs}{''.join(self.defs)}</defs>{''.join(self.items)}</svg>\n"
        )


def spread(start: float, size: float, gap: float, count: int) -> list[float]:
    """Return the left edges of ``count`` equal columns."""
    return [start + i * (size + gap) for i in range(count)]
