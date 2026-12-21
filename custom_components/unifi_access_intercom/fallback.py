"""Ring fallback: read the system log when the webhook does not deliver.

The webhook is the Ring source (ADR 0003). Until a first valid delivery
proves the controller reaches Home Assistant, or whenever it could not be
registered, the system log is polled every few seconds and its Rings fire
the same events, 2-9 s later. A repair issue explains why when a Ring came
only through the log, or registration failed.

A proven webhook is remembered across restarts, so the controller is not
asked every few seconds until someone happens to ring. From then on the log
is only read every few minutes, and right after a missed Ring, to notice a
webhook that stopped delivering. Then the endpoint is registered anew and
the log takes over until the next delivery.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from unifi_access_intercom import (
    LogMissedCall,
    LogRing,
    RingOutcome,
    SystemLogPoller,
    UnifiAccessError,
)

from .const import CONF_WEBHOOK_CONFIRMED, DOMAIN

if TYPE_CHECKING:
    from .coordinator import (
        UnifiAccessIntercomConfigEntry,
        UnifiAccessIntercomCoordinator,
    )

_LOGGER = logging.getLogger(__package__)

# While the log is the Ring source; longer after failed reads.
POLL_S: Final = 5
POLL_MAX_S: Final = 60
# While the webhook is proven, only to notice when it stops delivering.
WATCH_S: Final = 300
# A Ring was missed: give a late delivery this long before looking.
HINT_S: Final = 3
# Every read covers more than the longest pause between two reads.
LOOKBACK: Final = timedelta(minutes=10)
# A Ring found later than this is noted but rings no doorbell any more.
FRESH: Final = timedelta(minutes=2)

ISSUE_FAILED: Final = "webhook_failed"
ISSUE_UNREACHABLE: Final = "webhook_unreachable"
ISSUE_SIGNATURE: Final = "webhook_signature"


class RingFallback:
    """Decide between webhook and log, poll the log, keep the repair issue."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiAccessIntercomConfigEntry,
        coordinator: UnifiAccessIntercomCoordinator,
    ) -> None:
        """Start in fallback mode; nothing polls until ``async_start``."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._poller = SystemLogPoller(coordinator.client, lookback=LOOKBACK)
        self._timer: CALLBACK_TYPE | None = None
        self._running = False
        self._stopped = False
        self._polling = False
        self._issue: str | None = None
        self._bad_signature = False
        self._url: str | None = None
        self._last_read: float | None = None
        self._started_at = dt_util.utcnow()
        self.confirmed = False
        # For diagnostics: reads, and failed ones since the last good read.
        self.polls = 0
        self.failures = 0

    @property
    def issue_id(self) -> str:
        """The repair issue's id, one per config entry."""
        return f"webhook_{self._entry.entry_id}"

    @property
    def active(self) -> bool:
        """Whether the log is the Ring source, polled every few seconds."""
        return self._running and not self.confirmed

    @callback
    def async_start(self) -> None:
        """Read the log now for a baseline, then keep reading it."""
        self._running = True
        self._schedule(0)

    @callback
    def async_stop(self) -> None:
        """Stop polling and drop the issue (unload)."""
        self._running = False
        self._cancel()
        self._set_issue(None)
        self._stopped = True

    # ------------------------------------------- what the webhook reports ---

    @callback
    def async_registered(self, url: str) -> None:
        """Note the endpoint is in place; a URL proven before counts as proven."""
        self._url = url
        if self._issue == ISSUE_FAILED:
            self._set_issue(None)
        proven = self._entry.data.get(CONF_WEBHOOK_CONFIRMED) == url
        if proven is not self.confirmed:
            self._set_confirmed(confirmed=proven)

    @callback
    def async_registration_failed(self, error: str) -> None:
        """No endpoint: the log is the only source until there is one."""
        self._set_issue(ISSUE_FAILED, error=error)
        if self.confirmed:
            self._set_confirmed(confirmed=False)

    @callback
    def async_webhook_delivered(self) -> None:
        """Stop the fallback: a valid delivery proved the webhook works."""
        if self.confirmed:
            return
        self._bad_signature = False
        self._remember(self._url)
        self._set_confirmed(confirmed=True)
        self._set_issue(None)

    @callback
    def async_webhook_bad_signature(self) -> None:
        """Note a delivery that failed the signature check; its Ring is lost."""
        self._bad_signature = True
        if self.confirmed:
            self._remember(None)
            self._set_confirmed(confirmed=False)

    @callback
    def async_ring_missed(self) -> None:
        """Read the log soon, in case the webhook kept this missed Ring from us."""
        if self.confirmed:
            self._schedule(HINT_S)

    @callback
    def _set_confirmed(self, *, confirmed: bool) -> None:
        self.confirmed = confirmed
        self._coordinator.journal.add(
            "webhook",
            "delivers, the log is only watched"
            if confirmed
            else "not proven, Rings come from the log",
        )
        self._schedule()

    @callback
    def _remember(self, url: str | None) -> None:
        """Keep the proven URL in the config entry (redacted in diagnostics)."""
        data = {
            k: v for k, v in self._entry.data.items() if k != CONF_WEBHOOK_CONFIRMED
        }
        if url is not None:
            data[CONF_WEBHOOK_CONFIRMED] = url
        self._hass.config_entries.async_update_entry(self._entry, data=data)

    @callback
    def _set_issue(self, key: str | None, **placeholders: str) -> None:
        # What is still under way during an unload must not leave an issue.
        if key == self._issue or self._stopped:
            return
        if self._issue is not None:
            ir.async_delete_issue(self._hass, DOMAIN, self.issue_id)
        self._issue = key
        if key is not None:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self.issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
                translation_placeholders={
                    "host": self._entry.title,
                    **placeholders,
                },
            )

    # ------------------------------------------------------ reading the log ---

    @callback
    def _cancel(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

    @callback
    def _schedule(self, delay: float | None = None) -> None:
        """Read the log in ``delay`` seconds, by default as the mode asks."""
        self._cancel()
        if not self._running:
            return
        if delay is None:
            delay = (
                WATCH_S
                if self.confirmed
                else min(POLL_S * 2 ** min(self.failures, 10), POLL_MAX_S)
            )
        self._timer = async_call_later(
            self._hass, delay, HassJob(self._async_poll, cancel_on_shutdown=True)
        )

    async def _async_poll(self, _now: datetime | None = None) -> None:
        if self._polling:
            return
        self._polling = True
        self._cancel()
        self.polls += 1
        try:
            entries = await self._poller.poll()
        except UnifiAccessError as err:
            _LOGGER.debug("System log poll failed: %s", err)
            if self.failures == 0:
                self._coordinator.journal.add("log", "could not read the system log")
            self.failures += 1
            return
        finally:
            self._polling = False
            self._schedule()
        if self._stopped:
            return
        if self.failures:
            self._coordinator.journal.add("log", "can read the system log again")
            self.failures = 0
            self._schedule()
        now = self._hass.loop.time()
        recent = (
            self._last_read is not None
            and now - self._last_read <= FRESH.total_seconds()
        )
        self._last_read = now
        for entry in entries:
            if isinstance(entry, LogRing):
                self._handle_ring(entry, recent=recent)
            elif not self.confirmed:
                self._handle_missed(entry)

    @callback
    def _handle_ring(self, ring: LogRing, *, recent: bool) -> None:
        """Fire a Ring the webhook did not tell us of, and say so.

        ``recent``: the log was read moments ago, so whatever is new in it
        just happened, even if the controller's clock says otherwise.
        """
        rings = self._coordinator.rings
        if (
            self.confirmed
            and ring.published is not None
            and (ring.published < self._started_at or rings.rang_near(ring.published))
        ):
            # Told by the webhook, to the previous instance if before a reload.
            # Any Ring at that time will do: better to overlook a lost delivery
            # than to ring twice.
            return
        if not self._coordinator.async_handle_log_ring(
            ring, max_age=None if recent else FRESH
        ):
            return
        if self.confirmed:
            _LOGGER.warning(
                "A Ring came only through the system log, the webhook stopped "
                "delivering; registering it again"
            )
            self._remember(None)
            self._set_confirmed(confirmed=False)
            if self._coordinator.webhook is not None:
                self._coordinator.webhook.async_renew()
        if self._issue != ISSUE_FAILED:
            # The webhook is registered but this Ring only came through the log.
            self._set_issue(
                ISSUE_SIGNATURE if self._bad_signature else ISSUE_UNREACHABLE
            )

    @callback
    def _handle_missed(self, missed: LogMissedCall) -> None:
        rings = self._coordinator.rings
        request_id = rings.last_open_ring(missed.intercom_id, missed.published)
        if request_id is not None and rings.async_outcome(
            request_id, RingOutcome.MISSED
        ):
            self._coordinator.journal.add("ring", "missed (log)")
