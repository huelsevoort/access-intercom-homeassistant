"""Connectivity of the Access chain devices and the Door's position."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Device, DeviceKind, Door, Topology

from .coordinator import UnifiAccessIntercomConfigEntry
from .entity import UnifiAccessIntercomEntity, access_chain_doors

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a connectivity sensor per Intercom, Intercom Viewer and Door."""
    coordinator = entry.runtime_data
    topology = coordinator.data
    items: list[Device | Door] = [
        *topology.intercoms,
        *topology.viewers,
        *access_chain_doors(topology),
    ]
    async_add_entities(
        [
            *(ConnectivitySensor(coordinator, item) for item in items),
            *(
                DoorPositionSensor(coordinator, door)
                for door in access_chain_doors(topology)
            ),
        ]
    )


def is_connected(topology: Topology, item_id: str) -> bool | None:
    """Whether a device is online.

    A Door is online when every device at it other than the Intercom (its
    hub, whatever the type) is; with none reported, the Intercom decides.
    """
    for device in (*topology.intercoms, *topology.viewers):
        if device.id == item_id:
            return device.is_online
    for door in topology.doors:
        if door.id == item_id:
            at_door = topology.devices_at(door)
            hubs = [d for d in at_door if d.kind is not DeviceKind.INTERCOM]
            return all(d.is_online for d in hubs or at_door) if at_door else None
    return None


class ConnectivitySensor(UnifiAccessIntercomEntity, BinarySensorEntity):
    """Whether the controller sees the device online."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    key = "connectivity"

    @property
    def is_on(self) -> bool | None:
        """Return the online state from the latest Topology."""
        return is_connected(self.coordinator.data, self._item_id)


class DoorPositionSensor(UnifiAccessIntercomEntity, BinarySensorEntity):
    """Whether the Door is open, from its door position sensor."""

    _attr_device_class = BinarySensorDeviceClass.DOOR
    _attr_name = None
    key = "door"

    @property
    def is_on(self) -> bool | None:
        """Return the door position from the latest Topology."""
        door = next(
            (d for d in self.coordinator.data.doors if d.id == self._item_id), None
        )
        return door.is_open if door else None
