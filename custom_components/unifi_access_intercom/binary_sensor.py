"""Connectivity of the Access chain devices and the Door's position."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Device, DeviceKind, Door, Topology

from .const import CONF_MOTION_DETECTION
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .entity import (
    UnifiAccessIntercomEntity,
    access_chain_doors,
    async_add_tracked_entities,
    site_intercom,
)
from .homekit import motion_signal

PARALLEL_UPDATES = 0

PIN_CODE = "pin_code"
QR_CODE = "qr_code"


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a connectivity sensor per Intercom, Intercom Viewer and Door."""
    coordinator = entry.runtime_data

    def build(topology: Topology) -> list[UnifiAccessIntercomEntity]:
        items: list[Device | Door] = [
            *topology.intercoms,
            *topology.viewers,
            *access_chain_doors(topology),
        ]
        return [
            *(ConnectivitySensor(coordinator, item) for item in items),
            *(
                DoorPositionSensor(coordinator, door)
                for door in access_chain_doors(topology)
            ),
            *(
                AccessMethodSensor(coordinator, intercom.id, method)
                for intercom in topology.intercoms
                for method in (PIN_CODE, QR_CODE)
            ),
        ]

    async_add_tracked_entities(entry, async_add_entities, build)
    if entry.options.get(CONF_MOTION_DETECTION):

        def build_motion(_: Topology) -> list[UnifiAccessIntercomEntity]:
            intercom = site_intercom(coordinator)
            return [MotionSensor(coordinator, intercom)] if intercom else []

        async_add_tracked_entities(entry, async_add_entities, build_motion)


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


class AccessMethodSensor(UnifiAccessIntercomEntity, BinarySensorEntity):
    """Whether visitors can use a PIN or QR code at this Intercom (#16)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: UnifiAccessIntercomCoordinator, intercom_id: str, method: str
    ) -> None:
        """Key the sensor on the method's API name."""
        self.key = f"{method}_enabled"
        self._attr_translation_key = self.key
        self._method = method
        # Visitor QR codes are rare (and untested live); PIN is the common one.
        self._attr_entity_registry_enabled_default = method != QR_CODE
        super().__init__(coordinator, intercom_id)

    @property
    def available(self) -> bool:
        """Unavailable until the Intercom's settings could be read."""
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        """Return the method's setting from the Intercom."""
        methods = self.coordinator.access_methods.get(self._item_id)
        return None if methods is None else methods.enabled.get(self._method)


class MotionSensor(UnifiAccessIntercomEntity, BinarySensorEntity):
    """Motion in front of the Intercom, from the integration's own detection.

    Only there while motion detection is on (integration options); it also
    triggers HKSV recordings of the HomeKit doorbells.
    """

    _attr_device_class = BinarySensorDeviceClass.MOTION
    _attr_is_on = False
    key = "motion"

    async def async_added_to_hass(self) -> None:
        """Follow the motion detector."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                motion_signal(self.coordinator.config_entry),
                self._handle_motion,
            )
        )

    @callback
    def _handle_motion(self, motion: bool) -> None:  # noqa: FBT001
        self._attr_is_on = motion
        self.async_write_ha_state()
