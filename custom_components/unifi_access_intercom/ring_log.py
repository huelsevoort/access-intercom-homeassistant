"""The system log as a source of Rings: read it, hand on what is new.

As a source it is read every few seconds and tells of a Ring 2-9 s after
the press. While another source is trusted it is only watched: read every
few minutes, and at once when asked, to notice what that source missed.
``RingSource`` decides which of the two it is.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Final

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from unifi_access_intercom import (
    LogMissedCall,
    LogRing,
    SystemLogPoller,
    UnifiAccessClient,
    UnifiAccessError,
)

from .journal import Journal

_LOGGER = logging.getLogger(__package__)

# While the log is the Ring source; longer after failed reads.
POLL_S: Final = 5
POLL_MAX_S: Final = 60
# While it is only watched.
WATCH_S: Final = 300
# Every read covers more than the longest pause between two reads.
LOOKBACK: Final = timedelta(minutes=10)
# After a pause this long, what is new in the log need not be recent.
RECENT_S: Final = 120

type LogEntries = Sequence[LogRing | LogMissedCall]


class RingLog:
    """Read the system log at one of two paces."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: UnifiAccessClient,
        journal: Journal,
        on_entries: Callable[[LogEntries, bool], None],
    ) -> None:
        """Read nothing until ``async_start``.

        ``on_entries`` gets the new entries, oldest first, and whether the log
        was read moments ago: then they just happened, even if the controller's
        clock says otherwise.
        """
        self._hass = hass
        self._journal = journal
        self._on_entries = on_entries
        self._poller = SystemLogPoller(client, lookback=LOOKBACK)
        self._watch_only = False
        self._timer: CALLBACK_TYPE | None = None
        self._running = False
        self._reading = False
        self._last_read: float | None = None
        # For diagnostics: reads, and failed ones since the last good read.
        self.reads = 0
        self.failures = 0

    @property
    def polling(self) -> bool:
        """Whether the log is read every few seconds."""
        return self._running and not self._watch_only

    @callback
    def async_start(self) -> None:
        """Read the log now for a baseline, then keep reading it."""
        self._running = True
        self._schedule(0)

    @callback
    def async_stop(self) -> None:
        """Stop reading; a read under way hands on nothing."""
        self._running = False
        self._cancel()

    @callback
    def async_set_pace(self, *, watch_only: bool) -> None:
        """Read every few seconds, or every few minutes to ``watch_only``."""
        self._watch_only = watch_only
        self._schedule()

    @callback
    def async_read_in(self, seconds: float) -> None:
        """Read once at that time instead of at the next regular one."""
        self._schedule(seconds)

    @callback
    def _cancel(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

    @callback
    def _schedule(self, delay: float | None = None) -> None:
        """Read the log in ``delay`` seconds, by default as the pace asks."""
        self._cancel()
        if not self._running:
            return
        if delay is None:
            delay = (
                WATCH_S
                if self._watch_only
                else min(POLL_S * 2 ** min(self.failures, 10), POLL_MAX_S)
            )
        self._timer = async_call_later(
            self._hass, delay, HassJob(self._async_read, cancel_on_shutdown=True)
        )

    async def _async_read(self, _now: datetime) -> None:
        if self._reading:
            return
        self._reading = True
        self._cancel()
        self.reads += 1
        try:
            entries = await self._poller.poll()
        except UnifiAccessError as err:
            _LOGGER.debug("System log poll failed: %s", err)
            if self.failures == 0:
                self._journal.add("log", "could not read the system log")
            self.failures += 1
            return
        finally:
            self._reading = False
            self._schedule()
        if not self._running:
            return
        if self.failures:
            self._journal.add("log", "can read the system log again")
            self.failures = 0
            self._schedule()
        now = self._hass.loop.time()
        recent = self._last_read is not None and now - self._last_read <= RECENT_S
        self._last_read = now
        self._on_entries(entries, recent)
