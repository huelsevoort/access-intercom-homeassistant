"""Ring fallback: poll the system log while the webhook is not confirmed.

The webhook is the Ring source (ADR 0003). Until a first valid delivery
proves the controller reaches Home Assistant, or whenever it could not be
registered, the system log is polled every few seconds and its Rings fire
the same events, 2-9 s later. A repair issue explains why when a Ring came
only through the log, or registration failed.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from unifi_access_intercom import (
    LogMissedCall,
    LogRing,
    RingOutcome,
    SystemLogPoller,
    UnifiAccessError,
)

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import (
        UnifiAccessIntercomConfigEntry,
        UnifiAccessIntercomCoordinator,
    )

_LOGGER = logging.getLogger(__package__)

POLL_INTERVAL: Final = timedelta(seconds=5)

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
        self._poller = SystemLogPoller(coordinator.client)
        self._unsub: CALLBACK_TYPE | None = None
        self._polling = False
        self._issue: str | None = None
        self._bad_signature = False
        self.confirmed = False

    @property
    def issue_id(self) -> str:
        """The repair issue's id, one per config entry."""
        return f"webhook_{self._entry.entry_id}"

    @property
    def active(self) -> bool:
        """Whether the log is being polled."""
        return self._unsub is not None

    @callback
    def async_start(self, webhook_error: str | None) -> None:
        """Poll the log; with a registration error, raise the issue now."""
        if webhook_error is not None:
            self._set_issue(ISSUE_FAILED, error=webhook_error)
        self._poller.reset()
        self._unsub = async_track_time_interval(
            self._hass,
            self._async_poll,
            POLL_INTERVAL,
            name="unifi_access_intercom ring log",
            cancel_on_shutdown=True,
        )

    @callback
    def async_stop(self) -> None:
        """Stop polling and drop the issue (unload)."""
        self._stop_polling()
        self._set_issue(None)

    @callback
    def async_webhook_delivered(self) -> None:
        """Stop the fallback: a valid delivery proved the webhook works."""
        if self.confirmed:
            return
        self.confirmed = True
        self._stop_polling()
        self._set_issue(None)
        _LOGGER.debug("Webhook confirmed, system log polling stopped")

    @callback
    def async_webhook_bad_signature(self) -> None:
        """Note a delivery that failed the signature check."""
        self._bad_signature = True

    @callback
    def _stop_polling(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def _set_issue(self, key: str | None, **placeholders: str) -> None:
        if key == self._issue:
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

    async def _async_poll(self, _now: datetime | None = None) -> None:
        if self._polling:
            return
        self._polling = True
        try:
            entries = await self._poller.poll()
        except UnifiAccessError as err:
            _LOGGER.debug("System log poll failed: %s", err)
            return
        finally:
            self._polling = False
        for entry in entries:
            if isinstance(entry, LogRing):
                self._handle_ring(entry)
            else:
                self._handle_missed(entry)

    @callback
    def _handle_ring(self, ring: LogRing) -> None:
        if not self._coordinator.async_handle_log_ring(ring) or self.confirmed:
            return
        if self._issue != ISSUE_FAILED:
            # The webhook is registered but this Ring only came through the log.
            self._set_issue(
                ISSUE_SIGNATURE if self._bad_signature else ISSUE_UNREACHABLE
            )

    @callback
    def _handle_missed(self, missed: LogMissedCall) -> None:
        rings = self._coordinator.rings
        if (request_id := rings.last_open_ring(missed.intercom_id)) is not None:
            rings.async_outcome(request_id, RingOutcome.MISSED)
