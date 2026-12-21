"""Devices and base entity: one HA device per Intercom, Intercom Viewer and Door."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import partial

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from unifi_access_intercom import Device, Door, Topology

from .const import DOMAIN, MANUFACTURER
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator

CALL_TARGET_MODEL = "Call target"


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
    intercom_device_ids: dict[str, str] = {}
    for device in (*topology.intercoms, *topology.viewers):
        entry_device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device.id)},
            manufacturer=MANUFACTURER,
            model=device.model,
            name=device.display_name,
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


@callback
def async_remove_stale_devices(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry, topology: Topology
) -> None:
    """Remove devices of Intercoms, Viewers and Doors the controller dropped.

    A Topology without any Intercom is taken for a hiccup, not a removal:
    the integration is pointless without one, and removing would throw
    away the owner's entity settings. Call targets sync on their own.
    """
    if not topology.intercoms:
        return
    current = topology_item_ids(topology)
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if device.model == CALL_TARGET_MODEL:
            continue
        if not {i for d, i in device.identifiers if d == DOMAIN} & current:
            registry.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )


@callback
def async_add_tracked_entities(
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    build: Callable[[Topology], Iterable[UnifiAccessIntercomEntity]],
) -> None:
    """Add the entities ``build`` makes now and whenever the Topology grows.

    ``build`` returns entities for every current item; those already added
    are skipped. A removed entity (its device went stale) is forgotten, so
    it is added again if its item comes back.
    """
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def add() -> None:
        new = [e for e in build(coordinator.data) if e.unique_id not in added]
        for entity in new:
            unique_id = str(entity.unique_id)
            added.add(unique_id)
            entity.async_on_remove(partial(added.discard, unique_id))
        if new:
            async_add_entities(new)

    add()
    entry.async_on_unload(coordinator.async_add_listener(add))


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
            registry.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )


class UnifiAccessIntercomEntity(CoordinatorEntity[UnifiAccessIntercomCoordinator]):
    """An entity on the HA device of one Access device or Door."""

    _attr_has_entity_name = True
    key: str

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
