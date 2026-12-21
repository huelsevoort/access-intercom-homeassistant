"""Three step pictures for the simple guide: schematic, one focal panel each.

Laid out on 840 x 380 px and rendered at twice that size.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import devices as dev
from kit import BODY, H2, LIGHT, STRONG, Box, Canvas, Type, num

if TYPE_CHECKING:
    from kit import Point, Theme

WIDTH, HEIGHT = 840, 380
TITLE = Type(23, "SemiBold")
H3 = Type(21, "SemiBold")
RAIL = 64
REPOSITORY = "https://github.com/huelsevoort/access-intercom-homeassistant"
# A console names itself; this is an example.
CONSOLE = "Dream Machine"
# Exactly the permissions named in strings.json (config.step.user.description).
PERMISSIONS = (
    ("Users and groups", "View"),
    ("Visitors", "Edit"),
    ("Locations", "Edit"),
    ("Device", "Edit"),
    ("System log", "View"),
    ("Webhooks", "Edit"),
    ("Credentials", "View"),
)


def stage(theme: Theme, title: str, active: int) -> Canvas:
    """Start a picture: an app window reduced to grey placeholders."""
    c = Canvas(theme, WIDTH, HEIGHT, title, title)
    t = theme
    c.defs.append(
        '<filter id="lift" x="-10%" y="-10%" width="120%" height="130%"'
        ' color-interpolation-filters="sRGB">'
        '<feDropShadow dx="0" dy="6" stdDeviation="12" flood-color="#000000"'
        f' flood-opacity="{t.shadow}"/></filter>'
    )
    c.rect(Box(0, 0, WIDTH, HEIGHT), t.muted if t is LIGHT else t.group, r=16)
    c.rect(Box(0, 0, WIDTH, HEIGHT), "none", r=16, stroke=t.line)
    c.rect(Box(RAIL, 1, 1, HEIGHT - 2), t.line)
    for i, y in enumerate((24, 70, 116, 162, 208, HEIGHT - 48)):
        c.rect(Box(20, y, 24, 24), t.blue if i == active else t.line_strong, r=7)
    return c


def panel(c: Canvas, box: Box) -> None:
    """Draw a raised panel."""
    c.rect(box, c.theme.card, r=12, extra=' filter="url(#lift)"')
    c.rect(box, "none", r=12, stroke=c.theme.line)


def ghost(c: Canvas, box: Box) -> None:
    """Draw a placeholder bar for something that does not matter here."""
    c.rect(box, c.theme.line, r=box.h / 2)


def button(c: Canvas, box: Box, label: str) -> None:
    """Draw a primary button."""
    c.rect(box, c.theme.blue, r=8)
    c.text((box.cx, box.cy + 7), label, STRONG, c.theme.on_blue, anchor="middle")


def entry(c: Canvas, box: Box, *, focus: bool = False) -> None:
    """Draw an input box; ``focus`` marks one to fill in."""
    t = c.theme
    c.rect(box, t.muted, r=8, stroke=t.blue if focus else t.line_strong)


def token(theme: Theme) -> Canvas:
    """Create the API token in UniFi Access."""
    t = theme
    c = stage(t, "Create an API token in UniFi Access", 5)
    dev.marker(c, (107, 44), 1)
    x = 134.0
    path = ("Settings", "Security", "Advanced", "API Token")
    for i, part in enumerate(path):
        last = i == len(path) - 1
        x += c.text((x, 52), part, TITLE, t.text if last else t.text_2)
        if not last:
            chevron(c, (x + 17, 44))
            x += 34

    box = Box(92, 78, 720, 274)
    panel(c, box)
    dev.marker(c, (box.x + 35, box.y + 34), 2)
    c.text((box.x + 58, box.y + 42), "Permissions", TITLE, t.text)
    ghost(c, Box(box.right - 176, box.y + 29, 152, 10))
    rows = 4
    col_w, row_h, top = box.w / 2, 52, box.y + 66
    for i, (name, level) in enumerate(PERMISSIONS):
        cell = Box(box.x + (i // rows) * col_w, top + (i % rows) * row_h, col_w, row_h)
        c.rect(Box(cell.x + 1, cell.y, cell.w - 2, 1), t.line)
        tick(c, (cell.x + 35, cell.cy))
        c.text((cell.x + 58, cell.cy + 7), name, BODY, t.text)
        edit = level == "Edit"
        chip = Box(cell.right - 90, cell.cy - 16, 66, 32)
        fill, edge = (t.blue_soft, t.blue) if edit else (t.muted, t.line_strong)
        c.rect(chip, fill, r=16, stroke=edge)
        c.text((chip.cx, chip.cy + 6.6), level, STRONG, t.text, anchor="middle")
    c.rect(Box(box.cx, top, 1, box.bottom - top - 1), t.line)
    c.rect(Box(box.cx, top + 3 * row_h, col_w - 1, 1), t.line)
    dev.marker(c, (box.right - 166, box.bottom - 26), 3)
    button(c, Box(box.right - 140, box.bottom - 45, 116, 38), "Create")
    return c


def tick(c: Canvas, center: Point) -> None:
    """Draw a ticked checkbox."""
    t = c.theme
    c.rect(Box(center[0] - 11, center[1] - 11, 22, 22), t.blue, r=6)
    dev.check(c, (center[0] - 0.3, center[1] + 0.8), 5, t.on_blue, 2.4)


def chevron(c: Canvas, center: Point) -> None:
    """Draw a breadcrumb chevron."""
    x, y = center
    c.stroke(f"M{num(x - 3)} {num(y - 6)}l6 6l-6 6", c.theme.text_3, 2)


def install(theme: Theme) -> Canvas:
    """Add the repository to the Marketplace from its link, then install it."""
    t = theme
    c = stage(t, "Install the integration from the Marketplace", 5)
    x = 92.0
    x += c.text((x, 53), "Settings", TITLE, t.text_2)
    chevron(c, (x + 17, 45))
    c.text((x + 34, 53), "Marketplace", TITLE, t.text)
    link = Box(652, 25, 160, 40)
    c.rect(link, t.card, r=8, stroke=t.blue)
    c.text((link.cx, link.cy + 7), "Add from link", STRONG, t.text, anchor="middle")
    dev.marker(c, (link.x - 26, link.cy), 1)

    # Labels as in the frontend of Home Assistant 2026.11 and later.
    box = Box(92, 78, 720, 190)
    panel(c, box)
    left, right = box.x + 64, box.right - 24
    c.text((box.x + 24, box.y + 37), "Add from a GitHub link", TITLE, t.text)
    c.text((left, box.y + 68), "GitHub link", BODY, t.text_2)
    url = Box(left, box.y + 77, right - left, 44)
    dev.marker(c, (box.x + 38, url.cy), 2)
    entry(c, url, focus=True)
    c.text((url.x + 14, url.cy + 7), REPOSITORY, BODY, t.text, room=url.w - 20)
    add = Box(right - 104, box.bottom - 54, 104, 38)
    button(c, add, "Add")
    dev.marker(c, (add.x - 26, add.cy), 3)
    c.text((add.x - 62, add.cy + 7), "Cancel", STRONG, t.text_2, anchor="end")

    card = Box(92, 284, 720, 74)
    panel(c, card)
    dev.intercom(c, (card.x + 38, card.cy), 58)
    c.text((left, card.cy + 8), "UniFi Access Intercom", H2, t.text)
    get = Box(right - 104, card.cy - 19, 104, 38)
    button(c, get, "Install")
    dev.marker(c, (get.x - 26, get.cy), 4)
    return c


def connect(theme: Theme) -> Canvas:
    """Paste the token for the console that was found; the camera is optional."""
    t = theme
    c = stage(t, "Connect Home Assistant to UniFi Access", 1)
    # Title and labels as in strings.json (config.step.discovery_confirm).
    box = Box(92, 24, 424, 288)
    panel(c, box)
    c.text((box.x + 24, box.y + 41), f"Connect to {CONSOLE}", TITLE, t.text)
    right = box.right - 24
    found = Box(box.x + 24, box.y + 60, box.w - 48, 72)
    c.rect(found, t.green_soft, r=10, stroke=t.green)
    dev.console(c, (found.x + 54, found.cy), 80)
    c.text((found.x + 108, found.cy - 5), CONSOLE, H3, t.text)
    c.text((found.x + 108, found.cy + 21), "192.168.1.1", BODY, t.text_2)
    c.circle((found.right - 32, found.cy), 15, t.green)
    dev.check(c, (found.right - 32.4, found.cy + 1), 7, t.card, 3)

    cy = box.y + 166
    dev.marker(c, (box.x + 38, cy), 1)
    c.text((box.x + 64, cy + 7), "API token", BODY, t.text)
    field = Box(right - 206, cy - 21, 206, 42)
    entry(c, field, focus=True)
    for i in range(12):
        c.circle((field.x + 19 + i * 15, cy), 4, t.text)
    cy = box.y + 211
    c.text((box.x + 64, cy + 7), "Verify SSL certificate", BODY, t.text_2)
    dev.toggle(c, (right, cy), on=False)
    submit = Box(right - 116, box.bottom - 54, 116, 38)
    dev.marker(c, (submit.x - 26, submit.cy), 2)
    button(c, submit, "Submit")
    hint = "If it is not found, enter its address."
    c.text((box.x + 24, 344), hint, BODY, t.text_2, room=box.w - 30)

    side = Box(540, 24, 272, 332)
    c.rect(side, t.card, r=12, stroke=t.line_strong, extra=' stroke-dasharray="6 6"')
    c.text((side.x + 24, side.y + 41), "Intercom camera", H3, t.text, room=230)
    c.text((side.x + 24, side.y + 68), "Optional", BODY, t.text_2)
    dev.footage(c, (side.cx, side.y + 143), 118)
    dev.marker(c, (side.x + 38, side.y + 239), 3)
    # Labels as in strings.json (config.step.camera.data).
    for y, label in ((218, "RTSPS URL"), (270, "UniFi OS API key")):
        field = Box(side.x + 62, side.y + y, side.w - 82, 42)
        entry(c, field)
        c.text((field.x + 14, field.cy + 7), label, BODY, t.text_2, room=field.w - 20)
    return c


BUILDERS = {"1-token": token, "2-install": install, "3-connect": connect}
