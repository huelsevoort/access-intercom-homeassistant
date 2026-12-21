"""Connectivity of the Intercom, each Intercom Viewer and each Door."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Device, Door, Topology

from .coordinator import UnifiAccessIntercomConfigEntry
from .entity import UnifiAccessIntercomEntity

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
        *topology.doors,
    ]
    async_add_entities(ConnectivitySensor(coordinator, item) for item in items)


def is_connected(topology: Topology, item_id: str) -> bool | None:
    """Whether a device is online; a Door is online when its Hub is."""
    for device in (*topology.intercoms, *topology.viewers):
        if device.id == item_id:
            return device.is_online
    for hub in topology.hubs:
        if hub.location_id == item_id:
            return hub.is_online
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
