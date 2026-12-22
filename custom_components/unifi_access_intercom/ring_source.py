"""The Ring source: every Ring and its outcome, once, whoever told of it.

Two adapters report here. The controller's webhook (``webhook.py``) is the
primary source (ADR 0003). Until a first valid delivery proves the
controller reaches Home Assistant, or whenever the webhook could not be
registered, the system log (``ring_log.py``) is the source; its Rings fire
the same events, 2-9 s later. A repair issue explains why when a Ring came
only through the log, or registration failed.

A proven webhook is remembered across restarts, so the controller is not
asked every few seconds until someone happens to ring. From then on the log
is only watched, and read right after a missed Ring, to notice a webhook
that stopped delivering. Then the endpoint is registered anew and the log
takes over until the next delivery.

Rings and outcomes go out as ``RingEvent`` on ``ring_signal``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from unifi_access_intercom import (
    DoorbellCompleted,
    DoorbellIncoming,
    LogMissedCall,
    LogRing,
    RingOutcome,
    UnifiAccessClient,
    WebhookDelivery,
)

from .call_targets import CallTargets
from .const import CONF_WEBHOOK_CONFIRMED, DOMAIN
from .journal import Journal
from .ring_log import LogEntries, RingLog
from .rings import RingEvent, RingEventType, RingTracker
from .webhook import RingWebhook, WebhookReports

_LOGGER = logging.getLogger(__package__)

# A Ring was missed: give a late delivery this long before looking.
HINT_S: Final = 3
# A Ring found later than this is noted but rings no doorbell any more.
FRESH: Final = timedelta(minutes=2)

ISSUE_FAILED: Final = "webhook_failed"
ISSUE_UNREACHABLE: Final = "webhook_unreachable"
ISSUE_SIGNATURE: Final = "webhook_signature"


class RingSource:
    """Decide between webhook and log, and fire each Ring once."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: UnifiAccessClient,
        journal: Journal,
        call_targets: CallTargets,
        on_firmware: Callable[[str | None, str | None], None],
    ) -> None:
        """Start with the log as the source; nothing runs until ``async_start``.

        ``on_firmware`` gets the device id and firmware each delivery names.
        """
        self._hass = hass
        self._entry = entry
        self._journal = journal
        self._call_targets = call_targets
        self._on_firmware = on_firmware
        self._tracker = RingTracker(hass, entry)
        self._webhook = RingWebhook(
            hass,
            entry,
            client,
            journal,
            WebhookReports(
                registered=self._webhook_registered,
                failed=self._webhook_failed,
                refused=self._webhook_refused,
                delivered=self._webhook_delivered,
            ),
        )
        self._log = RingLog(hass, client, journal, self._log_read)
        self._started_at = dt_util.utcnow()
        self._stopped = False
        # Whether the webhook is proven, so the log is only watched.
        self._confirmed = False
        self._url: str | None = None
        self._bad_signature = False
        self._issue: str | None = None

    async def async_start(self) -> None:
        """Register the webhook and read the log; never fails."""
        await self._webhook.async_start()
        # Until a delivery proves the webhook works, the log covers Rings.
        self._log.async_start()

    async def async_stop(self) -> None:
        """Stop both sources and drop the repair issue (unload)."""
        self._log.async_stop()
        self._set_issue(None)
        self._stopped = True
        await self._webhook.async_stop()

    async def async_check(self) -> None:
        """Make sure the controller still delivers to Home Assistant.

        For every hour and after a reconnect; a failure is tried again by
        itself.
        """
        await self._webhook.async_ensure()

    @callback
    def async_ring_missed(self) -> None:
        """Look soon whether the webhook kept a Ring from us: one was missed."""
        if self._confirmed:
            self._log.async_read_in(HINT_S)

    def as_diagnostics(self) -> dict[str, Any]:
        """Return how Rings come in; ``webhook_error`` can quote an address."""
        webhook, log = self._webhook, self._log
        return {
            "webhook_error": webhook.error,
            "webhook_confirmed": self._confirmed,
            "webhook_deliveries": webhook.deliveries,
            "webhook_events": dict(sorted(webhook.events.items())),
            "webhook_rejected": webhook.rejected,
            "webhook_last_delivery": webhook.last_delivery,
            "log_fallback_polling": log.polling,
            "log_reads": log.reads,
            "log_read_failures": log.failures,
        }

    # ------------------------------------------- what the webhook reports ---

    @callback
    def _webhook_registered(self, url: str) -> None:
        """Note the endpoint is in place; a URL proven before counts as proven."""
        self._url = url
        if self._issue == ISSUE_FAILED:
            self._set_issue(None)
        proven = self._entry.data.get(CONF_WEBHOOK_CONFIRMED) == url
        if proven is not self._confirmed:
            self._set_confirmed(confirmed=proven)

    @callback
    def _webhook_failed(self, error: str) -> None:
        """No endpoint: the log is the only source until there is one."""
        self._set_issue(ISSUE_FAILED, error=error)
        if self._confirmed:
            self._set_confirmed(confirmed=False)

    @callback
    def _webhook_refused(self) -> None:
        """Note a delivery that failed the signature check; its Ring is lost."""
        self._bad_signature = True
        if self._confirmed:
            self._remember(None)
            self._set_confirmed(confirmed=False)

    @callback
    def _webhook_delivered(self, delivery: WebhookDelivery | None) -> None:
        """Take a valid delivery: it proves the webhook works."""
        if not self._confirmed:
            self._bad_signature = False
            self._remember(self._url)
            self._set_confirmed(confirmed=True)
            self._set_issue(None)
        if delivery is None:
            return
        self._on_firmware(delivery.device_id, delivery.firmware)
        if isinstance(delivery, DoorbellIncoming):
            self._webhook_ring(delivery)
        elif isinstance(delivery, DoorbellCompleted):
            # The code tells apart the endings no event is fired for.
            text = f"{delivery.outcome.value} (code {delivery.reason_code})"
            if not self._tracker.async_outcome(
                delivery.request_id or "", delivery.outcome
            ):
                text += ", no event"
            self._journal.add("ring", text)

    @callback
    def _webhook_ring(self, ring: DoorbellIncoming) -> None:
        if ring.request_id is None:
            return
        event = self._ring_event(
            ring,
            intercom_id=ring.device_id,
            request_id=ring.request_id,
            capture_path=ring.capture_path,
        )
        if self._tracker.async_ring(event, ring.sent_at):
            self._journal.add("ring", "rang (webhook)")

    # ----------------------------------------------- what the log reports ---

    @callback
    def _log_read(self, entries: LogEntries, recent: bool) -> None:  # noqa: FBT001
        for entry in entries:
            if isinstance(entry, LogRing):
                self._log_ring(entry, recent=recent)
            elif not self._confirmed:
                self._log_missed(entry)

    @callback
    def _log_ring(self, ring: LogRing, *, recent: bool) -> None:
        """Fire a Ring the webhook did not tell us of, and say so.

        One that is no longer fresh is only noted: the visitor is gone.
        """
        if (
            self._confirmed
            and ring.published is not None
            and (
                ring.published < self._started_at
                or self._tracker.rang_near(ring.published)
            )
        ):
            # Told by the webhook, to the previous instance if before a reload.
            # Any Ring at that time will do: better to overlook a lost delivery
            # than to ring twice.
            return
        event = self._ring_event(
            ring,
            intercom_id=ring.intercom_id,
            request_id=ring.log_id,
            capture_path=None,
        )
        now = dt_util.utcnow()
        at = ring.published or now
        if self._tracker.is_known(event, at):
            return
        age = f"{(now - at).total_seconds():.0f} s"
        if not recent and now - at > FRESH:
            self._journal.add("ring", f"found in the log after {age}, too late to ring")
        else:
            self._journal.add("ring", f"rang (log, after {age})")
            self._tracker.async_ring(event, at)
        if self._confirmed:
            _LOGGER.warning(
                "A Ring came only through the system log, the webhook stopped "
                "delivering; registering it again"
            )
            self._remember(None)
            self._set_confirmed(confirmed=False)
            self._webhook.async_renew()
        if self._issue != ISSUE_FAILED:
            # The webhook is registered but this Ring only came through the log.
            self._set_issue(
                ISSUE_SIGNATURE if self._bad_signature else ISSUE_UNREACHABLE
            )

    @callback
    def _log_missed(self, missed: LogMissedCall) -> None:
        request_id = self._tracker.last_open_ring(missed.intercom_id, missed.published)
        if request_id is not None and self._tracker.async_outcome(
            request_id, RingOutcome.MISSED
        ):
            self._journal.add("ring", "missed (log)")

    # ------------------------------------------------------------- shared ---

    @callback
    def _ring_event(
        self,
        ring: DoorbellIncoming | LogRing,
        *,
        intercom_id: str | None,
        request_id: str,
        capture_path: str | None,
    ) -> RingEvent:
        """Describe a Ring; the Call targets learn the name it came with."""
        target_id, name = ring.call_target_id, ring.call_target_name
        if target_id and name:
            self._call_targets.async_learn_from_ring(target_id, name)
        known = self._call_targets.get(target_id or "")
        return RingEvent(
            type=RingEventType.RING,
            intercom_id=intercom_id or (known.intercom_id if known else None),
            request_id=request_id,
            call_target_id=target_id,
            call_target_name=known.name if known else name,
            capture_path=capture_path,
        )

    @callback
    def _set_confirmed(self, *, confirmed: bool) -> None:
        self._confirmed = confirmed
        self._journal.add(
            "webhook",
            "delivers, the log is only watched"
            if confirmed
            else "not proven, Rings come from the log",
        )
        self._log.async_set_pace(watch_only=confirmed)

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
        issue_id = f"webhook_{self._entry.entry_id}"
        if self._issue is not None:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
        self._issue = key
        if key is not None:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
                translation_placeholders={"host": self._entry.title, **placeholders},
            )
