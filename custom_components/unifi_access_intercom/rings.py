"""Rings: one stream of doorbell events, whichever source delivered them.

The webhook (and, as a fallback, the system log) report a Ring as it
starts and how it ended. ``RingTracker``, a part of ``RingSource``, pairs
the two by request id, drops repeats (a source may report the same Ring
twice), and sends one ``RingEvent`` per change to the doorbell entities.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from unifi_access_intercom import RingOutcome

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

# Rings remembered for pairing and de-duplication.
MAX_TRACKED: Final = 64
# A log Ring this soon after a webhook Ring of the same Call target is the
# same Ring seen twice (the log trails the webhook by 2-9 s).
DUPLICATE_WINDOW: Final = timedelta(seconds=30)


class RingEventType(StrEnum):
    """Event types of the doorbell entities."""

    RING = "ring"
    ANSWERED = "answered"
    MISSED = "missed"


EVENT_TYPES: Final = [t.value for t in RingEventType]


def ring_signal(entry: ConfigEntry) -> str:
    """Dispatcher signal carrying each ``RingEvent``."""
    return f"{DOMAIN}_{entry.entry_id}_ring"


@dataclass(frozen=True, slots=True)
class RingEvent:
    """One doorbell event for an Intercom and, if known, its Call target."""

    type: RingEventType
    intercom_id: str | None
    request_id: str
    call_target_id: str | None
    call_target_name: str | None
    capture_path: str | None

    def as_event_data(self) -> dict[str, str | None]:
        """Event data for the event entities."""
        return {
            "request_id": self.request_id,
            "call_target_id": self.call_target_id,
            "call_target_name": self.call_target_name,
            "capture_path": self.capture_path,
        }


_OUTCOME_EVENTS: Final = {
    RingOutcome.ANSWERED: RingEventType.ANSWERED,
    RingOutcome.MISSED: RingEventType.MISSED,
}


@dataclass(slots=True)
class _Tracked:
    """A Ring that was fired, when it happened and whether it ended."""

    event: RingEvent
    at: datetime
    ended: bool = False


class RingTracker:
    """Turn Ring starts and outcomes into events, each once."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Track nothing yet."""
        self._hass = hass
        self._signal = ring_signal(entry)
        self._rings: OrderedDict[str, _Tracked] = OrderedDict()

    def is_known(self, event: RingEvent, at: datetime) -> bool:
        """Whether this Ring was fired already, under this or another request id.

        The log knows no request ids, so there the same Call target (at the
        same Intercom) ringing within ``DUPLICATE_WINDOW`` is the same Ring.
        """
        return event.request_id in self._rings or any(
            (ring.event.intercom_id, ring.event.call_target_id)
            == (event.intercom_id, event.call_target_id)
            for ring in self._near(at)
        )

    def rang_near(self, at: datetime) -> bool:
        """Whether any Ring was fired within ``DUPLICATE_WINDOW`` of a time."""
        return any(True for _ in self._near(at))

    def _near(self, at: datetime) -> Iterator[_Tracked]:
        """Rings around a time; the controller's clock, not ours, on both sides."""
        return (r for r in self._rings.values() if abs(r.at - at) < DUPLICATE_WINDOW)

    @callback
    def async_ring(self, event: RingEvent, at: datetime | None = None) -> bool:
        """Fire a Ring unless its request id was seen; return whether it fired."""
        if event.request_id in self._rings:
            return False
        self._rings[event.request_id] = _Tracked(event, at or dt_util.utcnow())
        while len(self._rings) > MAX_TRACKED:
            self._rings.popitem(last=False)
        async_dispatcher_send(self._hass, self._signal, event)
        return True

    def last_open_ring(
        self, intercom_id: str | None, before: datetime | None = None
    ) -> str | None:
        """Return the newest Ring at an Intercom without an outcome yet.

        ``before`` is when the outcome was logged: a later Ring is not meant.
        """
        for request_id, ring in reversed(self._rings.items()):
            if ring.ended or (before is not None and ring.at > before):
                continue
            if intercom_id is None or ring.event.intercom_id in {None, intercom_id}:
                return request_id
        return None

    @callback
    def async_outcome(self, request_id: str, outcome: RingOutcome) -> bool:
        """Fire answered / missed for a known Ring, once; return whether it fired.

        Other outcomes, unknown requests and repeats fire nothing.
        """
        ring = self._rings.get(request_id)
        event_type = _OUTCOME_EVENTS.get(outcome)
        if ring is None or event_type is None or ring.ended:
            return False
        ring.ended = True
        async_dispatcher_send(
            self._hass, self._signal, replace(ring.event, type=event_type)
        )
        return True
