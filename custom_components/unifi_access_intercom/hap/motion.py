"""Own motion detection on the Intercom's low channel.

Protect has no motion detection for the Intercom, so this compares small
grey pictures (90x120 at 5 fps from the 360x480@15 low channel) with a
picture of the empty scene that it keeps learning. Comparing with the empty
scene, not with the picture before, also finds someone who stands at the door
or walks up slowly, and someone small at the end of the yard: what counts is
the size of one connected spot, not how much changed in the whole picture.

The Home hub looks at every recording itself and keeps only what the owner
chose, so a needless start costs little and a missed one is a lost clip.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Final, NamedTuple, Self

import numpy as np
from numpy.typing import NDArray

from .ffmpeg import motion_args
from .pull import Pull
from .zones import (
    MOVING,
    RECENT_NEEDED,
    STANDING_S,
    Alert,
    Mask,
    MotionSetup,
    Seen,
    ZoneWatcher,
    foot,
)

type Grey = NDArray[np.uint8]
type Plane = NDArray[np.float32]

WIDTH: Final = 90
HEIGHT: Final = 120
FRAME: Final = WIDTH * HEIGHT
FPS: Final = 5
# Size of a connected spot that counts, in pixels, by sensitivity 1..100. At
# 50 (about 40) that is a person at the other end of a yard.
MIN_SPOT: Final = 8.0
MAX_SPOT: Final = 200.0
# A pixel differs from the empty scene above this grey level, more in bright
# places, and above this many times its usual unrest (noise, leaves).
MIN_DIFFERENCE: Final = 4.0
BRIGHT_DIFFERENCE: Final = 0.06
UNREST_FACTOR: Final = 4.0
START_UNREST: Final = 1.0
MAX_UNREST: Final = 12.0
# The camera's exposure moves the whole picture; followed within these limits.
EXPOSURE_OFFSET: Final = 8.0
EXPOSURE_LIMITS: Final = (0.75, 1.33)
# Changed pixels are gathered in cells, and touching cells make a spot.
CELL: Final = 6
CELL_PIXELS: Final = 5
NEIGHBOURS: Final = [
    (down, right) for down in (-1, 0, 1) for right in (-1, 0, 1) if down or right
]
# How fast the empty scene and the unrest of its pixels are learned (share per
# picture). The unrest of leaves in the wind takes about a minute.
LEARN_SCENE: Final = 1 / (10 * FPS)
LEARN_UNREST: Final = 1 / (60 * FPS)
# What differs but has not moved for this long belongs to the scene: a parked
# car, or the place where one was.
STILL_FRAMES: Final = 20 * FPS
# So many pixels moving in a spot keep all of it from counting as still:
# someone who stands at the door moves only at the edges.
MOVING_PIXELS: Final = 3
# But a few flickering pixels must not keep it out of the scene for good: a
# patch of sunlight would hide whoever walks in front of it. So what has not
# really moved for this long belongs to the scene as well.
STANDING_FRAMES: Final = round(STANDING_S * FPS)
# What the scene looked like before is known for this long, so that a light
# that goes out, or a car that leaves, uncovers nothing new. Not for good: at
# noon somebody dressed in black looks like the yard at night.
FORMER_FRAMES: Final = 30 * 60 * FPS
# Pictures to learn from before anything counts.
WARM_UP: Final = 2 * FPS
# Motion is reported off only after this long without any (the owner can
# choose another time).
HOLD_S: Final = 20.0
MAX_RESTART_DELAY: Final = 60.0
# So many of the last times are kept, to tell what set the detection off.
KEPT_TIMES: Final = 60


def spot_for_sensitivity(sensitivity: int) -> float:
    """Map a 1..100 sensitivity to the pixels a spot must have."""
    sensitivity = max(1, min(100, sensitivity))
    return float(MAX_SPOT * (MIN_SPOT / MAX_SPOT) ** ((sensitivity - 1) / 99))


class Spot(NamedTuple):
    """Changed pixels in a group of touching cells."""

    size: int
    cells: list[tuple[int, int]]


def spots(changed: Mask) -> list[Spot]:
    """Gather the changed pixels in spots."""
    rows, columns = changed.shape[0] // CELL, changed.shape[1] // CELL
    counts = changed.reshape(rows, CELL, columns, CELL).sum(axis=(1, 3))
    left = {
        (int(row), int(column)): int(counts[row, column])
        for row, column in np.argwhere(counts >= CELL_PIXELS)
    }
    found = []
    while left:
        first, size = left.popitem()
        cells = [first]
        for row, column in cells:  # grows while it is read
            for down, right in NEIGHBOURS:
                near = (row + down, column + right)
                if near in left:
                    size += left.pop(near)
                    cells.append(near)
        found.append(Spot(size, cells))
    return found


def _place(cell: tuple[int, int]) -> tuple[slice, slice]:
    row, column = cell
    return np.s_[row * CELL : (row + 1) * CELL, column * CELL : (column + 1) * CELL]


def _mask_of(spot: Spot, changed: Mask) -> Mask:
    mask = np.zeros_like(changed)
    for place in map(_place, spot.cells):
        mask[place] = changed[place]
    return mask


@dataclass(frozen=True, slots=True)
class Sight:
    """The largest spot of a picture, in numbers (diagnostics)."""

    size: int
    # Where it stands, as fractions of the picture.
    x: float
    y: float
    # Of the picture, 0 to 255.
    brightness: int
    # Pixels of it that changed since the picture before.
    moved: int

    @classmethod
    def of(cls, seen: Seen, now: Plane) -> Self:
        """Measure a spot."""
        row, column = foot(seen.mask)
        return cls(
            int(seen.mask.sum()),
            round((column + 0.5) / WIDTH, 2),
            round((row + 0.5) / HEIGHT, 2),
            round(float(now.mean())),
            seen.moved,
        )


class SceneWatcher:
    """Find what does not belong to the scene, picture by picture."""

    def __init__(self, looked_at: Mask | None = None) -> None:
        """Know nothing yet; the first picture is taken for the empty scene."""
        self._looked_at = looked_at
        self._scene: Plane | None = None
        self._former: Plane = np.zeros((HEIGHT, WIDTH), np.float32)
        self._former_age = np.full((HEIGHT, WIDTH), FORMER_FRAMES, np.uint16)
        self._before: Plane = np.zeros((HEIGHT, WIDTH), np.float32)
        self._unrest: Plane = np.full((HEIGHT, WIDTH), START_UNREST, np.float32)
        self._still = np.zeros((HEIGHT, WIDTH), np.uint8)
        self._standing = np.zeros((HEIGHT, WIDTH), np.uint16)
        # For each pixel, in which of the last pictures its spot moved.
        self._moves = np.zeros((HEIGHT, WIDTH), np.uint16)
        self._seen = 0
        self.largest = 0
        self.sight: Sight | None = None

    def look(self, picture: Grey, needed: float) -> list[Seen]:
        """Return the spots of at least this size; none while still learning."""
        now = picture.astype(np.float32)
        if self._scene is None:
            self._scene = now.copy()
            self._before = now
        self._seen += 1
        warm = self._seen > WARM_UP
        exposure = self._exposure(now, self._scene)
        changed = self._differs(now, self._scene, exposure)
        self._return(changed & ~self._differs(now, self._former, exposure), changed)
        limit = self._limit(self._scene)
        seen = changed if self._looked_at is None else changed & self._looked_at
        found = spots(seen) if warm else []

        step = np.abs(now - self._before)
        moved: Mask = step > limit
        large = [
            Seen(mask := _mask_of(s, seen), int((moved & mask).sum()))
            for s in found
            if s.size >= needed
        ]
        largest = max(large, key=lambda s: np.count_nonzero(s.mask), default=None)
        self.sight = Sight.of(largest, now) if largest else None
        self._still[~changed] = 0
        self._keep_moving(found, moved)
        self._still[changed] += 1
        self._stand(changed, large)
        settled = (self._still >= STILL_FRAMES) | (self._standing >= STANDING_FRAMES)
        self._still[settled] = 0
        self._standing[settled] = 0
        rate = np.where(changed & warm, np.float32(0), np.float32(LEARN_SCENE))
        self._former[settled] = self._scene[settled]
        self._former_age[settled] = 0
        rate[settled] = 1
        self._scene += (now - self._scene) * rate
        # From picture to picture, so that someone who stands is no unrest.
        self._unrest += (np.minimum(step, MAX_UNREST) - self._unrest) * np.float32(
            LEARN_UNREST
        )
        self._before = now
        self.largest = max((spot.size for spot in found), default=0)
        return large

    def _keep_moving(self, found: list[Spot], moved: Mask) -> None:
        """Nothing in a spot is still while a part of it moves."""
        for spot in found:
            places = [_place(cell) for cell in spot.cells]
            if sum(int(moved[place].sum()) for place in places) >= MOVING_PIXELS:
                for place in places:
                    self._still[place] = 0

    def _stand(self, changed: Mask, large: list[Seen]) -> None:
        """Count how long each changed pixel has been in no spot that moves."""
        self._moves <<= 1
        self._moves &= (1 << MOVING) - 1
        for spot in large:
            if spot.moves:
                self._moves[spot.mask] |= 1
        self._standing += 1
        self._standing[~changed] = 0
        self._standing[np.bitwise_count(self._moves) >= RECENT_NEEDED] = 0

    def _return(self, back: Mask, changed: Mask) -> None:
        """Let the scene look again as it did before, where it does."""
        assert self._scene is not None  # noqa: S101 - look() has set it
        self._former_age[back] = 0
        old = self._former_age >= FORMER_FRAMES
        self._former[old] = self._scene[old]
        self._former_age[~old] += 1
        self._scene[back], self._former[back] = self._former[back], self._scene[back]
        changed &= ~back

    def _limit(self, scene: Plane) -> Plane:
        """Return from which difference on a pixel does not belong to it."""
        limit: Plane = np.maximum(
            MIN_DIFFERENCE + BRIGHT_DIFFERENCE * scene, UNREST_FACTOR * self._unrest
        )
        return limit

    def _differs(self, now: Plane, scene: Plane, exposure: np.float32) -> Mask:
        """Tell which pixels are not those of this scene, in this exposure."""
        expected = (scene + EXPOSURE_OFFSET) * exposure - np.float32(EXPOSURE_OFFSET)
        differs: Mask = np.abs(now - expected) > self._limit(scene)
        return differs

    @staticmethod
    def _exposure(now: Plane, scene: Plane) -> np.float32:
        """Return how much brighter this picture is than the empty scene."""
        ratio = float(
            np.median(
                (now[::3, ::3] + EXPOSURE_OFFSET) / (scene[::3, ::3] + EXPOSURE_OFFSET)
            )
        )
        return np.float32(min(max(ratio, EXPOSURE_LIMITS[0]), EXPOSURE_LIMITS[1]))


class MotionDetector:
    """Report motion on/off from the small pictures of a stream."""

    def __init__(  # noqa: PLR0913
        self,
        source: Callable[[], str],
        on_change: Callable[[bool], None],
        *,
        sensitivity: int = 50,
        hold_s: float = HOLD_S,
        setup: MotionSetup | None = None,
        on_alert: Callable[[Alert], None] = lambda _alert: None,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
        note: Callable[[str], None] = lambda _text: None,
        on_outage: Callable[[str | None], None] = lambda _reason: None,
    ) -> None:
        """Watch ``source()``; ``on_change`` gets each motion state change.

        ``on_alert`` gets each beginning, also in the zones of ``setup``.
        """
        self._on_change = on_change
        self.sensitivity = sensitivity
        self.hold_s = hold_s
        self._needed = spot_for_sensitivity(sensitivity)
        self._clock = clock
        self._rest = b""
        self._zones = ZoneWatcher(
            setup or MotionSetup(), (WIDTH, HEIGHT), hold_s, on_alert
        )
        self._watcher = SceneWatcher(self._zones.looked_at)
        self.motion = False
        self.frames = 0
        self._times: deque[dict[str, object]] = deque(maxlen=KEPT_TIMES)
        self._began = 0.0
        self.pull = Pull(
            "Motion detection",
            lambda: motion_args(source(), width=WIDTH, height=HEIGHT, fps=FPS),
            self.feed,
            on_open=self._opened,
            on_outage=on_outage,
            note=note,
            ffmpeg=ffmpeg,
            max_delay=MAX_RESTART_DELAY,
            clock=clock,
        )

    @property
    def running(self) -> bool:
        """Whether the detector is on."""
        return self.pull.running

    def start(self) -> None:
        """Start watching (idempotent)."""
        self.pull.start()

    async def stop(self) -> None:
        """Stop watching; reports motion off if it was on."""
        await self.pull.stop()
        self._set(False)  # noqa: FBT003

    def _opened(self) -> None:
        """Start afresh: motion from before the gap does not go on."""
        self._rest = b""
        self._watcher = SceneWatcher(self._zones.looked_at)
        self._zones.reset()
        self._set(False)  # noqa: FBT003

    def feed(self, data: bytes) -> None:
        """Take ffmpeg's output: small grey pictures, one byte per pixel."""
        data = self._rest + data
        whole = len(data) - len(data) % FRAME
        self._rest = data[whole:]
        for start in range(0, whole, FRAME):
            self._frame(
                np.frombuffer(data, np.uint8, FRAME, start).reshape(HEIGHT, WIDTH)
            )

    def _frame(self, picture: Grey) -> None:
        self.frames += 1
        found = self._watcher.look(picture, self._needed)
        self._zones.judge(found, self._clock())
        self._set(self._zones.motion)

    def times(self) -> list[dict[str, object]]:
        """Return the last times of motion, in numbers (diagnostics)."""
        return list(self._times)

    def _set(self, motion: bool) -> None:  # noqa: FBT001
        if motion is not self.motion:
            self.motion = motion
            if motion:
                self._began = self._clock()
                sight = self._watcher.sight
                self._times.append(
                    {
                        "at": datetime.now(UTC).isoformat(timespec="seconds"),
                        **(asdict(sight) if sight else {}),
                    }
                )
            else:
                self._times[-1]["seconds"] = round(self._clock() - self._began)
            self._on_change(motion)
