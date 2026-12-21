"""The four flowcharts, laid out on an 840 px wide canvas."""

from __future__ import annotations

from typing import TYPE_CHECKING

import devices as dev
from kit import BODY, H1, H2, PILL_PAD, STRONG, Box, Canvas, Wire, measure, spread

if TYPE_CHECKING:
    from collections.abc import Callable

    from kit import Point, Theme

WIDTH = 840
PAGE = Box(1, 1, WIDTH - 2, 0)
LEFT, RIGHT = 29, 811
# Where the text of a numbered card starts.
INSET = 60


def node(
    c: Canvas,
    box: Box,
    name: str,
    art: tuple[Callable[[Canvas, Point, float], None], float],
    *,
    online: bool = False,
) -> None:
    """Draw a device card: drawing on top, name and status dot below."""
    t = c.theme
    c.card(box)
    draw, size = art
    draw(c, (box.cx, box.y + (box.h - 46) / 2 + 6), size)
    lead = 20 if online else 0
    x = box.cx - (measure(name, H2) + lead) / 2
    if online:
        c.dot((x + 5, box.bottom - 27), t.green, t.green_soft)
    c.text((x + lead, box.bottom - 19), name, H2, t.text, room=box.w - 24)


def target(
    c: Canvas,
    box: Box,
    words: tuple[str, str],
    art: tuple[Callable[[Canvas, Point, float], None], float],
) -> None:
    """Draw a narrow card for something Home Assistant drives."""
    t = c.theme
    c.card(box)
    draw, size = art
    draw(c, (box.cx, box.y + 63), size)
    room = box.w - 16
    c.text((box.cx, box.y + 139), words[0], H2, t.text, anchor="middle", room=room)
    c.text((box.cx, box.y + 165), words[1], BODY, t.text_2, anchor="middle", room=room)


def titled(c: Canvas, at: Point, title: str, sub: str, room: float) -> None:
    """Draw a node title with one line below it, centred on ``at``."""
    x, y = at
    c.text((x, y - 4), title, H1, c.theme.text, room=room)
    c.text((x, y + 24), sub, BODY, c.theme.text_2, room=room)


def overview(theme: Theme) -> Canvas:
    """Show what talks to what."""
    c = Canvas(
        theme,
        WIDTH,
        884,
        "How the parts talk to each other",
        "On the local network, the Intercom, the Intercom Viewer and the Door belong "
        "to the UniFi console. Between the console and Home Assistant run four "
        "connections: live state over a WebSocket on port 12445, actions such as "
        "unlock over port 12445, Rings by webhook, and optionally the camera as an "
        "RTSPS stream on port 7441. Home Assistant then drives phone alerts, chimes "
        "and lights, dashboards, and a video doorbell in Apple Home with recording "
        "and talkback.",
    )
    t = theme
    grey, blue = Wire(t.text_3, arrow=False), Wire(t.blue)
    c.rect(Box(PAGE.x, PAGE.y, PAGE.w, 659), t.group, r=16, stroke=t.line)
    c.dot((40, 34), t.green, t.green_soft)
    c.text((58, 41), "Your local network", H2, t.text)
    c.text((RIGHT, 41), "No cloud in between", BODY, t.text_2, anchor="end")

    cols = spread(LEFT, 244, 25, 3)
    tops = [Box(x, 62, 244, 160) for x in cols]
    hub_box, ha_box = Box(230, 264, 380, 90), Box(230, 544, 380, 90)
    ports = (300, 380, 460, 540)
    outs = [Box(x, 704, 182, 180) for x in spread(LEFT, 182, 18, 4)]

    c.wire([(tops[0].cx, 222), (tops[0].cx, hub_box.cy), (230, hub_box.cy)], grey)
    c.wire([(tops[2].cx, 222), (tops[2].cx, hub_box.cy), (610, hub_box.cy)], grey)
    c.wire([(420, 222), (420, 264)], grey)
    channels(c)
    for port, out in zip(ports, outs, strict=True):
        c.wire([(port, 634), (port, 678), (out.cx, 678), (out.cx, out.y)], blue)

    node(c, tops[0], "Intercom", (dev.intercom, 105), online=True)
    node(c, tops[1], "Intercom Viewer", (dev.viewer, 104), online=True)
    node(c, tops[2], "Door", (dev.door, 100), online=True)

    c.card(hub_box)
    dev.console(c, (308, hub_box.cy), 120)
    titled(c, (386, hub_box.cy), "UniFi console", "Access and Protect", 212)
    c.card(ha_box, stroke=t.blue)
    dev.hub(c, Box(252, ha_box.cy - 29, 58, 58))
    titled(c, (330, ha_box.cy), "Home Assistant", "With this integration", 268)

    target(c, outs[0], ("Phone", "Alert with picture"), (dev.phone, 96))
    target(c, outs[1], ("Chime", "Bell or lights"), (dev.light_and_chime, 78))
    target(c, outs[2], ("Dashboard", "Camera, Door"), (dev.dashboard, 84))
    target(c, outs[3], ("Apple Home", "Video doorbell"), (dev.phone_live, 96))
    return c


