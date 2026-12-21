"""Which live view is encoded here: for the night picture or for info cards.

The Intercom offers no exposure or night mode, so in the dark the picture is
filtered here. That costs more than a CPU core of a Pi 4, so only one live
view at a time gets it; recordings and further views stay copied. Snapshots
are filtered too: they are small and rare.

Info cards by day (option) need an encoder as well and share that one place.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Final

from .ffmpeg import encoder_probe_args, stop_process

_LOGGER = logging.getLogger(__name__)

PROBE_TIMEOUT: Final = 10.0
# A filtered live view that dies this early counts as a failed filter.
EARLY_FAILURE_S: Final = 10.0
# After a failure live views are copied for this long, then tried again.
PAUSE_S: Final = 600.0


class NightView:
    """Decide which live view is encoded; shared by all doorbells."""

    def __init__(
        self,
        is_dark: Callable[[], bool],
        *,
        night: bool = True,
        always: bool = False,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``is_dark`` is asked whenever a live view starts.

        ``night`` is the night picture, ``always`` encodes in daylight too.
        """
        self._night = night
        self._always = always
        self._is_dark = is_dark
        self._ffmpeg = ffmpeg
        self._clock = clock
        self._owner: object | None = None
        self._paused_until: float | None = None
        # Whether the Pi's video chip encodes; False until the probe says so.
        self.hardware = False
        self.views = 0
        self.failures = 0

    @property
    def active(self) -> bool:
        """Whether a live view is being filtered."""
        return self._owner is not None

    @property
    def dark(self) -> bool:
        """Whether pictures need the night look now (snapshots need no claim)."""
        return self._night and self._is_dark()

    @property
    def paused(self) -> bool:
        """Whether live views are copied because encoding failed lately."""
        return self._paused_until is not None and self._clock() < self._paused_until

    async def probe(self) -> None:
        """Let the video chip encode a few frames of the real size."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self._ffmpeg,
                *encoder_probe_args(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            _LOGGER.debug("Night picture: no ffmpeg to probe (%s)", err)
            return
        try:
            async with asyncio.timeout(PROBE_TIMEOUT):
                encoded, _ = await proc.communicate()
        except TimeoutError:
            encoded = b""
        finally:
            await stop_process(proc, grace=1)
        self.hardware = proc.returncode == 0 and bool(encoded)
        _LOGGER.debug(
            "Night picture encodes in %s", "hardware" if self.hardware else "software"
        )

    def claim(self, owner: object) -> bool:
        """Give the encoder to a live view if it is needed and free."""
        if self._owner is not None or self.paused:
            return False
        if not (self._always or self.dark):
            return False
        self._owner = owner
        self.views += 1
        return True

    def release(self, owner: object) -> None:
        """Free it again; ignored for a live view that does not have it."""
        if self._owner == owner:
            self._owner = None

    def failed(self, owner: object) -> None:
        """Copy live views for a while after the filter failed."""
        self.release(owner)
        self.failures += 1
        self._paused_until = self._clock() + PAUSE_S
