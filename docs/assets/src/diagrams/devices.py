"""Own schematic drawings of the devices; no logos, no traced pictures."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kit import STRONG, Box, Type, num

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kit import Canvas, Point

# Front of the Intercom G3: 324.8 x 113.7 mm.
INTERCOM_RATIO = 113.7 / 324.8
# Front of the Intercom Viewer: 135 x 72 mm.
VIEWER_RATIO = 72 / 135
# White parts of the devices, the same in both themes.
PAPER = "#F9FAFA"
# From this width on, a drawing of the Intercom has room for its details.
FINE = 60


def intercom(
    c: Canvas,
    center: Point,
    h: float,
    *,
    names: Sequence[str] = (),
    pin: bool = False,
) -> None:
    """Draw the Intercom from the front.

    From top to bottom: light bar, camera between speaker slots, display, keypad
    and bell button. The display shows blank rows, the Call targets in ``names``,
    or a PIN that is being entered.
    """
    t = c.theme
    w = h * INTERCOM_RATIO
    body = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(body, t.body, r=w * 0.02, stroke=t.body_edge)
    inset = max(w * 0.02, 1.5)
    bar = Box(body.x + inset, body.y + inset, w - 2 * inset, h * 0.036)
    c.rect(bar, PAPER)
    eyes(c, body)
    glass = Box(body.x + 1, body.y + h * 0.1, w - 2, h * 0.62)
    c.rect(glass, t.glass)
    lcd = Box(body.x + w * 0.1, body.y + h * 0.145, w * 0.8, h * 0.51)
    c.rect(lcd, t.display, r=w * 0.015)
    if pin:
        pin_entry(c, lcd)
    elif names:
        directory(c, lcd, names)
    else:
        idle(c, lcd)
    c.rect(Box(body.cx - w * 0.05, body.y + h * 0.682, w * 0.1, h * 0.008), t.text_3)
    keypad(c, body, pressed=4 if pin else None)


def eyes(c: Canvas, body: Box) -> None:
    """Draw the camera and the speaker slots on both sides of it."""
    t = c.theme
    y, w = body.y + body.h * 0.07, body.w
    c.circle((body.cx, y), w * 0.05, t.glass, f' stroke="{t.text_3}"')
    c.circle((body.cx, y), w * 0.02, t.blue)
    fine = w > FINE
    for x in (body.x + w * 0.22, body.right - w * 0.22):
        if not fine:
            c.rect(Box(x - w * 0.1, y - w * 0.025, w * 0.2, w * 0.05), t.text_3)
            continue
        for row in range(3):
            for col in range(5):
                at = x + (col - 2 + (row % 2 - 0.5) * 0.5) * w * 0.045
                slot = Box(at - w * 0.013, y + (row - 1.3) * w * 0.032, w * 0.03, 2)
                c.rect(slot, t.glass, r=1)


def keypad(c: Canvas, body: Box, *, pressed: int | None = None) -> None:
    """Draw the twelve keys and the bell button; one key may be pressed."""
    t = c.theme
    w, h = body.w, body.h
    fine = w > FINE
    for i in range(12):
        key = (body.cx + (i % 3 - 1) * w * 0.27, body.y + h * (0.765 + i // 3 * 0.049))
        if fine:
            c.circle(key, w * 0.066, t.blue if i == pressed else t.screen_line)
        c.circle(key, w * (0.025 if fine else 0.042), PAPER)
        if i == pressed:
            c.circle(
                key,
                w * 0.13,
                PAPER,
                f' fill-opacity=".3" stroke="{PAPER}" stroke-width="2"',
            )
    pill = Box(body.cx - w * 0.15, body.y + h * 0.9365, w * 0.3, h * 0.047)
    c.rect(pill, t.screen_line if fine else PAPER, r=pill.h / 2)
    if fine:
        bell(c, (pill.cx, pill.cy), pill.h * 0.72, PAPER)


def idle(c: Canvas, lcd: Box) -> None:
    """Draw the display at rest: the time and three Call targets."""
    t = c.theme
    c.rect(
        Box(lcd.cx - lcd.w * 0.27, lcd.y + lcd.h * 0.1, lcd.w * 0.54, lcd.h * 0.12),
        PAPER,
    )
    row_h = lcd.h * 0.17
    for i in range(3):
        y = lcd.y + lcd.h * 0.36 + i * row_h * 1.2
        c.rect(Box(lcd.x + 2, y, lcd.w - 4, row_h), t.screen_line, r=1)
        c.circle((lcd.right - 2 - row_h / 2, y + row_h / 2), row_h * 0.36, t.blue)


def directory(c: Canvas, lcd: Box, names: Sequence[str]) -> None:
    """Draw the list of Call targets; the second one is being tapped."""
    t = c.theme
    for i, name in enumerate(names):
        row = Box(lcd.x + 6, lcd.y + 7 + i * 43, lcd.w - 12, 36)
        on = i == 1
        c.rect(row, t.blue if on else t.screen_line, r=5)
        c.text((row.x + 9, row.cy + 6.8), name, STRONG, t.on_blue if on else PAPER)
        call = (row.right - 18, row.cy)
        if on:
            look = f' fill-opacity=".45" stroke="{PAPER}" stroke-width="2"'
            c.circle(call, 13, PAPER, look)
        else:
            c.circle(call, 11, t.blue)
            handset(c, call, 11, t.on_blue)


def handset(c: Canvas, center: Point, h: float, color: str) -> None:
    """Draw a telephone handset."""
    x, y = center
    c.stroke(
        f"M{num(x - h * 0.36)} {num(y - h * 0.3)}q{num(h * 0.06)} {num(h * 0.6)}"
        f" {num(h * 0.66)} {num(h * 0.66)}",
        color,
        h * 0.27,
    )


def pin_entry(c: Canvas, lcd: Box) -> None:
    """Draw the display while a PIN is typed on the keypad below it."""
    t = c.theme
    digits, entered = 4, 3
    step = lcd.w * 0.2
    c.rect(
        Box(lcd.cx - lcd.w * 0.27, lcd.y + lcd.h * 0.12, lcd.w * 0.54, 7), PAPER, r=2
    )
    for i in range(digits):
        on = i < entered
        c.circle(
            (lcd.cx + (i - 1.5) * step, lcd.y + lcd.h * 0.5),
            step * 0.3,
            t.blue if on else "none",
            "" if on else f' stroke="{t.text_3}" stroke-width="1.5"',
        )
    c.rect(
        Box(lcd.cx - lcd.w * 0.36, lcd.y + lcd.h * 0.8, lcd.w * 0.72, 4), t.text_3, r=2
    )


def viewer(c: Canvas, center: Point, h: float) -> None:
    """Draw the Intercom Viewer with a call on its screen."""
    t = c.theme
    w = h * VIEWER_RATIO
    body = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(body, PAPER, r=h * 0.08, stroke=t.metal_edge)
    rim = h * 0.035
    glass = Box(body.x + rim, body.y + rim, w - 2 * rim, h - 2 * rim)
    c.rect(glass, t.glass, r=h * 0.05)
    pad = h * 0.04
    row = h * 0.13
    unlock = Box(glass.x + pad, glass.bottom - 2 * (row + pad), glass.w - 2 * pad, row)
    video = Box(unlock.x, glass.y + pad, unlock.w, unlock.y - glass.y - 2 * pad)
    c.rect(video, t.screen_line, r=h * 0.025)
    person(c, (video.cx, video.cy), video.h * 0.62, t.metal)
    c.rect(unlock, t.blue, r=h * 0.025)
    half = (unlock.w - pad) / 2
    for x, color in ((unlock.x, t.red), (unlock.right - half, t.green)):
        c.rect(Box(x, unlock.bottom + pad, half, row), color, r=h * 0.025)


def person(c: Canvas, center: Point, h: float, color: str) -> None:
    """Draw a head and shoulders."""
    x, y = center
    c.circle((x, y - h * 0.24), h * 0.22, color)
    c.add(
        f'<path d="M{num(x - h * 0.4)} {num(y + h * 0.5)}a{num(h * 0.4)}'
        f' {num(h * 0.4)} 0 0 1 {num(h * 0.8)} 0z" fill="{color}"/>'
    )


def check(c: Canvas, center: Point, s: float, color: str, width: float) -> None:
    """Draw a tick."""
    x, y = center
    c.stroke(
        f"M{num(x - s)} {num(y)}l{num(s * 0.7)} {num(s * 0.7)}l{num(s * 1.3)}"
        f" {num(-s * 1.4)}",
        color,
        width,
    )


def cross(c: Canvas, center: Point, s: float, color: str, width: float) -> None:
    """Draw an x."""
    x, y = center
    c.stroke(
        f"M{num(x - s)} {num(y - s)}l{num(2 * s)} {num(2 * s)}"
        f"M{num(x + s)} {num(y - s)}l{num(-2 * s)} {num(2 * s)}",
        color,
        width,
    )


def door(c: Canvas, center: Point, h: float) -> None:
    """Draw a front door that stands ajar, with its lock."""
    t = c.theme
    w = h * 0.56
    x, y = center[0] - w / 2, center[1] - h / 2
    c.rect(Box(x, y, w, h), t.metal, r=4, stroke=t.metal_edge)
    c.rect(Box(x + 6, y + 6, w - 12, h - 6), t.glass, r=1)
    # The leaf, opened inwards by a few degrees.
    lx, rx, top, bottom = x + 6, x + w - h * 0.17, y + 6, y + h
    c.add(
        f'<path d="M{num(lx)} {num(top)}L{num(rx)} {num(top + h * 0.06)}'
        f'L{num(rx)} {num(bottom - h * 0.02)}L{num(lx)} {num(bottom)}z"'
        f' fill="{t.blue}"/>'
    )
    inset = (rx - lx) * 0.2
    for upper, lower in ((0.16, 0.44), (0.6, 0.86)):
        c.add(
            f'<path d="M{num(lx + inset)} {num(y + h * upper)}'
            f"L{num(rx - inset)} {num(y + h * (upper + 0.02))}"
            f"V{num(y + h * (lower - 0.005))}"
            f'L{num(lx + inset)} {num(y + h * lower)}z" fill="{t.on_blue}"'
            ' fill-opacity=".16"/>'
        )
    c.circle((rx - h * 0.055, y + h * 0.52), h * 0.03, "#FFFFFF")


def console(c: Canvas, center: Point, w: float) -> None:
    """Draw a rack console: one height unit, display, ports, status light."""
    t = c.theme
    h = w * 0.3
    body = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(body, t.metal, r=w * 0.035, stroke=t.metal_edge)
    lcd = Box(body.x + w * 0.07, body.y + h * 0.2, h * 0.6, h * 0.6)
    c.rect(lcd, t.glass, r=w * 0.02)
    c.circle((lcd.cx, lcd.cy), h * 0.13, t.blue)
    port, gap = w * 0.075, w * 0.024
    left = body.right - w * 0.07 - 6 * port - 5 * gap
    for i in range(12):
        col, row = i % 6, i // 6
        c.rect(
            Box(
                left + col * (port + gap),
                body.y + h * 0.2 + row * h * 0.33,
                port,
                h * 0.27,
            ),
            t.glass,
            r=1.5,
        )
        if col < 4 - row:
            c.circle(
                (
                    left + col * (port + gap) + port / 2,
                    body.y + h * (0.335 + row * 0.33),
                ),
                w * 0.013,
                t.green,
            )


def phone(c: Canvas, center: Point, h: float) -> None:
    """Draw a phone showing a notification with a picture and a button."""
    t = c.theme
    w = h * 0.56
    body = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(body, t.metal, r=h * 0.1, stroke=t.metal_edge)
    glass = Box(body.x + 3, body.y + 3, w - 6, h - 6)
    c.rect(glass, t.glass, r=h * 0.08)
    c.rect(Box(body.cx - w * 0.14, body.y + 8, w * 0.28, 4), t.screen_line, r=2)
    note = Box(glass.x + 5, body.y + h * 0.22, glass.w - 10, h * 0.5)
    c.rect(note, PAPER, r=5)
    shot = Box(note.x + 4, note.y + 4, note.w - 8, note.h * 0.5)
    c.rect(shot, t.screen_line, r=3)
    person(c, (shot.cx, shot.cy + 2), shot.h * 0.7, t.metal)
    c.rect(Box(note.x + 4, note.bottom - h * 0.15, note.w - 8, h * 0.11), t.blue, r=3)


def phone_live(c: Canvas, center: Point, h: float) -> None:
    """Draw a phone with the Intercom's live video and two round buttons."""
    t = c.theme
    w = h * 0.52
    body = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(body, t.metal, r=h * 0.1, stroke=t.metal_edge)
    glass = Box(body.x + 3, body.y + 3, w - 6, h - 6)
    c.rect(glass, t.screen_line, r=h * 0.08)
    person(c, (glass.cx, glass.y + glass.h * 0.4), h * 0.4, t.metal)
    c.rect(
        Box(body.cx - w * 0.14, body.y + h * 0.07, w * 0.28, h * 0.035), t.glass, r=2
    )
    r = h * 0.085
    for side, color in ((-1, t.green), (1, t.blue)):
        c.circle((glass.cx + side * w * 0.2, glass.bottom - r * 1.6), r, color)


