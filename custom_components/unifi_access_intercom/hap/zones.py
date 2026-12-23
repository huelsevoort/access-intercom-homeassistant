"""Where motion counts, and what it sets off.

A zone is a polygon in the picture. *Include* zones limit motion to them,
*exclude* zones are not looked at, and a *trespass* zone reports when something
steps into it: there counts where a spot touches the ground, so somebody who
only stands in front of the zone does not trespass.

Motion always switches the motion sensor and starts recordings. On top of that
each zone, and motion as a whole, can fire an event and ring the HomeKit
doorbells.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, NamedTuple, Self

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw

type Mask = NDArray[np.bool_]

MAX_ZONES: Final = 12
MIN_POINTS: Final = 3
MAX_POINTS: Final = 24
MAX_NAME: Final = 40
# A mask is drawn this many times bigger first, to get the edges right.
FINE: Final = 4
# So many of the last pictures must show it (a raindrop shows in one).
RECENT: Final = 4
RECENT_NEEDED: Final = 3
# So many pixels of a spot must change from picture to picture for it to move,
# times the root of its size: something that moves changes along its outline.
# The flicker of a lamp's light mostly changes up to 1.4 times that, and more
# only now and then (measured for an hour at night).
MOVES: Final = 2.0
# It must do so as often within these pictures (2 s); somebody may be slow.
MOVING: Final = 10
# Who is there may stand still for so long. After that it is a change of the
# scene, such as sunlight: some of its pixels flicker, so that it never counts
# as learned, and one kept motion on for 40 minutes.
STANDING_S: Final = 60.0


class Mode(StrEnum):
    """What a zone does."""

    INCLUDE = "include"
    EXCLUDE = "exclude"
    TRESPASS = "trespass"


def _flag(raw: Mapping[str, Any], key: str) -> bool:
    value = raw.get(key, False)
    if not isinstance(value, bool):
        msg = f"{key} is not true or false"
        raise ValueError(msg)  # noqa: TRY004 - callers catch one kind
    return value


def _point(raw: Any) -> tuple[float, float]:  # noqa: ANN401
    if not isinstance(raw, Sequence) or len(raw) != 2:  # noqa: PLR2004
        msg = "a point is two numbers"
        raise ValueError(msg)
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int | float):
            msg = "a point is two numbers"
            raise ValueError(msg)  # noqa: TRY004
        if not 0 <= value <= 1:  # NaN too
            msg = "a point is outside the picture"
            raise ValueError(msg)
    return round(float(raw[0]), 4), round(float(raw[1]), 4)


@dataclass(frozen=True, slots=True)
class Zone:
    """A named polygon, in fractions of the picture."""

    name: str
    mode: Mode
    points: tuple[tuple[float, float], ...]
    event: bool = False
    ring: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Self:
        """Check stored or posted data; ``ValueError`` if it is no zone."""
        name, points = raw.get("name"), raw.get("points")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= MAX_NAME:
            msg = "a zone needs a short name"
            raise ValueError(msg)
        if not isinstance(points, list) or not (
            MIN_POINTS <= len(points) <= MAX_POINTS
        ):
            msg = f"a zone has {MIN_POINTS} to {MAX_POINTS} points"
            raise ValueError(msg)
        mode = Mode(raw.get("mode", ""))
        acts = mode is not Mode.EXCLUDE
        return cls(
            name.strip(),
            mode,
            tuple(_point(point) for point in points),
            event=acts and _flag(raw, "event"),
            ring=acts and _flag(raw, "ring"),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return it as stored."""
        return {
            "name": self.name,
            "mode": self.mode.value,
            "points": [list(point) for point in self.points],
            "event": self.event,
            "ring": self.ring,
        }

    def mask(self, width: int, height: int) -> Mask:
        """Return which pixels of a small picture lie in it."""
        size = (width * FINE, height * FINE)
        image = Image.new("L", size)
        ImageDraw.Draw(image).polygon(
            [(x * size[0], y * size[1]) for x, y in self.points], fill=255
        )
        small = image.resize((width, height), Image.Resampling.BOX)
        return np.asarray(small) >= 128  # noqa: PLR2004 - half of the pixel


@dataclass(frozen=True, slots=True)
class MotionSetup:
    """All zones, and what motion as a whole sets off."""

    zones: tuple[Zone, ...] = ()
    event: bool = False
    ring: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Self:
        """Check stored or posted data; ``ValueError`` if something is wrong."""
        zones = raw.get("zones", [])
        if not isinstance(zones, list) or len(zones) > MAX_ZONES:
            msg = f"up to {MAX_ZONES} zones"
            raise ValueError(msg)
        found = tuple(Zone.from_dict(zone) for zone in zones)
        if len({zone.name.casefold() for zone in found}) < len(found):
            msg = "two zones have the same name"
            raise ValueError(msg)
        return cls(found, event=_flag(raw, "event"), ring=_flag(raw, "ring"))

    def as_dict(self) -> dict[str, Any]:
        """Return it as stored."""
        return {
            "zones": [zone.as_dict() for zone in self.zones],
            "event": self.event,
            "ring": self.ring,
        }

    @property
    def fires_events(self) -> bool:
        """Whether anything fires an event."""
        return self.event or any(zone.event for zone in self.zones)


