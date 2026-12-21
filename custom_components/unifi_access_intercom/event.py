"""Doorbell events: one on each Intercom for every Ring, one per Call target."""

from __future__ import annotations

from typing import override

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import UnifiAccessIntercomConfigEntry, call_targets_signal
from .entity import UnifiAccessIntercomEntity
from .rings import EVENT_TYPES, RingEvent, ring_signal

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a doorbell per Intercom and per Call target, Call targets as they come."""
    coordinator = entry.runtime_data
    async_add_entities(
        IntercomDoorbell(coordinator, intercom.id)
        for intercom in coordinator.data.intercoms
    )
    added: set[str] = set()

    @callback
    def add_call_targets() -> None:
        new = [t for t in coordinator.call_targets if t not in added]
        added.update(new)
        async_add_entities(CallTargetDoorbell(coordinator, t) for t in new)

    add_call_targets()
    entry.async_on_unload(
        async_dispatcher_connect(hass, call_targets_signal(entry), add_call_targets)
    )


class Doorbell(UnifiAccessIntercomEntity, EventEntity):
    """Fires ``ring``, then ``answered`` or ``missed``, for one Call target."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = EVENT_TYPES
    _attr_translation_key = "doorbell"
    key = "doorbell"

    def _matches(self, event: RingEvent) -> bool:
        return event.call_target_id == self._item_id

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                ring_signal(self.coordinator.config_entry),
                self._async_ring,
            )
        )

    @callback
    def _async_ring(self, event: RingEvent) -> None:
        if self._matches(event):
            self._trigger_event(event.type.value, event.as_event_data())
            self.async_write_ha_state()


class IntercomDoorbell(Doorbell):
    """Every Ring at this Intercom, whichever Call target was rung."""

    def _matches(self, event: RingEvent) -> bool:
        return event.intercom_id in {None, self._item_id}


class CallTargetDoorbell(Doorbell):
    """Rings of one Call target; named after it."""

    _attr_name = None