def channels(c: Canvas) -> None:
    """Draw the four connections between the console and Home Assistant."""
    t = c.theme
    chips = (
        ("Live state", "WebSocket", "Port 12445"),
        ("Actions", "Unlock, visitors", "Port 12445"),
        ("Rings", "Webhook", "Under 1 s"),
        ("Camera", "RTSPS, optional", "Port 7441"),
    )
    for i, (x, port, lines) in enumerate(
        zip(spread(LEFT, 182, 18, 4), (300, 380, 460, 540), chips, strict=True)
    ):
        chip = Box(x, 402, 182, 96)
        route = [(port, 354), (port, 378), (chip.cx, 378), (chip.cx, 402)]
        back = [(chip.cx, 498), (chip.cx, 520), (port, 520), (port, 544)]
        if lines[0] == "Actions":
            c.wire([*reversed(back)], Wire(t.blue, arrow=False))
            c.wire([*reversed(route)], Wire(t.blue))
        else:
            dashed = i == len(chips) - 1
            c.wire(route, Wire(t.blue, arrow=False, dashed=dashed))
            c.wire(back, Wire(t.blue, dashed=dashed))
        c.card(chip, r=10)
        c.text((chip.cx, 431), lines[0], H2, t.text, anchor="middle", room=166)
        c.text((chip.cx, 458), lines[1], BODY, t.text_2, anchor="middle", room=166)
        c.text((chip.cx, 484), lines[2], BODY, t.text_2, anchor="middle", room=166)


