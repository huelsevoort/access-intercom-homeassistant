"""Own motion detection on the Intercom's low channel.

Protect has no motion detection for the Intercom, so this compares small
grey frames (60x80 at 3 fps from the 360x480@15 low channel): when enough
pixels change between frames, that is motion. Cheap enough for a Pi; the
ffmpeg decode of the low channel is the main cost.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Final

from .ffmpeg import motion_args, stop_process

_LOGGER = logging.getLogger(__name__)

WIDTH: Final = 60
HEIGHT: Final = 80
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


def changed_share(previous: bytes, current: bytes) -> float:
    """Share of pixels whose grey level changed by more than the threshold."""
    changed = sum(
        1
        for a, b in zip(previous, current, strict=True)
        if abs(a - b) > PIXEL_THRESHOLD
    )
    return changed / len(current)


class MotionDetector:
    """Report motion on/off from frame differences of a stream."""

    def __init__(
        self,
        source: str,
        on_change: Callable[[bool], None],
        *,
        sensitivity: int = 50,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Watch ``source``; ``on_change`` gets each motion state change."""
        self._source = source
        self._on_change = on_change
        self.sensitivity = sensitivity
        self._ffmpeg = ffmpeg
        self._clock = clock
        self._task: asyncio.Task[None] | None = None
        self._previous: bytes | None = None
        self._last_motion = 0.0
        self.motion = False
        self.frames = 0
        # Mean grey level (0..255) of the newest frame; None without a stream.
        self.brightness: float | None = None

    @property
    def running(self) -> bool:
        """Whether the detector is on."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start watching (idempotent)."""
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="unifi_access_intercom motion"
            )

    async def stop(self) -> None:
        """Stop watching; reports motion off if it was on."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        self._previous = None
        self._set(False)  # noqa: FBT003

    async def _run(self) -> None:
        delay = 1.0
        size = WIDTH * HEIGHT
        while True:
            proc = await asyncio.create_subprocess_exec(
                self._ffmpeg,
                *motion_args(self._source, width=WIDTH, height=HEIGHT, fps=FPS),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            started = self._clock()
            try:
                assert proc.stdout is not None  # noqa: S101 - PIPE above
                while True:
                    try:
                        frame = await proc.stdout.readexactly(size)
                    except asyncio.IncompleteReadError:
                        break
                    self.feed(frame)
            finally:
                await stop_process(proc)
                self.brightness = None
            self._previous = None
            if self._clock() - started > MAX_RESTART_DELAY:
                delay = 1.0
            _LOGGER.debug("Motion: stream ended, reopening in %.0f s", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RESTART_DELAY)

    def feed(self, frame: bytes) -> None:
        """Take one grey frame (public for tests)."""
        self.frames += 1
        self.brightness = sum(frame) / len(frame)
        now = self._clock()
        previous, self._previous = self._previous, frame
        if (
            previous is not None
            and len(previous) == len(frame)
            and changed_share(previous, frame) >= area_for_sensitivity(self.sensitivity)
        ):
            self._last_motion = now
            self._set(True)  # noqa: FBT003
            return
        if self.motion and now - self._last_motion >= HOLD_S:
            self._set(False)  # noqa: FBT003

    def _set(self, motion: bool) -> None:  # noqa: FBT001
        if motion is not self.motion:
            self.motion = motion
            self._on_change(motion)
