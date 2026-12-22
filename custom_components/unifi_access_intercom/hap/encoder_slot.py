"""What is encoded here: videos for the night picture or for info cards.

The Intercom offers no exposure or night mode, so in the dark the picture is
filtered here. That costs more than a CPU core of a Pi 4. Recordings stay
copied. Snapshots are filtered too: they are small and rare.

Info cards by day (option) need new video as well. The video chip of a
Raspberry Pi makes it (``chip.py``), where there is one. It also gives the video
the owner's look (``look.py``), which alone is reason enough to use it, and it
encodes the night picture, for any number of live views (``SharedVideo``).

There is one place, for one doorbell: a second decoder would hang the chip (see
``chip.Decoder``), and the processor has no time for a second video either.
Without the chip it is for one live view. All others are copied.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from enum import StrEnum
from typing import Final

from .ffmpeg import (
    chip_probe_command,
    encoder_probe_args,
    night_probe_command,
    stop_process,
)
from .look import Look
from .redact import redact

_LOGGER = logging.getLogger(__name__)

PROBE_TIMEOUT: Final = 10.0
# A live view opened while the chip is tried waits for the answer this long.
READY_S: Final = 5.0
# A filtered live view that dies this early counts as a failed filter.
EARLY_FAILURE_S: Final = 10.0
# After a failure live views are copied for this long, then tried again.
PAUSE_S: Final = 600.0
# Something for the chip to do when it is tried.
PROBE_LOOK: Final = Look(brightness=10)


class Making(StrEnum):
    """How the video of a live view is made."""

    COPY = "copy"  # the camera's own
    NIGHT = "night"  # filtered by ffmpeg, with info cards if there are any
    CARDS = "cards"  # info cards drawn by ffmpeg
    CHIP = "chip"  # info cards and look made on the Pi's video chip
    CHIP_NIGHT = "chip_night"  # filtered by ffmpeg, the rest on the chip

    @property
    def on_chip(self) -> bool:
        """Whether ``chip.py`` makes it, for any number of live views."""
        return self in (Making.CHIP, Making.CHIP_NIGHT)


class EncoderSlot:
    """The place for encoded videos; shared by all doorbells."""

    def __init__(  # noqa: PLR0913
        self,
        is_dark: Callable[[], bool],
        *,
        night: bool = True,
        always: bool = False,
        look: bool = False,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``is_dark`` is asked whenever a live view starts.

        ``night`` is the night picture, ``always`` encodes in daylight too, and
        ``look`` does if the video chip can give the video a look.
        """
        self._night = night
        self._always = always
        self._look = look
        self._is_dark = is_dark
        self._ffmpeg = ffmpeg
        self._clock = clock
        self._owner: object = None
        self._paused_until: float | None = None
        # Whether the Pi's video chip encodes for ffmpeg, and whether it does
        # all the work for info cards; False until the probes say so.
        self.hardware = False
        self.chip = False
        # Whether it does so for the night picture, except for the filters.
        self.chip_night = False
        # And whether it also gives the video a look, as the owner wants it.
        self.tones = False
        self._probed = asyncio.Event()
        self._probed.set()  # unless a probe runs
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
        self._probed.clear()
        try:
            encoded = await self._run(self._ffmpeg, *encoder_probe_args())
            self.hardware = bool(encoded)
            # They write nothing themselves, and end with an error if the chip
            # did not do its part.
            if self._night and self.hardware:
                probe = night_probe_command(self._ffmpeg)
                self.chip_night = await self._succeeds(probe)
            if self._look or self._always:
                probe = chip_probe_command(self._ffmpeg, PROBE_LOOK)
                self.chip = await self._succeeds(probe)
            self.tones = self._look and self.chip
        finally:
            self._probed.set()
        _LOGGER.debug(
            "Video chip: encodes %s, night picture %s, cards %s, look %s",
            *(self.hardware, self.chip_night, self.chip, self.tones),
        )

    async def _succeeds(self, command: list[str]) -> bool:
        return await self._run(*command) is not None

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

    async def ready(self) -> None:
        """Wait a little for a probe that runs, before a view is claimed.

        Otherwise a view right after a restart would load the processor with
        what the chip does.
        """
        with suppress(TimeoutError):
            async with asyncio.timeout(READY_S):
                await self._probed.wait()

    def claim(self, owner: object) -> Making:
        """Say how a new video is made: by the camera if there is no room."""
        # While the chip is tried, nothing else may use it.
        if self.active or self.paused or not self._probed.is_set():
            return Making.COPY
        if self.dark:
            making = Making.CHIP_NIGHT if self.chip_night else Making.NIGHT
        elif self._always:
            making = Making.CHIP if self.chip else Making.CARDS
        elif self.tones:
            making = Making.CHIP
        else:
            return Making.COPY
        self._owner = owner
        self.views += 1
        return making

    def release(self, owner: object) -> None:
        """Free it again; ignored for a video that does not have it."""
        if self._owner is owner:
            self._owner = None

    def failed(self, owner: object) -> None:
        """Copy live views for a while after the filter failed."""
        self.release(owner)
        self.failures += 1
        self._paused_until = self._clock() + PAUSE_S
