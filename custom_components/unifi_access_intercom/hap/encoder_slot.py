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
    fine_night_probe_command,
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
# After a failure live views are copied for this long, then tried again. If it
# had worked, one more try comes first, but only one in this time.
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
        # Turned off for now in Apple Home; what it learned stays.
        self.night_off = False
        self._always = always
        self._look = look
        self._is_dark = is_dark
        self._ffmpeg = ffmpeg
        self._clock = clock
        self._owner: object = None
        self._paused_until: float | None = None
        self._failed_at: float | None = None
        # Whether the Pi's video chip does all the work for info cards; False
        # until the probe says so.
        self.chip = False
        # Whether it does so for the night picture, except for the filters.
        self.chip_night = False
        # Whether it also decodes the high channel for that, and until when not.
        self._chip_fine = False
        self._coarse_until = float("-inf")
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
        return self._night and not self.night_off and self._is_dark()

    @property
    def paused(self) -> bool:
        """Whether live views are copied because encoding failed lately."""
        return self._paused_until is not None and self._clock() < self._paused_until

    @property
    def fine(self) -> bool:
        """Whether the night picture is made of the high channel."""
        return self._chip_fine and self._clock() >= self._coarse_until

    async def probe(self) -> None:
        """Let the video chip work on a few pictures of the real size."""
        self._probed.clear()
        try:
            if self._night:
                fine = await self._works(fine_night_probe_command(self._ffmpeg))
                self._chip_fine = fine
                self.chip_night = fine or await self._works(
                    night_probe_command(self._ffmpeg)
                )
            if self._look or self._always:
                probe = chip_probe_command(self._ffmpeg, PROBE_LOOK)
                self.chip = await self._works(probe)
            self.tones = self._look and self.chip
        finally:
            self._probed.set()
        _LOGGER.debug(
            "Video chip: night picture %s, of the high channel %s, cards %s, look %s",
            *(self.chip_night, self._chip_fine, self.chip, self.tones),
        )

    async def _works(self, command: list[str]) -> bool:
        """Run a probe; it ends with an error if the chip did not do its part."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            _LOGGER.debug("Cannot probe the video chip: %s", err)
            return False
        try:
            async with asyncio.timeout(PROBE_TIMEOUT):
                _, errors = await proc.communicate()
        except TimeoutError:
            errors = b"no answer"
        finally:
            await stop_process(proc, grace=1)
        if proc.returncode != 0:
            _LOGGER.debug(
                "Video chip probe: %s", redact(errors.decode(errors="replace"))
            )
            return False
        return True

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

    def failed(
        self, owner: object, *, worked: bool = False, fine: bool = False
    ) -> None:
        """Copy live views for a while after a failure.

        If the video had ``worked``, a new one may start at once instead. If it was
        a ``fine`` night picture, for a while it is made of the medium channel.
        """
        self.release(owner)
        self.failures += 1
        now, before = self._clock(), self._failed_at
        if fine:
            self._coarse_until = now + PAUSE_S
            return
        self._failed_at = now
        if not worked or (before is not None and now - before < PAUSE_S):
            self._paused_until = now + PAUSE_S