def ring(theme: Theme) -> Canvas:
    """Show what happens when someone rings."""
    c = Canvas(
        theme,
        WIDTH,
        960,
        "What happens when someone rings",
        "A visitor taps Flat 2 on the Intercom. The UniFi console reports the Ring to "
        "Home Assistant by webhook in under a second. The integration checks the "
        "webhook every hour and registers it again if needed. Until the first "
        "delivery, and whenever the webhook fails, Home Assistant reads the system "
        "log every 5 seconds instead, which is 2 to 9 seconds late. A Ring seen by "
        "both fires once. The doorbells of the Intercom and of Flat 2 fire ring, then "
        "answered or missed, and start your automation. If Flat 2 is synced to Apple "
        "Home, its HomeKit doorbell rings directly, without an automation.",
    )
    t = theme
    left, right = LEFT, 440
    wide, home = 371, 466

    c.rect(Box(PAGE.x, PAGE.y, PAGE.w, 264), t.group, r=16, stroke=t.line)
    c.dot((40, 34), t.green, t.green_soft)
    c.text((58, 41), "UniFi Access", H2, t.text)
    tap, con = Box(left, 62, wide, 176), Box(right, 62, wide, 176)
    hook, log = Box(right, 312, wide, 110), Box(left, 312, wide, 110)
    c.wire([(tap.right, tap.cy), (con.x, con.cy)], Wire(t.text_3))
    c.wire([(hook.cx, con.bottom), (hook.cx, hook.y)], Wire(t.blue, arrow=False))
    c.wire([(hook.cx, hook.bottom), (hook.cx, home)], Wire(t.blue))
    c.wire(
        [(520, con.bottom), (520, 288), (log.cx, 288), (log.cx, log.y)],
        Wire(t.text_3, dashed=True, arrow=False),
    )
    c.wire([(log.cx, log.bottom), (log.cx, home)], Wire(t.text_3, dashed=True))

    c.card(tap)
    c.defs.append(
        f'<clipPath id="tap"><rect x="{tap.x}" y="{tap.y + 1}" width="{tap.w}"'
        f' height="{tap.h - 4}" rx="11"/></clipPath>'
    )
    c.add('<g clip-path="url(#tap)">')
    dev.intercom(c, (tap.x + 92, 280), 408, names=("Flat 1", "Flat 2", "Flat 3"))
    c.add("</g>")
    c.text((tap.x + 188, tap.cy - 4), "Visitor taps", H1, t.text, room=170)
    c.text((tap.x + 188, tap.cy + 28), "Flat 2", H1, t.blue, room=170)

    c.card(con)
    dev.console(c, (con.cx, con.y + 60), 190)
    c.text((con.cx, con.y + 131), "UniFi console", H1, t.text, anchor="middle")
    c.text((con.cx, con.y + 157), "Reports the Ring", BODY, t.text_2, anchor="middle")

    source(
        c,
        hook,
        (t.green, t.green_soft),
        ("Webhook", "< 1 s", "Sent by the console", "Checked hourly, repairs itself"),
    )
    source(
        c,
        log,
        (t.amber, t.amber_soft),
        (
            "System log",
            "2\u20139 s",
            "Steps in if the webhook fails",
            "Then read every 5 s",
        ),
    )
    ring_events(c, Box(PAGE.x, home, PAGE.w, 493))
    return c


def source(
    c: Canvas, box: Box, colors: tuple[str, str], words: tuple[str, str, str, str]
) -> None:
    """Draw one of the two ways a Ring reaches Home Assistant."""
    t = c.theme
    c.card(box)
    c.dot((box.x + 27, box.y + 31), *colors)
    name, delay, *lines = words
    c.text((box.x + 47, box.y + 39), name, H2, t.text)
    c.text((box.right - 20, box.y + 40), delay, H1, t.text, anchor="end")
    for i, line in enumerate(lines):
        c.text((box.x + 47, box.y + 67 + i * 26), line, BODY, t.text_2, room=310)


def ring_events(c: Canvas, group: Box) -> None:
    """Draw the Home Assistant half: one Ring, two doorbells, what follows."""
    t = c.theme
    c.rect(group, t.group, r=16, stroke=t.line)
    dev.hub(c, Box(LEFT, group.y + 18, 56, 56))
    titled(
        c,
        (LEFT + 74, group.y + 46),
        "Home Assistant",
        "Seen by both? It still fires only once.",
        600,
    )
    rule, blue = group.y + 92, Wire(t.blue)
    c.rect(Box(group.x, rule, group.w, 1), t.line)
    cards = [Box(x, rule + 38, 371, 126) for x in (LEFT, 440)]
    then = [Box(x, rule + 212, 371, 164) for x in (LEFT, 440)]
    for box, name, sub in zip(
        cards, ("Intercom", "Flat 2"), ("every Ring", "only its own"), strict=True
    ):
        c.wire([(box.cx, rule), (box.cx, box.y)], blue)
        c.card(box)
        dev.bell(c, (box.x + 32, box.y + 34), 28, t.blue)
        c.text((box.x + 58, box.y + 42), name, H2, t.text)
        c.text((box.right - 18, box.y + 41), sub, BODY, t.text_2, anchor="end")
        states(c, (box.x + 18, box.y + 90))
    (first, flat), (yours, apple) = cards, then
    c.wire([(first.cx, first.bottom), (first.cx, yours.y)], blue)
    c.wire([(flat.cx, flat.bottom), (flat.cx, apple.y)], Wire(t.blue, dashed=True))
    middle = (flat.bottom + yours.y) / 2 - 3
    c.wire([(500, flat.bottom), (500, middle), (330, middle), (330, yours.y)], blue)

    for box, name, sub in (
        (yours, "Your automation", "Alert, chime, open the Door"),
        (apple, "Apple Home", "Optional, needs no automation"),
    ):
        c.card(box)
        c.text((box.x + 20, box.y + 37), name, H2, t.text)
        c.text((box.x + 20, box.y + 64), sub, BODY, t.text_2, room=box.w - 40)
    y = yours.y + 117
    dev.phone(c, (yours.x + 60, y), 72)
    dev.light_and_chime(c, (yours.cx, y), 60)
    dev.door(c, (yours.right - 60, y), 70)
    dev.phone_live(c, (apple.x + 48, y), 72)
    dev.watch(c, (apple.x + 119, y), 65)
    dev.speaker(c, (apple.x + 197, y + 4), 49)
    dev.television(c, (apple.x + 299, y + 3), 56)


