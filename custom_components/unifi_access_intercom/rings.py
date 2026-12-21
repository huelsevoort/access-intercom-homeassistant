"""Rings: one stream of doorbell events, whichever source delivered them.

The webhook (and, as a fallback, the system log) report a Ring as it
starts and how it ended. ``RingTracker`` pairs the two by request id, drops
repeats (a source may report the same Ring twice), and sends one
``RingEvent`` per change to the doorbell entities.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from unifi_access_intercom import RingOutcome

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

# Rings remembered for pairing and de-duplication.
MAX_TRACKED: Final = 64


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


class RingTracker:
    """Turn Ring starts and outcomes into events, each once."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Track nothing yet."""
        self._hass = hass
        self._signal = ring_signal(entry)
        self._rings: OrderedDict[str, RingEvent] = OrderedDict()
        self._ended: set[str] = set()

    @callback
    def async_ring(self, event: RingEvent) -> bool:
        """Fire a Ring unless this request was seen; return whether it fired."""
        if event.request_id in self._rings:
            return False
        self._rings[event.request_id] = event
        while len(self._rings) > MAX_TRACKED:
            old, _ = self._rings.popitem(last=False)
            self._ended.discard(old)
        async_dispatcher_send(self._hass, self._signal, event)
        return True

    @callback
    def async_outcome(self, request_id: str, outcome: RingOutcome) -> bool:
        """Fire answered / missed for a known Ring, once; return whether it fired.

        Other outcomes, unknown requests and repeats fire nothing.
        """
        ring = self._rings.get(request_id)
        event_type = _OUTCOME_EVENTS.get(outcome)
        if ring is None or event_type is None or request_id in self._ended:
            return False
        self._ended.add(request_id)
        async_dispatcher_send(
            self._hass,
            self._signal,
            RingEvent(
                type=event_type,
                intercom_id=ring.intercom_id,
                request_id=request_id,
                call_target_id=ring.call_target_id,
                call_target_name=ring.call_target_name,
                capture_path=ring.capture_path,
            ),
        )
        return True
