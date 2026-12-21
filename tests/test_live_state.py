"""Live state over the WebSocket: pushed updates, drops and recovery."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import (
    AccessEvent,
    DeviceUpdate,
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessConnectionError,
)

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import (
    DOOR_ID,
    HOST,
    INTERCOM_ID,
    VIEWER_IDS,
    FakeEventStream,
    load,
)

HUB_ID = "hub00000000000000004bd9"
CONNECTION_LOGGER = "custom_components.unifi_access_intercom"


def device_update(device_id: str, *, online: bool | None) -> DeviceUpdate:
    data = {"id": device_id, "online": online}
    return DeviceUpdate(
        name="access.data.v2.device.update",
        object_id=device_id,
        data=data,
        raw={"event": "access.data.v2.device.update", "data": data},
        device_id=device_id,
        is_online=online,
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _state(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, item_id: str
) -> str:
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{item_id}_connectivity"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _connection_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    lines = []
    for record in caplog.records:
        if record.name.startswith(CONNECTION_LOGGER) and "connection" in (
            message := record.getMessage()
        ):
            assert record.levelno == logging.INFO
            lines.append(message)
    return lines


async def test_stream_runs_while_loaded(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: list[FakeEventStream],
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    assert stream.client is mock_client
    assert stream.running
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert stream.cancelled


async def test_pushed_device_update_changes_connectivity(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: list[FakeEventStream],
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    calls = mock_client.get_topology.await_count

    stream.push(device_update(VIEWER_IDS[1], online=True))
    stream.push(device_update(INTERCOM_ID, online=False))
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_ON
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_OFF

    # The Door follows its Hub.
    stream.push(device_update(HUB_ID, online=False))
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, DOOR_ID) == STATE_OFF

    # No polling: the state came from the pushes alone.
    assert mock_client.get_topology.await_count == calls


@pytest.mark.parametrize(
    "event",
    [
        device_update(VIEWER_IDS[1], online=None),
        device_update("someone-else", online=True),
        AccessEvent(
            name="access.base.info", object_id=None, data={}, raw={"event": "x"}
        ),
    ],
)
async def test_irrelevant_events_change_nothing(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: list[FakeEventStream],
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    event: AccessEvent,
) -> None:
    await _setup(hass, config_entry)
    topology = config_entry.runtime_data.data
    mock_stream[0].push(event)
    await hass.async_block_till_done()
    assert config_entry.runtime_data.data is topology
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_OFF


async def test_drop_and_recovery_log_once_and_toggle_availability(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: list[FakeEventStream],
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    caplog.set_level(logging.INFO, logger=CONNECTION_LOGGER)

    # The first connect after setup is not a recovery.
    stream.set_connected(True)
    await hass.async_block_till_done()
    assert _connection_lines(caplog) == []

    stream.set_connected(False)
    stream.set_connected(False)
    await hass.async_block_till_done()
    for item_id in (INTERCOM_ID, DOOR_ID, *VIEWER_IDS):
        assert _state(hass, entity_registry, item_id) == STATE_UNAVAILABLE
    (lost,) = _connection_lines(caplog)
    assert HOST in lost
    assert "lost" in lost

    # Changes missed while away come from a fresh Topology on reconnect.
    mock_client.get_topology.return_value = Topology.from_api(
        load("devices.json"), load("doors.json")
    ).with_online(VIEWER_IDS[1], is_online=True)
    stream.set_connected(True)
    stream.set_connected(True)
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_ON
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_ON
    lost_line, restored = _connection_lines(caplog)
    assert lost_line == lost
    assert HOST in restored
    assert "restored" in restored


async def test_failed_resync_keeps_entities_unavailable(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: list[FakeEventStream],
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.set_connected(False)
    mock_client.get_topology.side_effect = UnifiAccessConnectionError("down")
    stream.set_connected(True)
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_UNAVAILABLE


async def test_rejected_token_on_stream_reloads_entry(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: list[FakeEventStream],
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    # The controller now rejects the token everywhere.
    mock_client.get_topology.side_effect = UnifiAccessAuthenticationError(
        "CODE_AUTH_FAILED"
    )
    stream = mock_stream[0]
    stream.error = UnifiAccessAuthenticationError("401")
    # Restart the stream task the way a reconnect would hit the rejection.
    config_entry.async_create_background_task(
        hass, config_entry.runtime_data.async_run_event_stream(), "test"
    )
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