def states(c: Canvas, at: Point) -> None:
    """Draw ``ring``, then ``answered`` or ``missed`` as event pills."""
    t = c.theme
    x, y = at
    for word, color, soft, link in (
        ("ring", t.blue, t.blue_soft, "→"),
        ("answered", t.green, t.green_soft, "or"),
        ("missed", t.amber, t.amber_soft, ""),
    ):
        w = measure(word, STRONG) + PILL_PAD
        c.pill((x + w / 2, y), word, color, soft)
        x += w + 9
        x += c.text((x, y + 6.8), link, BODY, t.text_2) + 9 if link else 0


def visitor(theme: Theme) -> Canvas:
    """Show how a guest gets in."""
    c = Canvas(
        theme,
        WIDTH,
        860,
        "How a guest gets in with a PIN or QR code",
        "Your script calls create_visitor. The integration checks that PIN or QR is "
        "turned on at the Intercom. If the method is off, the action is refused and "
        "nothing is created. If it is on, UniFi Access gets a visitor with a time "
        "window, and the PIN or QR code goes back to your script. The guest uses it "
        "at the Intercom and opens the Door, and Home Assistant gets an access event.",
    )
    t = theme
    lane, wide = 402, 362
    x1, x2 = 21, 457
    for x, name in ((1, "Home Assistant"), (437, "UniFi Access")):
        c.rect(Box(x, 1, lane, 858), t.group, r=16, stroke=t.line)
        c.dot((x + 34, 34), t.green, t.green_soft)
        c.text((x + 52, 42), name, H2, t.text)
    ask, test = Box(x1, 62, wide, 146), Box(x2, 62, wide, 146)
    off, made = Box(x1, 282, wide, 118), Box(x2, 282, wide, 118)
    back, event = Box(x1, 458, wide, 190), Box(x1, 706, wide, 133)
    guest = Box(x2, 458, wide, 381)
    blue, red = Wire(t.blue), Wire(t.red)
    c.wire([(ask.right, ask.cy), (test.x, test.cy)], blue)
    c.wire([(guest.cx, test.bottom), (guest.cx, made.y)], blue)
    c.wire([(515, test.bottom), (515, 243), (202, 243), (202, off.y)], red)
    c.wire([(515, made.bottom), (515, 429), (202, 429), (202, back.y)], blue)
    c.wire([(back.right, back.cy), (guest.x, back.cy)], blue)
    c.wire([(guest.x, event.cy), (event.right, event.cy)], blue)
    c.pill((guest.cx, 243), "On", t.green, t.green_soft)
    c.pill((420, 243), "Off", t.red, t.red_soft)
    for box in (ask, off, back, event, test, made, guest):
        c.card(box, stroke=t.red if box is off else None)
    for number, box, name in (
        (1, ask, "create_visitor"),
        (2, test, "Is the method on?"),
        (3, made, "Visitor created"),
        (4, back, "PIN or QR returned"),
        (5, guest, "Guest opens the Door"),
        (6, event, "Access event"),
    ):
        dev.marker(c, (box.x + 34, box.y + 35), number)
        c.text((box.x + 60, box.y + 43), name, H2, t.text, room=box.w - 70)

    request_details(c, ask, test, off)
    window(c, Box(made.x + INSET, made.y + 62, made.w - INSET - 28, 40))
    guest_details(c, back, guest, event)
    return c


def request_details(c: Canvas, ask: Box, test: Box, off: Box) -> None:
    """Fill the cards of the request, the check and the refusal."""
    t = c.theme
    called = (
        "Called by your script",
        "Alex Guest, Front door",
        "PIN, Friday to Sunday",
    )
    for i, line in enumerate(called):
        c.text((ask.x + INSET, ask.y + 75 + i * 27), line, BODY, t.text_2, room=290)

    for i, (name, on) in enumerate((("PIN entry", True), ("QR code", False))):
        y = test.y + 80 + i * 36
        c.text((test.x + INSET, y + 7), name, BODY, t.text_2)
        dev.toggle(c, (test.right - 28, y), on=on)

    c.circle((off.x + 34, off.y + 35), 15, t.red)
    dev.cross(c, (off.x + 34, off.y + 35), 5, t.on_blue, 2.6)
    c.text((off.x + INSET, off.y + 43), "Refused", H2, t.text)
    c.text((off.x + INSET, off.y + 73), "Nothing is created.", BODY, t.text_2)
    c.text((off.x + INSET, off.y + 99), "Turn it on in UniFi Access.", BODY, t.text_2)


def guest_details(c: Canvas, back: Box, guest: Box, event: Box) -> None:
    """Fill the cards of the credential, the guest and the access event."""
    t = c.theme
    dev.pin_dots(c, Box(back.x + INSET, back.y + 72, 150, 44))
    c.text((back.x + 230, back.y + 101), "or", BODY, t.text_2)
    dev.qr(c, Box(back.x + 268, back.y + 60, 68, 68))
    c.text((back.x + INSET, back.y + 162), "Your script sends it on", BODY, t.text_2)

    c.text((guest.x + INSET, guest.y + 77), "Uses it at the Intercom", BODY, t.text_2)
    dev.intercom(c, (guest.x + 92, guest.y + 228), 252, pin=True)
    dev.door(c, (guest.x + 238, guest.y + 228), 252)

    x = event.x + INSET
    for word, color, soft in (
        ("pin", t.blue, t.blue_soft),
        ("granted", t.green, t.green_soft),
    ):
        w = measure(word, STRONG) + PILL_PAD
        c.pill((x + w / 2, event.y + 86), word, color, soft)
        x += w + 9
    c.text((x + 6, event.y + 92.8), "no names", BODY, t.text_2)


def window(c: Canvas, box: Box) -> None:
    """Draw a visitor's time window: four days, three of them open."""
    t = c.theme
    days, stay = ("Fri", "Sat", "Sun", "Mon"), 3
    day = box.w / len(days)
    c.rect(Box(box.x, box.y, box.w, box.h), t.muted, r=8, stroke=t.line)
    c.rect(Box(box.x, box.y, day * stay, box.h), t.blue, r=8)
    for i, name in enumerate(days):
        ink = t.on_blue if i < stay else t.text_2
        at = (box.x + day * (i + 0.5), box.cy + 6.8)
        c.text(at, name, STRONG, ink, anchor="middle")


def homekit(theme: Theme) -> Canvas:
    """Show how the Intercom becomes a video doorbell in Apple Home."""
    c = Canvas(
        theme,
        WIDTH,
        920,
        "How the Intercom becomes a doorbell in Apple Home",
        "UniFi Protect gives Home Assistant the Intercom's video and sound, and UniFi "
        "Access reports the Rings. The integration serves one HomeKit doorbell for "
        "each Call target you sync, for example Flat 1 and Flat 2. Your Home hub, a "
        "HomePod or Apple TV, connects to them, can record the video and passes Rings "
        "on to iPhone, Apple Watch, HomePod and Apple TV. What you say on the iPhone "
        "goes back to the Intercom's speaker as talkback, which needs a UniFi OS API "
        "key.",
    )
    t = theme
    grey, blue, voice = Wire(t.text_3), Wire(t.blue), Wire(t.green)
    c.rect(Box(PAGE.x, PAGE.y, PAGE.w, 251), t.group, r=16, stroke=t.line)
    c.dot((40, 34), t.green, t.green_soft)
    c.text((58, 41), "UniFi", H2, t.text)
    c.text(
        (RIGHT, 41),
        "Protect and Access run on the console",
        BODY,
        t.text_2,
        anchor="end",
    )
    video, door, rings = (Box(x, 62, 228, 170) for x in spread(LEFT, 228, 49, 3))
    ours = Box(PAGE.x, 330, PAGE.w, 232)
    base = Box(230, 624, 380, 90)
    outs = [Box(x, 774, 182, 144) for x in spread(LEFT, 182, 18, 4)]

    c.wire([(door.x, door.cy), (video.right, video.cy)], grey)
    c.wire([(door.right, door.cy), (rings.x, rings.cy)], grey)
    for box in (video, rings):
        c.wire([(box.cx, box.bottom), (box.cx, ours.y)], blue)
    c.wire([(door.cx, ours.y), (door.cx, door.bottom)], voice)
    c.wire([(420, ours.bottom), (420, base.y)], blue)
    for x, out in zip((300, 380, 460, 540), outs, strict=True):
        end = out.cx + (30 if out is outs[0] else 0)
        c.wire([(x, base.bottom), (x, 744), (end, 744), (end, out.y)], blue)
    c.wire([(90, outs[0].y), (90, ours.bottom)], voice)
    c.pill((video.cx, 288), "Video and sound", t.blue, t.blue_soft)
    c.pill((door.cx, 288), "Talkback", t.green, t.green_soft)
    c.pill((rings.cx, 288), "Rings", t.blue, t.blue_soft)
    c.pill((90, 669), "Your voice", t.green, t.green_soft)

    node(c, video, "Protect", (dev.footage, 100))
    node(c, door, "Intercom", (dev.intercom, 112), online=True)
    node(c, rings, "Access", (dev.ringing, 74))
    served(c, ours)
    c.card(base)
    dev.home(c, Box(252, base.cy - 29, 58, 58))
    titled(c, (330, base.cy), "Home hub", "HomePod or Apple TV", 268)
    drawings = (
        ("iPhone", dev.phone_live, 84),
        ("Apple Watch", dev.watch, 76),
        ("HomePod", dev.speaker, 58),
        ("Apple TV", dev.television, 72),
    )
    for out, (name, draw, size) in zip(outs, drawings, strict=True):
        node(c, out, name, (draw, size))
    return c


def served(c: Canvas, group: Box) -> None:
    """Draw the integration with one HomeKit doorbell per Call target."""
    t = c.theme
    c.rect(group, t.group, r=16, stroke=t.blue)
    dev.hub(c, Box(LEFT, group.y + 18, 56, 56))
    titled(
        c,
        (LEFT + 74, group.y + 46),
        "Home Assistant",
        "One HomeKit doorbell for each Call target you sync",
        660,
    )
    rule = group.y + 92
    c.rect(Box(group.x + 1, rule, group.w - 2, 1), t.line)
    for x, name in zip(
        spread(LEFT, 244, 25, 3), ("Flat 1", "Flat 2", "Flat 3"), strict=True
    ):
        box = Box(x, rule + 22, 244, 96)
        c.card(box)
        dev.bell(c, (box.x + 40, box.cy - 1), 36, t.blue)
        c.text((box.x + 78, box.y + 43), name, H2, t.text)
        c.text((box.x + 78, box.y + 70), "Video doorbell", BODY, t.text_2)


BUILDERS = {
    "overview": overview,
    "ring": ring,
    "visitor": visitor,
    "homekit": homekit,
}