def watch(c: Canvas, center: Point, h: float) -> None:
    """Draw a wrist watch that shows a doorbell."""
    t = c.theme
    x, y = center
    w, face = h * 0.56, h * 0.62
    c.rect(Box(x - w * 0.34, y - h / 2, w * 0.68, h), t.metal_edge, r=h * 0.06)
    c.rect(Box(x + w * 0.46, y - h * 0.1, h * 0.06, h * 0.14), t.metal_edge, r=1)
    c.rect(Box(x - w / 2, y - face / 2, w, face), t.metal, r=h * 0.15)
    c.rect(Box(x - w / 2 + 3, y - face / 2 + 3, w - 6, face - 6), t.glass, r=h * 0.12)
    bell(c, (x, y), h * 0.34, t.blue)


def speaker(c: Canvas, center: Point, h: float) -> None:
    """Draw a small round smart speaker that chimes."""
    t = c.theme
    x, y = center
    w = h * 1.08
    body = Box(x - w / 2, y - h / 2, w, h)
    c.rect(body, t.metal, r=h * 0.42, stroke=t.metal_edge)
    top = f'cx="{num(x)}" cy="{num(y - h * 0.31)}" rx="{num(w * 0.27)}"'
    c.add(f'<ellipse {top} ry="{num(h * 0.1)}" fill="{t.glass}"/>')
    c.circle((x, y - h * 0.31), h * 0.05, t.blue)
    for row in range(3):
        for col in range(5 - row % 2):
            at = (x + (col - 2 + row % 2 / 2) * w * 0.17, y + h * (row * 0.15 - 0.03))
            c.circle(at, h * 0.028, t.metal_edge)


