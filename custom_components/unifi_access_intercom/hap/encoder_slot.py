"""Which live view is encoded here: for the night picture or for info cards.

The Intercom offers no exposure or night mode, so in the dark the picture is
filtered here. That costs more than a CPU core of a Pi 4, so only one live
view at a time gets it; recordings and further views stay copied. Snapshots
are filtered too: they are small and rare.

Info cards by day (option) need new video as well and share that one place.
The video chip of a Raspberry Pi makes it (``chip.py``), where there is one:
it has room for one video of the Intercom's full size.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Final

from .ffmpeg import chip_probe_command, encoder_probe_args, stop_process
from .redact import redact

_LOGGER = logging.getLogger(__name__)

PROBE_TIMEOUT: Final = 10.0
# A filtered live view that dies this early counts as a failed filter.
EARLY_FAILURE_S: Final = 10.0
# After a failure live views are copied for this long, then tried again.
PAUSE_S: Final = 600.0


class Making(StrEnum):
    """How the video of a live view is made."""

    COPY = "copy"  # the camera's own
    NIGHT = "night"  # filtered by ffmpeg, with info cards if there are any
    CARDS = "cards"  # info cards drawn by ffmpeg
    CHIP = "chip"  # info cards drawn on the Pi's video chip


class EncoderSlot:
    """The one place for an encoded live view; shared by all doorbells."""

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
        # Whether the Pi's video chip encodes for ffmpeg, and whether it does
        # all the work for info cards; False until the probes say so.
        self.hardware = False
        self.chip = False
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
        """Let the video chip work on a few pictures of the real size."""
        encoded = await self._run(self._ffmpeg, *encoder_probe_args())
        self.hardware = bool(encoded)
        if self._always:
            # Writes nothing itself; it ends with an error if the chip did not.
            command = chip_probe_command(self._ffmpeg)
            self.chip = await self._run(*command) is not None
        _LOGGER.debug("Video chip: encodes %s, cards %s", self.hardware, self.chip)

    async def _run(self, *command: str) -> bytes | None:
        """Run a probe; return what it wrote, None if it failed."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            _LOGGER.debug("Cannot probe the video chip: %s", err)
            return None
        try:
            async with asyncio.timeout(PROBE_TIMEOUT):
                output, errors = await proc.communicate()
        except TimeoutError:
            output, errors = b"", b"no answer"
        finally:
            await stop_process(proc, grace=1)
        if proc.returncode != 0:
            _LOGGER.debug(
                "Video chip probe: %s", redact(errors.decode(errors="replace"))
            )
            return None
        return output

    def claim(self, owner: object) -> Making:
        """Say how a new live view is made; only one at a time is encoded."""
        if self._owner is not None or self.paused:
            return Making.COPY
        if self.dark:
            making = Making.NIGHT
        elif self._always:
            making = Making.CHIP if self.chip else Making.CARDS
        else:
            return Making.COPY
        self._owner = owner
        self.views += 1
        return making

    def release(self, owner: object) -> None:
        """Free it again; ignored for a live view that does not have it."""
        if self._owner == owner:
            self._owner = None

    def failed(self, owner: object) -> None:
        """Copy live views for a while after the filter failed."""
        self.release(owner)
        self.failures += 1
        self._paused_until = self._clock() + PAUSE_S
