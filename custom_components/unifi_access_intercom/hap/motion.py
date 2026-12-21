"""Own motion detection on the Intercom's low channel.

Protect has no motion detection for the Intercom, so this compares small
grey frames (60x80 at 3 fps from the 360x480@15 low channel): when enough
pixels change between frames, that is motion. ffmpeg decodes, scales and
compares; Python only counts the changed pixels of each frame.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Final

from .ffmpeg import motion_args
from .pull import Pull

WIDTH: Final = 60
HEIGHT: Final = 80
FRAME: Final = WIDTH * HEIGHT
FPS: Final = 3
# A pixel counts as changed above this grey-level difference.
PIXEL_THRESHOLD: Final = 25
# Share of changed pixels that counts as motion, by sensitivity 1..100.
MIN_AREA: Final = 0.002
MAX_AREA: Final = 0.10
# Motion is reported off only after this long without any.
HOLD_S: Final = 10.0
MAX_RESTART_DELAY: Final = 60.0


def area_for_sensitivity(sensitivity: int) -> float:
    """Map a 1..100 sensitivity to the share of pixels that must change."""
    sensitivity = max(1, min(100, sensitivity))
    return MAX_AREA - (MAX_AREA - MIN_AREA) * (sensitivity - 1) / 99


class MotionDetector:
    """Report motion on/off from the changed pixels of a stream."""

    def __init__(  # noqa: PLR0913
        self,
        source: Callable[[], str],
        on_change: Callable[[bool], None],
        *,
        sensitivity: int = 50,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
        note: Callable[[str], None] = lambda _text: None,
        on_outage: Callable[[str | None], None] = lambda _reason: None,
    ) -> None:
        """Watch ``source()``; ``on_change`` gets each motion state change."""
        self._on_change = on_change
        self.sensitivity = sensitivity
        self._threshold = area_for_sensitivity(sensitivity) * FRAME
        self._clock = clock
        self._rest = b""
        self._last_motion = 0.0
        self.motion = False
        self.frames = 0
        self.pull = Pull(
            "Motion detection",
            lambda: motion_args(
                source(),
                width=WIDTH,
                height=HEIGHT,
                fps=FPS,
                threshold=PIXEL_THRESHOLD,
            ),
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
        self._set(False)  # noqa: FBT003

    def feed(self, data: bytes) -> None:
        """Take ffmpeg's output: one byte per pixel, 1 where it changed."""
        data = self._rest + data
        whole = len(data) - len(data) % FRAME
        self._rest = data[whole:]
        for start in range(0, whole, FRAME):
            self._frame(data.count(1, start, start + FRAME))

    def _frame(self, changed: int) -> None:
        self.frames += 1
        now = self._clock()
        if changed >= self._threshold:
            self._last_motion = now
            self._set(True)  # noqa: FBT003
        elif self.motion and now - self._last_motion >= HOLD_S:
            self._set(False)  # noqa: FBT003

    def _set(self, motion: bool) -> None:  # noqa: FBT001
        if motion is not self.motion:
            self.motion = motion
            self._on_change(motion)