def television(c: Canvas, center: Point, h: float) -> None:
    """Draw a television with the visitor's picture in a corner."""
    t = c.theme
    x, y = center
    w, screen = h * 1.5, h * 0.84
    body = Box(x - w / 2, y - h / 2, w, screen)
    c.rect(body, t.metal, r=h * 0.06, stroke=t.metal_edge)
    glass = Box(body.x + 3, body.y + 3, w - 6, screen - 6)
    c.rect(glass, t.glass, r=h * 0.04)
    shot = Box(
        glass.right - glass.h * 0.7, glass.y + 5, glass.h * 0.7 - 5, glass.h - 10
    )
    c.rect(shot, t.screen_line, r=3)
    person(c, (shot.cx, shot.cy + 2), shot.h * 0.6, t.metal)
    for i, share in enumerate((0.32, 0.22)):
        line = Box(
            glass.x + w * 0.07, glass.y + glass.h * (0.36 + i * 0.2), w * share, 4
        )
        c.rect(line, t.screen_line, r=2)
    c.rect(Box(x - w * 0.16, y + h * 0.42, w * 0.32, h * 0.07), t.metal_edge, r=2)


def home(c: Canvas, box: Box) -> None:
    """Draw a tile with a house, for the Home hub; not the logo."""
    c.rect(box, c.theme.text, r=box.w * 0.24)
    at = f"translate({num(box.x)} {num(box.y)}) scale({num(box.w / 100, 3)})"
    c.stroke(
        "M23 50L50 26L77 50M32 46V74H68V46", c.theme.card, 6.5, f' transform="{at}"'
    )


