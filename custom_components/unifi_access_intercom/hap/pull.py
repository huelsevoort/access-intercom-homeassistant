"""Keep one ffmpeg reading a stream, and bring it back when it fails.

The prebuffer and the motion detector both run for months. A camera stream
ends, hangs or refuses in that time: the console updates, the Intercom
restarts, the network drops. So every way it can stop leads back to a new
attempt with a growing delay, and each outage is logged once when it starts
and once when it is over.

ffmpeg writes some hundred times a second. Waking Home Assistant's event
loop for each write costs more than the work itself, so ffmpeg gets a large
pipe that is emptied a few times a second.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import time
from collections.abc import Callable
from typing import Final

from .ffmpeg import read_errors, stop_process

_LOGGER = logging.getLogger(__name__)

PIPE_SIZE: Final = 1 << 20
DEFAULT_PIPE_SIZE: Final = 1 << 16
POLL_S: Final = 0.2
# While someone watches what comes (``Pull.watched``), they need it sooner.
WATCHED_POLL_S: Final = 0.05
# Poll a pipe that could not be made large often enough for this many bytes
# a second (the high channel has about 850 kB/s, more in bursts).
PEAK_RATE: Final = 4_000_000
# A stream that sends nothing for this long hangs: start over.
STALL_S: Final = 15.0
# Data for this long counts as recovered; the next failure is a new outage.
HEALTHY_S: Final = 30.0
# Report an outage to the owner only after this long (console updates pass).
OUTAGE_S: Final = 600.0


def enlarge(pipe: int) -> int:
    """Make a pipe large where the system allows it; return its size."""
    try:
        return fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, PIPE_SIZE)
    except AttributeError, OSError:  # not Linux, or over the user's limit
        return DEFAULT_PIPE_SIZE


class Pull:
    """Run ffmpeg while started and hand its output on in blocks."""

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        args: Callable[[], list[str]],
        on_data: Callable[[bytes], None],
        *,
        on_open: Callable[[], None] = lambda: None,
        on_outage: Callable[[str | None], None] = lambda _reason: None,
        note: Callable[[str], None] = lambda _text: None,
        ffmpeg: str = "ffmpeg",
        max_delay: float = 30.0,
        stall_s: float = STALL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Pull with ``args()``, read again at every attempt.

        ``on_open`` runs before the first block of an attempt. ``on_outage``
        gets the reason once an outage lasts, and None once it is over.
        """
        self._name = name
        self._args = args
        self._on_data = on_data
        self._on_open = on_open
        self._on_outage = on_outage
        self._note = note
        self._ffmpeg = ffmpeg
        self._max_delay = max_delay
        self._stall_s = stall_s
        self._clock = clock
        self._task: asyncio.Task[None] | None = None
        self._data_since: float | None = None
        self._outage_since: float | None = None
        self._outage_reported = False
        # How many want the data as soon as it is there.
        self.watched = 0
        self.restarts = 0
        self.last_error: str | None = None

    @property
    def running(self) -> bool:
        """Whether it is started (also while it waits for the next attempt)."""
        return self._task is not None and not self._task.done()

    @property
    def flowing(self) -> bool:
        """Whether data arrives right now."""
        return self.running and self._data_since is not None

    def start(self) -> None:
        """Start pulling (idempotent)."""
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name=f"unifi_access_intercom {self._name}"
            )

    async def stop(self) -> None:
        """Stop pulling."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._data_since = None
        self._outage_over()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            reason = await self._attempt()
            now = self._clock()
            if self._data_since is not None and now - self._data_since >= HEALTHY_S:
                delay = 1.0
            self._data_since = None
            self.restarts += 1
            self.last_error = reason
            self._failed(reason, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._max_delay)

    async def _attempt(self) -> str:
        """Run ffmpeg once; return why it ended."""
        try:
            output, sink = os.pipe()
        except OSError as err:
            return f"no pipe for ffmpeg: {err}"
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    self._ffmpeg,
                    *self._args(),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=sink,
                    stderr=asyncio.subprocess.PIPE,
                )
            finally:
                os.close(sink)
            return await self._follow(proc, output)
        except OSError as err:
            return f"ffmpeg did not start: {err}"
        finally:
            os.close(output)

    async def _follow(self, proc: asyncio.subprocess.Process, output: int) -> str:
        """Hand on what a running ffmpeg writes, until it ends or hangs."""
        assert proc.stderr is not None  # noqa: S101 - PIPE above
        errors = asyncio.get_running_loop().create_task(read_errors(proc.stderr))
        reason = "the stream ended"
        try:
            self._on_open()
            reason = await self._read(output)
        except Exception as err:
            _LOGGER.exception("%s: unexpected error, starting over", self._name)
            reason = f"unexpected {type(err).__name__}"
        finally:
            await stop_process(proc)
            detail = await errors
        return f"{reason}: {detail}" if detail else reason

    async def _read(self, output: int) -> str:
        os.set_blocking(output, False)
        size = enlarge(output)
        pause = min(POLL_S, size / PEAK_RATE)
        heard = self._clock()
        while True:
            await asyncio.sleep(min(pause, WATCHED_POLL_S) if self.watched else pause)
            try:
                data = os.read(output, size)
            except BlockingIOError:
                if self._clock() - heard >= self._stall_s:
                    return f"no data for {self._stall_s:.0f} s"
                continue
            if not data:
                return "the stream ended"
            heard = self._clock()
            if self._data_since is None:
                self._data_since = heard
            elif (
                self._outage_since is not None and heard - self._data_since >= HEALTHY_S
            ):
                self._outage_over()
            self._on_data(data)

    def _failed(self, reason: str, delay: float) -> None:
        now = self._clock()
        if self._outage_since is None:
            self._outage_since = now
            _LOGGER.warning("%s: %s; trying again", self._name, reason)
            self._note(f"{self._name} lost: {reason}")
            return
        _LOGGER.debug("%s: %s; next try in %.0f s", self._name, reason, delay)
        if not self._outage_reported and now - self._outage_since >= OUTAGE_S:
            self._outage_reported = True
            self._on_outage(reason)

    def _outage_over(self) -> None:
        if self._outage_since is None:
            return
        lasted = self._clock() - self._outage_since
        self._outage_since = None
        if self.running:
            _LOGGER.info("%s: working again after %.0f s", self._name, lasted)
            self._note(f"{self._name} back after {lasted:.0f} s")
        if self._outage_reported:
            self._outage_reported = False
            self._on_outage(None)
