"""Devices and base entity: one HA device per Intercom, Intercom Viewer and Door."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from functools import partial
from typing import Final

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from unifi_access_intercom import Device, Door, Topology

from .const import DOMAIN, MANUFACTURER
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator

CALL_TARGET_MODEL = "Call target"
STALE_AFTER: Final = timedelta(minutes=10)
# Access device ids are the device's MAC without colons, UniFi's serial.
_MAC_ID = re.compile(r"[0-9a-fA-F]{12}")


def serial_number(device: Device) -> str | None:
    """Return the serial (MAC) of a device whose id is its MAC."""
    return device.id.upper() if _MAC_ID.fullmatch(device.id) else None


def access_chain_doors(topology: Topology) -> tuple[Door, ...]:
    """Return the Doors an Intercom releases; other Doors are out of scope."""
    return tuple(d for d in topology.doors if topology.intercom_of(d) is not None)


@callback
def async_register_devices(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry, topology: Topology
) -> None:
    """Register the Access chain's devices, Intercoms first so Doors can link.

    Identifiers only, never MAC ``connections``: those would merge our devices
    with UniFi Protect's and core ``unifi_access``'s.
    """
    registry = dr.async_get(hass)
    firmware = entry.runtime_data.firmware
    access_url = f"https://{entry.data[CONF_HOST]}/access/"
    intercom_device_ids: dict[str, str] = {}
    for device in (*topology.intercoms, *topology.viewers):
        entry_device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device.id)},
            manufacturer=MANUFACTURER,
            model=device.model,
            name=device.display_name,
            serial_number=serial_number(device),
            sw_version=firmware.get(device.id),
            configuration_url=access_url,
        )
        intercom_device_ids[device.id] = entry_device.id
    for door in access_chain_doors(topology):
        intercom = topology.intercom_of(door)
        assert intercom is not None  # noqa: S101 - filtered above
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, door.id)},
            manufacturer=MANUFACTURER,
            model="Door",
            name=door.name,
            via_device_id=intercom_device_ids[intercom.id],
        )


def topology_item_ids(topology: Topology) -> set[str]:
    """Return the ids that get an HA device: Intercoms, Viewers, chain Doors."""
    return {
        *(d.id for d in topology.intercoms),
        *(d.id for d in topology.viewers),
        *(d.id for d in access_chain_doors(topology)),
    }


class StaleDevices:
    """Remove devices of Intercoms, Viewers and Doors the controller dropped.

    An item has to stay missing for ``STALE_AFTER`` before its device (and
    with it the entities and the owner's settings on them) goes: one odd
    answer, such as an Intercom briefly without its location, removes
    nothing. A Topology without any Intercom counts as a hiccup outright.
    Call targets sync on their own, and a HomeKit doorbell's device belongs to
    its subentry: the controller knows nothing of it.
    """

    def __init__(
        self, hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
    ) -> None:
        """Track nothing missing yet."""
        self._hass = hass
        self._entry = entry
        self._missing_since: dict[str, datetime] = {}

    @callback
    def async_check(self, topology: Topology) -> None:
        """Note what is missing now and remove what has been for long enough."""
        if not topology.intercoms:
            return
        now = dt_util.utcnow()
        current = topology_item_ids(topology)
        registry = dr.async_get(self._hass)
        missing: dict[str, datetime] = {}
        for device in dr.async_entries_for_config_entry(registry, self._entry.entry_id):
            if device.model == CALL_TARGET_MODEL or device.config_subentry_id:
                continue
            if {i for d, i in device.identifiers if d == DOMAIN} & current:
                continue
            since = self._missing_since.get(device.id, now)
            if now - since >= STALE_AFTER:
                registry.async_remove_device(device.id)
            else:
                missing[device.id] = since
        self._missing_since = missing


@callback
def site_intercom(coordinator: UnifiAccessIntercomCoordinator) -> Device | None:
    """Return the Intercom that carries the site-wide entities.

    The lowest id, so the API's listing order does not matter, and kept as
    long as it is listed, so a new Intercom never adds a second set.
    """
    intercoms = coordinator.data.intercoms
    for intercom in intercoms:
        if intercom.id == coordinator.site_intercom_id:
            return intercom
    if not intercoms:
        return None
    chosen = min(intercoms, key=lambda d: d.id)
    coordinator.site_intercom_id = chosen.id
    return chosen


@callback
def async_add_tracked_entities(
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    build: Callable[[Topology], Iterable[UnifiAccessIntercomEntity]],
) -> None:
    """Add the entities ``build`` makes now and whenever the Topology grows.

    ``build`` returns entities for every current item; those already offered
    are skipped, disabled ones included. An entity removed from the registry
    (its device went stale) is forgotten, so it comes back with its item.
    """
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def add() -> None:
        new = [e for e in build(coordinator.data) if e.unique_id not in added]
        for entity in new:
            unique_id = str(entity.unique_id)
            added.add(unique_id)
            entity.on_registry_removed = partial(added.discard, unique_id)
        if new:
            async_add_entities(new)

    add()
    entry.async_on_unload(coordinator.async_add_listener(add))


@callback
def async_known_call_targets(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> dict[str, str]:
    """Return the names of the Call targets that have a device, by id."""
    return {
        identifier: device.name or ""
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        if device.model == CALL_TARGET_MODEL
        for domain, identifier in device.identifiers
        if domain == DOMAIN
    }


@callback
def async_sync_call_target_devices(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> None:
    """Register a device per Call target, linked to its Intercom.

    Once the directory comes from ``extensions[]``, Call targets no longer
    listed are removed; log-only discovery never removes any.
    """
    coordinator = entry.runtime_data
    registry = dr.async_get(hass)
    for known in coordinator.call_targets.values():
        intercom = registry.async_get_device_by_identifier(
            (DOMAIN, known.intercom_id), entry.entry_id
        )
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, known.id)},
            manufacturer=MANUFACTURER,
            model=CALL_TARGET_MODEL,
            name=known.name,
            via_device_id=intercom.id if intercom else None,
        )
    if not coordinator.call_targets_authoritative:
        return
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if device.model != CALL_TARGET_MODEL:
            continue
        ids = {i for d, i in device.identifiers if d == DOMAIN}
        if not ids & coordinator.call_targets.keys():
            registry.async_remove_device(device.id)


class UnifiAccessIntercomEntity(CoordinatorEntity[UnifiAccessIntercomCoordinator]):
    """An entity on the HA device of one Access device or Door."""

    _attr_has_entity_name = True
    key: str
    on_registry_removed: Callable[[], None] | None = None

    def __init__(
        self,
        coordinator: UnifiAccessIntercomCoordinator,
        item: Device | Door | str,
    ) -> None:
        """Attach the entity to the item's device, keyed on its id.

        ``item`` is a device, a Door, or the id of one (Call targets).
        """
        super().__init__(coordinator)
        item_id = item if isinstance(item, str) else item.id
        self._item_id = item_id
        self._attr_unique_id = f"{item_id}_{self.key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, item_id)})

    @property
    def available(self) -> bool:
        """Unavailable while the controller connection is down."""
        return super().available and self.coordinator.connected

    async def async_removed_from_registry(self) -> None:
        """Tell the platform's tracker, so the entity can come back later."""
        await super().async_removed_from_registry()
        if self.on_registry_removed is not None:
            self.on_registry_removed()
