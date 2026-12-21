"""Devices that appear on or vanish from the controller after setup."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import WebSocketGenerator
from unifi_access_intercom import Topology

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, INTERCOM_ID, VIEWER_IDS, load

NEW_INTERCOM = "intercom0000000000000dd01"
NEW_DOOR = "door0000000000000000dd01"


def _with_second_door() -> Topology:
    devices = [
        *load("devices.json"),
        [
            {
                "id": NEW_INTERCOM,
                "name": "UA G3 Intercom dd01",
                "alias": "Back Door",
                "type": "UA-G3-Intercom",
                "location_id": NEW_DOOR,
                "is_online": True,
                "capabilities": [],
            }
        ],
    ]
    doors: list[dict[str, Any]] = [
        *load("doors.json"),
        {"id": NEW_DOOR, "name": "Back Door", "door_lock_relay_status": "lock"},
    ]
    return Topology.from_api(devices, doors)


def _without_viewer_b() -> Topology:
    devices = [
        group for group in load("devices.json") if group[0]["id"] != VIEWER_IDS[1]
    ]
    return Topology.from_api(devices, load("doors.json"))


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _device(
    registry: dr.DeviceRegistry, entry: MockConfigEntry, item_id: str
) -> dr.DeviceEntry | None:
    return registry.async_get_device_by_identifier((DOMAIN, item_id), entry.entry_id)


def _entities(registry: er.EntityRegistry, device: dr.DeviceEntry) -> set[str]:
    return {e.unique_id for e in er.async_entries_for_device(registry, device.id)}


async def test_new_door_and_intercom_get_devices_and_entities(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    assert _device(device_registry, config_entry, NEW_DOOR) is None

    mock_client.get_topology.return_value = _with_second_door()
    await _refresh(hass, config_entry)

    intercom = _device(device_registry, config_entry, NEW_INTERCOM)
    door = _device(device_registry, config_entry, NEW_DOOR)
    assert intercom is not None
    assert door is not None
    assert door.via_device_id == intercom.id
    assert _entities(entity_registry, door) == {
        f"{NEW_DOOR}_{key}"
        for key in (
            "connectivity",
            "door",
            "access",
            "lock",
            "lock_rule",
        )
    }
    assert {f"{NEW_INTERCOM}_doorbell", f"{NEW_DOOR}_thumbnail"} <= _entities(
        entity_registry, intercom
    )
    state = hass.states.get("lock.back_door")
    assert state is not None


async def test_vanished_viewer_is_removed_and_comes_back(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    mock_client.get_topology.return_value = _without_viewer_b()
    await _refresh(hass, config_entry)
    assert _device(device_registry, config_entry, VIEWER_IDS[1]) is None
    assert not entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{VIEWER_IDS[1]}_connectivity"
    )
    assert _device(device_registry, config_entry, VIEWER_IDS[0]) is not None

    mock_client.get_topology.return_value = Topology.from_api(
        load("devices.json"), load("doors.json")
    )
    await _refresh(hass, config_entry)
    device = _device(device_registry, config_entry, VIEWER_IDS[1])
    assert device is not None
    assert _entities(entity_registry, device) == {f"{VIEWER_IDS[1]}_connectivity"}


async def test_empty_topology_removes_nothing(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """An answer without any Intercom is a controller hiccup, not a removal."""
    await _setup(hass, config_entry)
    mock_client.get_topology.return_value = Topology.from_api([], [])
    await _refresh(hass, config_entry)
    for item_id in (INTERCOM_ID, DOOR_ID, *VIEWER_IDS):
        assert _device(device_registry, config_entry, item_id) is not None


async def test_owner_may_delete_only_stale_devices(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    assert await async_setup_component(hass, "config", {})
    await _setup(hass, config_entry)
    stale = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "gone")}
    )
    current = _device(device_registry, config_entry, VIEWER_IDS[0])
    assert current is not None
    client = await hass_ws_client(hass)

    async def remove(device: dr.DeviceEntry) -> bool:
        await client.send_json_auto_id(
            {
                "type": "config/device_registry/remove_config_entry",
                "config_entry_id": config_entry.entry_id,
                "device_id": device.id,
            }
        )
        return bool((await client.receive_json())["success"])

    assert not await remove(current)
    assert await remove(stale)
    assert device_registry.async_get(stale.id) is None
