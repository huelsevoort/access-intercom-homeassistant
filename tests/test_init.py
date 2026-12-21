"""Setup, devices and connectivity sensors."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STOP,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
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
from custom_components.unifi_access_intercom.coordinator import (
    REJECTIONS_BEFORE_REAUTH,
)

from .conftest import (
    CALL_TARGET_IDS,
    DOOR_ID,
    INTERCOM_ID,
    VIEWER_IDS,
    load,
    pass_time,
)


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


async def test_setup_retries_an_unreachable_controller(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    mock_client.get_topology.side_effect = UnifiAccessConnectionError("down")
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_believes_a_rejected_token_only_after_a_while(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    """After a power cut the controller refuses valid tokens while it starts."""
    mock_client.get_topology.side_effect = UnifiAccessAuthenticationError("401")

    async def retry() -> ConfigEntryState:
        """Let the next setup attempt start and finish (in the background)."""
        await pass_time(hass, 200)
        for _ in range(100):
            if config_entry.state is not ConfigEntryState.SETUP_IN_PROGRESS:
                break
            await asyncio.sleep(0.01)
        return config_entry.state

    await _setup(hass, config_entry)
    for _ in range(REJECTIONS_BEFORE_REAUTH - 2):
        assert await retry() is ConfigEntryState.SETUP_RETRY
        assert not list(config_entry.async_get_active_flows(hass, {"reauth"}))
    assert await retry() is ConfigEntryState.SETUP_ERROR
    # Now it asks the owner for a new one, which starts with a clean slate.
    assert list(config_entry.async_get_active_flows(hass, {"reauth"}))
    assert await hass.config_entries.async_reload(config_entry.entry_id) is False
    mock_client.get_topology.side_effect = None
    assert await retry() is ConfigEntryState.LOADED
    assert config_entry.runtime_data.token_rejections == 0


async def test_rejected_token_on_a_later_read_is_checked_too(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    mock_client.get_topology.side_effect = UnifiAccessAuthenticationError("401")
    coordinator = config_entry.runtime_data
    for _ in range(REJECTIONS_BEFORE_REAUTH - 1):
        await coordinator.async_refresh()
        assert not list(config_entry.async_get_active_flows(hass, {"reauth"}))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert list(config_entry.async_get_active_flows(hass, {"reauth"}))


async def test_slow_log_does_not_hold_up_setup(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    """Names and firmware from the log are extras, they may come later."""
    release = asyncio.Event()

    async def slow_names(**_: object) -> dict[str, str]:
        await release.wait()
        return {CALL_TARGET_IDS[0]: "Entry A"}

    mock_client.get_call_target_names.side_effect = slow_names
    with patch(
        "custom_components.unifi_access_intercom.coordinator.BACKFILL_LIMIT_S", 0.01
    ):
        await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert not config_entry.runtime_data.call_targets
    release.set()
    await pass_time(hass, 0)
    known = config_entry.runtime_data.call_targets[CALL_TARGET_IDS[0]]
    assert known.name == "Entry A"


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


async def test_homekit_failure_does_not_cost_the_rest(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "custom_components.unifi_access_intercom.HomeKitDoorbells.async_start",
        side_effect=RuntimeError("boom"),
    ):
        await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert "HomeKit doorbells could not start" in caplog.text


async def test_homekit_stops_with_home_assistant(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    with patch.object(
        config_entry.runtime_data.homekit, "async_stop", AsyncMock()
    ) as stop:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        stop.assert_awaited_once()