@dataclass(frozen=True, slots=True)
class Alert:
    """Motion began: in a zone, or anywhere it counts (no zone)."""

    zone: Zone | None
    event: bool
    ring: bool


class Seen(NamedTuple):
    """A spot of a picture, and how many of its pixels just changed."""

    mask: Mask
    moved: int

    @property
    def moves(self) -> bool:
        """Whether it moves, unlike the light of a lamp that went on."""
        return self.moved >= MOVES * math.sqrt(np.count_nonzero(self.mask))


class Presence:
    """Whether something is there, from what the last pictures show."""

    def __init__(self, hold_s: float) -> None:
        """Nothing is there; it counts as gone after ``hold_s`` without it."""
        self._hold_s = hold_s
        self._recent = 0
        self._moving = 0
        self._last = 0.0
        self._moved = 0.0
        self.there = False

    def update(self, seen: bool, moves: bool, now: float) -> bool:  # noqa: FBT001
        """Take the next picture; return whether something just arrived.

        It must move to arrive: a lamp lights up its surroundings at once, and
        then nothing changes. Who is there already may stand still for a while.
        """
        self._recent = (self._recent << 1 | seen) & ((1 << RECENT) - 1)
        self._moving = (self._moving << 1 | moves) & ((1 << MOVING) - 1)
        if self._moving.bit_count() >= RECENT_NEEDED:
            self._moved = now
        elif not self.there:
            return False
        if self._recent.bit_count() >= RECENT_NEEDED and now - self._moved < STANDING_S:
            self._last = now
            arrived = not self.there
            self.there = True
            return arrived
        if self.there and now - self._last >= self._hold_s:
            self.there = False
        return False


class ZoneWatcher:
    """Judge the spots of each picture by the zones."""

    def __init__(
        self,
        setup: MotionSetup,
        size: tuple[int, int],
        hold_s: float,
        on_alert: Callable[[Alert], None],
    ) -> None:
        """Draw the zones for pictures of this width and height."""
        self._setup = setup
        self._on_alert = on_alert
        self._hold_s = hold_s
        masks = [(zone, zone.mask(*size)) for zone in setup.zones]
        self._acting = [(z, m) for z, m in masks if z.mode is not Mode.EXCLUDE]
        self._limited = any(z.mode is Mode.INCLUDE for z in setup.zones)
        self.looked_at: Mask = np.ones((size[1], size[0]), np.bool_)
        for zone, mask in masks:
            if zone.mode is Mode.EXCLUDE:
                self.looked_at &= ~mask
        self.reset()

    def reset(self) -> None:
        """Forget what was there."""
        self._anywhere = Presence(self._hold_s)
        self._presences = [Presence(self._hold_s) for _ in self._acting]

    @property
    def motion(self) -> bool:
        """Whether there is motion that counts."""
        return self._anywhere.there

    def judge(self, spots: Sequence[Seen], now: float) -> None:
        """Take the spots of a picture that are large enough."""
        inside = [
            [s for s in spots if _in(zone, mask, s.mask)] for zone, mask in self._acting
        ]
        counting = spots if not self._limited else [s for i in inside for s in i]
        if self._anywhere.update(bool(counting), any(s.moves for s in counting), now):
            self._on_alert(Alert(None, self._setup.event, self._setup.ring))
        for (zone, _), presence, seen in zip(
            self._acting, self._presences, inside, strict=True
        ):
            if presence.update(bool(seen), any(s.moves for s in seen), now):
                self._on_alert(Alert(zone, zone.event, zone.ring))


def _in(zone: Zone, mask: Mask, spot: Mask) -> bool:
    if zone.mode is Mode.TRESPASS:
        return bool(mask[foot(spot)])
    # A quarter of it: more than an arm or a shadow that reaches in. Or a
    # quarter of the zone: somebody close by is larger than a small zone.
    both = int((spot & mask).sum())
    return both > 0 and both * 4 >= min(int(spot.sum()), int(mask.sum()))


def foot(spot: Mask) -> tuple[int, int]:
    """Return where a spot stands (row, column): the middle of its lower edge."""
    rows = np.flatnonzero(spot.any(axis=1))
    lowest = rows[-max(1, len(rows) // 10) :]
    columns = np.flatnonzero(spot[lowest].any(axis=0))
    return int(rows[-1]), int(columns.mean())
