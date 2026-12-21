"""Setup, devices and connectivity sensors."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import (
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessConnectionError,
)

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, INTERCOM_ID, VIEWER_IDS, load


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_devices_for_access_chain(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED

    devices = dr.async_entries_for_config_entry(device_registry, config_entry.entry_id)
    by_id = {next(iter(d.identifiers))[1]: d for d in devices}
    assert set(by_id) == {INTERCOM_ID, DOOR_ID, *VIEWER_IDS}
    for device in devices:
        assert {domain for domain, _ in device.identifiers} == {DOMAIN}
        assert device.connections == set()

    intercom, door = by_id[INTERCOM_ID], by_id[DOOR_ID]
    assert intercom.model == "UA-G3-Intercom"
    assert intercom.manufacturer == "Ubiquiti"
    assert intercom.name == "Front Door"
    assert door.via_device_id == intercom.id
    assert door.name == "Front Door"
    for viewer_id in VIEWER_IDS:
        assert by_id[viewer_id].via_device_id is None
        assert by_id[viewer_id].model == "UA-Int-Viewer"


async def test_connectivity_sensors(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)

    def state_of(device_id: str) -> str:
        entity_id = entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{device_id}_connectivity"
        )
        assert entity_id is not None
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["device_class"] == "connectivity"
        return state.state

    assert state_of(INTERCOM_ID) == STATE_ON
    assert state_of(VIEWER_IDS[0]) == STATE_ON
    assert state_of(VIEWER_IDS[1]) == STATE_OFF
    # The Door is online when the Hub at its location is.
    assert state_of(DOOR_ID) == STATE_ON


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (UnifiAccessConnectionError("down"), ConfigEntryState.SETUP_RETRY),
        (
            UnifiAccessAuthenticationError("CODE_AUTH_FAILED"),
            ConfigEntryState.SETUP_ERROR,
        ),
    ],
)
async def test_setup_errors(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    error: Exception,
    state: ConfigEntryState,
) -> None:
    mock_client.get_topology.side_effect = error
    await _setup(hass, config_entry)
    assert config_entry.state is state
    # A rejected token asks the owner for a new one.
    reauth = list(config_entry.async_get_active_flows(hass, {"reauth"}))
    assert bool(reauth) is (state is ConfigEntryState.SETUP_ERROR)


async def test_unload(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED


async def test_unavailable_when_controller_drops(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    mock_client.get_topology.side_effect = UnifiAccessConnectionError("down")
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{INTERCOM_ID}_connectivity"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE


async def test_door_disappearing_makes_sensor_unknown(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    mock_client.get_topology.return_value = Topology.from_api([], [])
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOOR_ID}_connectivity"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNKNOWN


async def test_doors_outside_access_chain_are_skipped(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    doors = [*load("doors.json"), {"id": "reader-door", "name": "Garage"}]
    mock_client.get_topology.return_value = Topology.from_api(
        load("devices.json"), doors
    )
    await _setup(hass, config_entry)
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, "reader-door"), config_entry.entry_id
        )
        is None
    )


@pytest.mark.parametrize(
    ("devices", "expected"),
    [
        # A hub type the library does not know yet still counts.
        (
            [
                {
                    "id": "i",
                    "type": "UA-G3-Intercom",
                    "location_id": DOOR_ID,
                    "is_online": True,
                },
                {
                    "id": "h",
                    "type": "UA-Hub",
                    "location_id": DOOR_ID,
                    "is_online": False,
                },
            ],
            STATE_OFF,
        ),
        # No hub reported at all: fall back to the Intercom.
        (
            [
                {
                    "id": "i",
                    "type": "UA-G3-Intercom",
                    "location_id": DOOR_ID,
                    "is_online": True,
                }
            ],
            STATE_ON,
        ),
    ],
)
async def test_door_connectivity_follows_devices_at_door(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    devices: list[dict[str, object]],
    expected: str,
) -> None:
    mock_client.get_topology.return_value = Topology.from_api(
        devices, load("doors.json")
    )
    await _setup(hass, config_entry)
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOOR_ID}_connectivity"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected
