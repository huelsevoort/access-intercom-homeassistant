"""Doorbell events: one on each Intercom for every Ring, one per Call target."""

from __future__ import annotations

from typing import Final, override

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import AccessLogEntry, AccessMethod

from .call_targets import call_targets_signal
from .coordinator import (
    UnifiAccessIntercomConfigEntry,
    access_signal,
)
from .entity import (
    UnifiAccessIntercomEntity,
    access_chain_doors,
    async_add_tracked_entities,
)
from .rings import EVENT_TYPES, RingEvent, ring_signal

PARALLEL_UPDATES = 0

ACCESS_EVENT_TYPES: Final = [m.value for m in AccessMethod]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a doorbell per Intercom and per Call target, Call targets as they come."""
    coordinator = entry.runtime_data
    async_add_tracked_entities(
        entry,
        async_add_entities,
        lambda topology: [
            *(IntercomDoorbell(coordinator, i.id) for i in topology.intercoms),
            *(DoorAccess(coordinator, door) for door in access_chain_doors(topology)),
        ],
    )
    added: set[str] = set()

    @callback
    def add_call_targets() -> None:
        # One that went and came back needs its entity again.
        added.intersection_update(coordinator.call_targets)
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


class DoorAccess(UnifiAccessIntercomEntity, EventEntity):
    """Fires for every access attempt at the Door, typed by method.

    The event data names how and with what result, never who: actor names
    are residents' and visitors' names.
    """

    _attr_event_types = ACCESS_EVENT_TYPES
    _attr_translation_key = "access"
    key = "access"

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                access_signal(self.coordinator.config_entry),
                self._async_access,
            )
        )

    @callback
    def _async_access(self, access: AccessLogEntry) -> None:
        if access.door_id != self._item_id:
            return
        self._trigger_event(
            access.method.value,
            {
                "result": access.result.value,
                "actor_type": access.actor_type,
                "credential_provider": access.credential_provider,
                "capture_id": access.capture_id,
                "log_id": access.log_id,
            },
        )
        self.async_write_ha_state()
