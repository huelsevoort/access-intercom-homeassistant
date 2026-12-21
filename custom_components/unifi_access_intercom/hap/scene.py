"""Edges of the day for the night picture, learned without anyone's help.

The camera never moves, so by day it sees the same fences, roofs and paving
that the night hides. This keeps the fine detail of several day pictures and
adds their median to a night picture, but only where the scene is still the
one that was learned: not on a car, a person or an animal, and not where the
night itself shows something else (a garage that is open by day).

After Raskar et al., "Image fusion for context enhancement" (NPAR 2004),
with these differences: the median is taken over days instead of a few
seconds, so a parked car does not become background; spots that vary from day
to day count less; the empty night is known for each kind of light; and the
detail scales the brightness of the night instead of mixing gradients, which
shifted colours.

All functions here are slow (numpy) and belong in an executor.
"""

from __future__ import annotations

import io
import threading
import zipfile
from itertools import pairwise
from pathlib import Path
from typing import Final, NamedTuple, Self

import numpy as np
from numpy.typing import NDArray
from PIL import Image

type Plane = NDArray[np.float32]

# The Intercom's picture is portrait 3:4; detail is kept at this size and
# the empty night at half of it.
WIDTH: Final = 720
HEIGHT: Final = 960
SMALL: Final = (WIDTH // 2, HEIGHT // 2)
ASPECT_TOLERANCE: Final = 0.02
FORMAT_VERSION: Final = 2

DAY_KEEP: Final = 15
DAY_NEEDED: Final = 5
NIGHTS_KEEP: Final = 4
NIGHT_KEEP: Final = 4  # pictures of one night in one kind of light
NIGHT_NEEDED: Final = 2
# With two nights known, a car parked for one of them does not count.
NIGHTS_COMPLETE: Final = 2

# Log detail is stored in a signed byte: +-1 is a factor of e.
DETAIL_SCALE: Final = 127.0
DETAIL_RADIUS: Final = 6
STRENGTH: Final = 0.7
# Median deviation of the detail between days: trusted up to the first value,
# ignored from the second (moving shadows, doors, parked cars).
SPREAD: Final = (0.10, 0.30)
# Brightness difference to the empty night (0..1): same up to the first
# value, something else from the second. Noise stays below 0.03.
CHANGE: Final = (0.03, 0.06)
# Pictures whose overall brightness (0..1) is this close were taken in the same
# light. The Intercom's floodlight comes and goes, and a lit yard has nothing
# in common with a dark one.
SAME_LIGHT: Final = 0.06
# Structure the night picture shows by itself, and how alike it must be to
# the day's (correlation) for both to be the same thing.
OWN_STRUCTURE: Final = (0.02, 0.04)
UNLIKE: Final = (-0.2, 0.0)  # negated correlation
# Where the night is this bright, strong structure of the day must be seen.
LIT: Final = (0.21, 0.25)
DAY_STRUCTURE: Final = (0.05, 0.10)
MISSING: Final = (-0.10, -0.05)  # negated share of the day's structure
# A day picture that looks this little like the learned one, several times in
# a row, means the camera was moved.
MOVED_CORRELATION: Final = 0.25
MOVED_TIMES: Final = 4
# Seconds between pictures once the first ones are there: spread over days,
# and over the kinds of light of a night.
DAY_INTERVAL_S: Final = 2 * 3600.0
NIGHT_INTERVAL_S: Final = 3 * 3600.0
JPEG_QUALITY: Final = 88


def _box(plane: Plane, radius: int) -> Plane:
    """Mean over a square, edges repeated."""
    size = 2 * radius + 1
    padded = np.pad(plane, ((radius + 1, radius), (radius + 1, radius)), mode="edge")
    total = padded.cumsum(0, dtype=np.float64).cumsum(1)
    area = total[size:, size:] - total[:-size, size:]
    area -= total[size:, :-size] - total[:-size, :-size]
    mean: Plane = (area / size**2).astype(np.float32)
    return mean


def _smooth(plane: Plane, radius: int) -> Plane:
    """Close to a Gaussian blur."""
    return _box(_box(plane, radius), radius)


def _ramp(plane: Plane, limits: tuple[float, float]) -> Plane:
    """0 up to the first limit, 1 from the second."""
    low, high = limits
    return np.clip((plane - low) / (high - low), 0, 1).astype(np.float32)


def _resize(plane: Plane, size: tuple[int, int]) -> Plane:
    """Scale a plane to (width, height)."""
    if plane.shape == size[::-1]:
        return plane
    image = Image.fromarray(plane).resize(size, Image.Resampling.BILINEAR)
    return np.asarray(image, dtype=np.float32)


def _luma(image: Image.Image, size: tuple[int, int]) -> Plane:
    grey = image.convert("L").resize(size, Image.Resampling.BILINEAR)
    return np.asarray(grey, dtype=np.float32) / np.float32(255)


def _detail(luma: Plane, radius: int, floor: float) -> Plane:
    """Fine structure as the logarithm of its ratio to the surroundings."""
    detail: Plane = np.log((luma + floor) / (_smooth(luma, radius) + floor))
    return detail


def _own_look(night: Plane, day: Plane) -> Plane:
    """1 where the night shows something else than the day did.

    ``night`` is the brightness now, ``day`` the learned detail, both small.
    """
    radius = 8
    own = _detail(_smooth(night, 1), 6, 0.05)
    own_power = _box(own * own, radius)
    day_power = _box(day * day, radius)
    shared = _box(own * day, radius)
    alike = shared / (np.sqrt(np.maximum(own_power * day_power, 0)) + 1e-4)
    different = _ramp(np.sqrt(np.maximum(own_power, 0)), OWN_STRUCTURE)
    different *= _ramp(-alike, UNLIKE)
    missing = _ramp(night, LIT) * _ramp(
        np.sqrt(np.maximum(day_power, 0)), DAY_STRUCTURE
    )
    missing *= _ramp(-shared / (day_power + 1e-4), MISSING)
    look: Plane = np.maximum(different, missing)
    return look


def _fits(image: Image.Image) -> bool:
    """Whether the whole picture of the camera is in it, not a part."""
    ratio = image.width / image.height * HEIGHT / WIDTH
    return abs(ratio - 1) < ASPECT_TOLERANCE


class Night(NamedTuple):
    """The empty yard once at night."""

    number: int  # tells nights apart
    taken: float
    light: float
    plane: NDArray[np.uint8]  # smoothed brightness

    @classmethod
    def of(cls, number: int, taken: float, plane: NDArray[np.uint8]) -> Self:
        """Note how light it was."""
        return cls(number, taken, float(np.median(plane)) / 255, plane)

    def lit_like(self, light: float) -> bool:
        """Whether it was taken in this light."""
        return abs(self.light - light) < SAME_LIGHT


class Scene:
    """What the camera sees when nothing is going on, by day and by night."""

    def __init__(self) -> None:
        """Nothing is known yet."""
        self._lock = threading.Lock()
        self.pictures = 0
        self._clear()

    def _clear(self) -> None:
        self._days: list[NDArray[np.int8]] = []
        self._nights: list[Night] = []
        self._day_at = 0.0
        self._unlike = 0
        self._learned: tuple[Plane, Plane] | None = None

    # ------------------------------------------------------------ state ---

    @property
    def days(self) -> int:
        """Day pictures known."""
        return len(self._days)

    @property
    def nights(self) -> int:
        """Night pictures known."""
        return len(self._nights)

    @property
    def lights(self) -> int:
        """Kinds of light known, such as with and without the floodlight."""
        levels = sorted(night.light for night in self._nights)
        steps = sum(b - a >= SAME_LIGHT for a, b in pairwise(levels))
        return steps + 1 if levels else 0

    @property
    def ready(self) -> bool:
        """Whether enough is known to change a picture."""
        return self.days >= DAY_NEEDED and self.nights >= NIGHT_NEEDED

    @property
    def full_nights(self) -> int:
        """Nights with enough pictures to be known by themselves."""
        numbers = [night.number for night in self._nights]
        return sum(numbers.count(n) >= NIGHT_NEEDED for n in set(numbers))

    @property
    def complete(self) -> bool:
        """Whether new pictures only replace older ones from here on."""
        return self.days >= DAY_KEEP and self.full_nights >= NIGHTS_COMPLETE

    @property
    def share(self) -> float:
        """How far it is to ``complete``, 0 to 1."""
        if self.complete:
            return 1.0
        numbers = [night.number for night in self._nights]
        counts = sorted(min(numbers.count(n), NIGHT_NEEDED) for n in set(numbers))
        needed = NIGHTS_COMPLETE * NIGHT_NEEDED
        return (self.days + sum(counts[-NIGHTS_COMPLETE:])) / (DAY_KEEP + needed)

    @property
    def looks_changed(self) -> bool:
        """Whether the last day picture did not show what was learned."""
        return self._unlike > 0

    def forget(self) -> None:
        """Start over, for example after the camera was moved."""
        with self._lock:
            self._clear()

    def day_due(self, now: float) -> bool:
        """Whether another day picture is wanted; ``now`` is wall-clock time."""
        return self.days < DAY_NEEDED or not (0 <= now - self._day_at < DAY_INTERVAL_S)

    def night_due(self, now: float, night: int) -> bool:
        """Whether another picture of this night is wanted."""
        tonight = [other for other in self._nights if other.number == night]
        return _wanted(tonight, now)

    # ------------------------------------------------------------ learn ---

    def learn_day(self, jpeg: bytes, now: float) -> bool:
        """Take a day picture; False if it does not show the known scene."""
        image = Image.open(io.BytesIO(jpeg))
        if not _fits(image):
            return False
        detail = _detail(_luma(image, (WIDTH, HEIGHT)), DETAIL_RADIUS, 0.03)
        with self._lock:
            self._day_at = now
            if self.days >= DAY_NEEDED:
                known = self._detail_and_trust()[0]
                if np.corrcoef(detail.ravel(), known.ravel())[0, 1] < MOVED_CORRELATION:
                    self._unlike += 1
                    if self._unlike < MOVED_TIMES:
                        return False
                    self._clear()
                    self._day_at = now
            self._unlike = 0
            stored = np.clip(np.rint(detail * DETAIL_SCALE), -127, 127)
            self._days = [*self._days, stored.astype(np.int8)][-DAY_KEEP:]
            self._learned = None
        return True

    def learn_night(self, jpeg: bytes, now: float, night: int) -> bool:
        """Take a filtered picture of the night numbered ``night``.

        False if tonight is known well enough in this light.
        """
        image = Image.open(io.BytesIO(jpeg))
        if not _fits(image):
            return False
        smooth = np.rint(_smooth(_luma(image, SMALL), 3) * 255).astype(np.uint8)
        new = Night.of(night, now, smooth)
        with self._lock:
            alike = [
                other
                for other in self._nights
                if other.number == night and other.lit_like(new.light)
            ]
            if not _wanted(alike, now):
                return False
            drop = alike[: -(NIGHT_KEEP - 1)]
            numbers = sorted({night, *(other.number for other in self._nights)})
            keep = numbers[-NIGHTS_KEEP:]
            self._nights = [
                other
                for other in self._nights
                if other.number in keep and not any(other is old for old in drop)
            ]
            self._nights.append(new)
        return True

    def _detail_and_trust(self) -> tuple[Plane, Plane]:
        """Median detail of the days, and how much each spot can be trusted."""
        if self._learned is None:
            stack = np.stack(self._days)
            median = np.median(stack, axis=0).astype(np.float32)
            spread = np.median(np.abs(stack - median), axis=0) / DETAIL_SCALE
            self._learned = median / DETAIL_SCALE, 1 - _ramp(spread, SPREAD)
        return self._learned

    # ---------------------------------------------------------- enhance ---

    def enhance(self, jpeg: bytes) -> bytes:
        """Add the day's detail to a filtered night picture of any size."""
        image = Image.open(io.BytesIO(jpeg))
        with self._lock:
            if not self.ready or not _fits(image):
                return jpeg
            detail, trust = self._detail_and_trust()
            nights = list(self._nights)
        now = _luma(image, SMALL)
        smooth = _smooth(now, 3)
        light = float(np.median(smooth))
        # An empty yard in another light tells nothing about this picture.
        nights = [night for night in nights if night.lit_like(light)]
        if len(nights) < NIGHT_NEEDED:
            return jpeg
        other = _ramp(_change(smooth, nights), CHANGE)
        # Grow it a little, so that nothing shows through at the outline or
        # where a dark coat is as dark as the ground behind it.
        other = np.clip(_smooth(other, 6) * 3, 0, 1)
        own_look = _own_look(now, _resize(detail, SMALL))
        same = (1 - other) * (1 - _smooth(own_look, 2))
        y, cb, cr = image.convert("YCbCr").split()
        gain = np.exp(
            STRENGTH
            * _resize(detail * trust, image.size)
            * _resize(same.astype(np.float32), image.size)
        )
        bright = np.clip(np.asarray(y, dtype=np.float32) * gain + 0.5, 0, 255)
        merged = Image.merge(
            "YCbCr", (Image.fromarray(bright.astype(np.uint8)), cb, cr)
        )
        out = io.BytesIO()
        merged.save(out, "JPEG", quality=JPEG_QUALITY)
        self.pictures += 1
        return out.getvalue()

    # ------------------------------------------------------------ store ---

    def save(self, path: Path) -> None:
        """Write what is known; replaces the file in one step."""
        with self._lock:
            days, nights = list(self._days), list(self._nights)
            day_at = self._day_at
        temporary = path.with_name(f"{path.name}.new")
        with temporary.open("wb") as file:
            temporary.chmod(0o600)
            np.savez_compressed(
                file,
                version=np.array(FORMAT_VERSION),
                days=np.array(days, np.int8).reshape(-1, HEIGHT, WIDTH),
                nights=np.array([n.plane for n in nights], np.uint8).reshape(
                    -1, *SMALL[::-1]
                ),
                night_numbers=np.array([n.number for n in nights], np.int64),
                night_times=np.array([n.taken for n in nights], np.float64),
                day_at=np.array(day_at),
            )
        temporary.replace(path)

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read a saved scene; an unreadable or older one starts empty."""
        scene = cls()
        try:
            with np.load(path, allow_pickle=False) as data:
                if int(data["version"]) != FORMAT_VERSION:
                    return scene
                days = data["days"].reshape(-1, HEIGHT, WIDTH).astype(np.int8)
                nights = data["nights"].reshape(-1, *SMALL[::-1]).astype(np.uint8)
                numbers = [int(n) for n in data["night_numbers"]]
                times = [float(t) for t in data["night_times"]]
                day_at = float(data["day_at"])
        except OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile:
            return scene
        scene._days = list(days)
        scene._nights = [
            Night.of(*known) for known in zip(numbers, times, nights, strict=False)
        ]
        scene._day_at = day_at
        return scene


def _wanted(known: list[Night], now: float) -> bool:
    """Whether another picture adds something to these of the same night."""
    if len(known) < NIGHT_NEEDED:
        return True
    return not 0 <= now - max(night.taken for night in known) < NIGHT_INTERVAL_S


def _change(now: Plane, nights: list[Night]) -> Plane:
    """Difference to the empty night; all pictures are in the same light.

    The empty night must have looked like this twice: in two nights once two
    are known well enough, so that a car parked for one night is no part of
    it, else in two pictures.
    """
    by_night: dict[int, list[Plane]] = {}
    for night in nights:
        by_night.setdefault(night.number, []).append(
            np.abs(now - night.plane.astype(np.float32) / 255)
        )
    known = [np.min(p, axis=0) for p in by_night.values() if len(p) >= NIGHT_NEEDED]
    if len(known) < 2:  # noqa: PLR2004
        known = [plane for planes in by_night.values() for plane in planes]
    second: Plane = np.partition(np.stack(known), 1, axis=0)[1]
    return second