def footage(c: Canvas, center: Point, h: float) -> None:
    """Draw the camera picture: portrait, with a visitor and a live dot."""
    t = c.theme
    w = h * 0.75
    video = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(video, t.screen_line, r=h * 0.08)
    person(c, (video.cx, video.cy + h * 0.1), h * 0.6, t.metal)
    c.circle((video.x + h * 0.12, video.y + h * 0.12), h * 0.05, t.red)


def ringing(c: Canvas, center: Point, h: float) -> None:
    """Draw a ringing bell."""
    bell(c, center, h, c.theme.blue, waves=True)


def light_and_chime(c: Canvas, center: Point, h: float) -> None:
    """Draw a lit bulb and a ringing bell."""
    t = c.theme
    x, y = center[0] - h * 0.5, center[1]
    r = h * 0.25
    c.circle((x, y - h * 0.1), r * 1.5, t.amber_soft)
    c.circle((x, y - h * 0.1), r, t.amber)
    c.rect(Box(x - r * 0.45, y + h * 0.13, r * 0.9, h * 0.09), t.metal_edge, r=1)
    c.rect(Box(x - r * 0.45, y + h * 0.25, r * 0.9, h * 0.07), t.metal_edge, r=3)
    bell(c, (center[0] + h * 0.5, y), h * 0.62, t.blue, waves=True)


def bell(
    c: Canvas, center: Point, h: float, color: str, *, waves: bool = False
) -> None:
    """Draw a bell; with ``waves`` it is ringing."""
    x, y = center
    s = h / 24
    c.add(
        f'<path transform="translate({num(x)} {num(y)}) scale({num(s, 3)})"'
        ' d="M0-11a1.8 1.8 0 0 1 1.8 1.8v.5A6.9 6.9 0 0 1 6.9-2v4.6l2 3.4a1 1 0 0'
        " 1-.9 1.500h-16a1 1 0 0 1-.9-1.500l2-3.4V-2a6.900 6.900 0 0 1 5.100"
        '-6.700v-.5A1.800 1.800 0 0 1 0-11zM-2.800 9h5.600a2.800 2.800 0 0 1-5.600 0z"'
        f' fill="{color}"/>'
    )
    if waves:
        for side in (-1, 1):
            d = "".join(
                f"M{num(x + side * s * r)} {num(y - s * v)}q{num(side * s * v * 0.6)}"
                f" {num(s * v)} 0 {num(s * 2 * v)}"
                for r, v in ((11.5, 4.5), (15.5, 7))
            )
            c.stroke(d, color, 2.5)


def dashboard(c: Canvas, center: Point, h: float) -> None:
    """Draw a wall tablet with dashboard tiles."""
    t = c.theme
    w = h * 1.45
    body = Box(center[0] - w / 2, center[1] - h / 2, w, h)
    c.rect(body, t.metal, r=h * 0.1, stroke=t.metal_edge)
    glass = Box(body.x + 4, body.y + 4, w - 8, h - 8)
    c.rect(glass, t.glass, r=h * 0.07)
    pad = h * 0.08
    video = Box(glass.x + pad, glass.y + pad, glass.w * 0.42, glass.h - 2 * pad)
    c.rect(video, t.screen_line, r=4)
    person(c, (video.cx, video.cy + 2), video.h * 0.5, t.metal)
    x = video.right + pad
    tile_w = (glass.right - pad - x - pad * 0.8) / 2
    tile_h = (video.h - pad * 0.8) / 2
    colors = (t.green, t.screen_line, t.screen_line, t.blue)
    for i, color in enumerate(colors):
        c.rect(
            Box(
                x + (i % 2) * (tile_w + pad * 0.8),
                video.y + (i // 2) * (tile_h + pad * 0.8),
                tile_w,
                tile_h,
            ),
            color,
            r=4,
        )


def hub(c: Canvas, box: Box) -> None:
    """Draw the Home Assistant tile: an automation glyph, not the logo."""
    t = c.theme
    c.rect(box, t.blue, r=box.w * 0.24)
    s = box.w
    ink = t.on_blue
    c.stroke(
        f"M{num(box.x + s * 0.34)} {num(box.cy)}H{num(box.x + s * 0.5)}"
        f"M{num(box.x + s * 0.68)} {num(box.y + s * 0.3)}H{num(box.x + s * 0.56)}"
        f"q{num(-s * 0.06)} 0 {num(-s * 0.06)} {num(s * 0.06)}v{num(s * 0.28)}"
        f"q0 {num(s * 0.06)} {num(s * 0.06)} {num(s * 0.06)}h{num(s * 0.12)}",
        ink,
        s * 0.055,
    )
    for px, py in ((0.29, 0.5), (0.71, 0.3), (0.71, 0.7)):
        c.circle((box.x + s * px, box.y + s * py), s * 0.1, ink)


def pin_dots(c: Canvas, box: Box, count: int = 4) -> None:
    """Draw a PIN as dots, one box per digit."""
    t = c.theme
    gap = 6
    w = (box.w - gap * (count - 1)) / count
    for i in range(count):
        cell = Box(box.x + i * (w + gap), box.y, w, box.h)
        c.rect(cell, t.muted, r=6, stroke=t.line_strong)
        c.circle((cell.cx, cell.cy), 4.5, t.text)


def qr(c: Canvas, box: Box) -> None:
    """Draw a pattern that reads as a QR code but holds no data."""
    t = c.theme
    c.rect(box, "#FFFFFF", r=6, stroke=t.line_strong)
    cell = (box.w - 12) / 11
    x0, y0 = box.x + 6, box.y + 6
    ink = "#212327"

    def block(col: float, row: float, size: float, color: str) -> None:
        c.rect(Box(x0 + col * cell, y0 + row * cell, size * cell, size * cell), color)

    for col, row in ((0, 0), (8, 0), (0, 8)):
        block(col, row, 3, ink)
        block(col + 0.75, row + 0.75, 1.5, "#FFFFFF")
    pattern = (
        "....X.X....",
        "....XX.....",
        ".....X.....",
        "X.XX.XX.X.X",
        ".X..XX.X.X.",
        "XX.X..XX..X",
        "..XX.X..XX.",
        "....X.XX.X.",
        "....XX..X.X",
        "....X.XX.X.",
        "....XX.X.XX",
    )
    d = "".join(
        f"M{num(x0 + col * cell, 2)} {num(y0 + row * cell, 2)}h{num(cell, 2)}"
        f"v{num(cell, 2)}h{num(-cell, 2)}z"
        for row, line in enumerate(pattern)
        for col, mark in enumerate(line)
        if mark == "X"
    )
    c.add(f'<path d="{d}" fill="{ink}"/>')


def toggle(c: Canvas, right: Point, *, on: bool) -> None:
    """Draw a switch whose right edge sits on a point."""
    t = c.theme
    box = Box(right[0] - 46, right[1] - 13, 46, 26)
    c.rect(box, t.blue if on else t.line_strong, r=13)
    c.circle((box.right - 13 if on else box.x + 13, box.cy), 9.5, "#FFFFFF")


def marker(c: Canvas, center: Point, number: int, r: float = 15) -> None:
    """Draw a numbered blue marker."""
    t = c.theme
    c.circle(center, r, t.blue)
    c.text(
        (center[0], center[1] + r * 0.42),
        str(number),
        Type(r * 1.18, "SemiBold"),
        t.on_blue,
        anchor="middle",
    )
