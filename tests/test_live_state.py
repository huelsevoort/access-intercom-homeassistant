"""Live state over the WebSocket: pushed updates, drops and recovery."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from unifi_access_intercom import (
    AccessEvent,
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessConnectionError,
    UnifiAccessPermissionError,
    parse_event,
)

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import (
    DOOR_ID,
    HOST,
    INTERCOM_ID,
    VIEWER_IDS,
    StreamList,
    load,
)

HUB_ID = "hub00000000000000004bd9"
CONNECTION_LOGGER = "custom_components.unifi_access_intercom"


def push_frame(name: str, data: dict[str, Any]) -> AccessEvent:
    event = parse_event(json.dumps({"event": name, "data": data}))
    assert event is not None
    return event


def device_update(device_id: str, *, online: bool | None, **extra: Any) -> AccessEvent:
    return push_frame(
        "access.data.v2.device.update", {"id": device_id, "online": online, **extra}
    )


async def _settle(hass: HomeAssistant) -> None:
    """Let a scheduled (background) refresh finish its few awaits."""
    for _ in range(5):
        await hass.async_block_till_done()
        await asyncio.sleep(0)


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
    mock_stream: StreamList,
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
    mock_stream: StreamList,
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
        device_update(VIEWER_IDS[1], online=False, alias="Viewer B"),
        push_frame("access.data.v2.device.update", {"online": True}),
        push_frame("access.data.v2.location.update", {"id": DOOR_ID}),
        push_frame(
            "access.data.v2.location.update",
            {"id": "location-viewers-ee34", "name": "Viewers"},
        ),
        push_frame("access.base.info", {}),
    ],
)
async def test_irrelevant_events_change_nothing(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    event: AccessEvent,
) -> None:
    await _setup(hass, config_entry)
    topology = config_entry.runtime_data.data
    calls = mock_client.get_topology.await_count
    mock_stream[0].push(event)
    await hass.async_block_till_done()
    assert config_entry.runtime_data.data is topology
    assert mock_client.get_topology.await_count == calls
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_OFF


async def test_drop_and_recovery_log_once_and_toggle_availability(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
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
    await _settle(hass)
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_ON
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_ON
    lost_line, restored = _connection_lines(caplog)
    assert lost_line == lost
    assert HOST in restored
    assert "restored" in restored


async def test_failed_resync_keeps_entities_unavailable(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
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


@pytest.mark.parametrize(
    "error",
    [
        UnifiAccessAuthenticationError("401"),
        UnifiAccessPermissionError("403"),
    ],
)
async def test_rejected_token_on_stream_stops_live_updates(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    mock_stream.error = error
    await _setup(hass, config_entry)
    # No reload loop: the entry stays loaded, entities go unavailable.
    assert config_entry.state is ConfigEntryState.LOADED
    assert len(mock_stream) == 1
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_UNAVAILABLE
    assert "rejected the API token" in caplog.text
    assert list(config_entry.async_get_active_flows(hass, {"reauth"}))


async def test_unexpected_stream_error_restarts_stream(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_stream.error = RuntimeError("boom")
    with patch(
        "custom_components.unifi_access_intercom.coordinator.STREAM_RESTART_DELAY", 0
    ):
        await _setup(hass, config_entry)
        (stream,) = mock_stream
        assert _state(hass, entity_registry, INTERCOM_ID) == STATE_UNAVAILABLE
        assert "Event stream failed" in caplog.text
        # The next run succeeds and stays up.
        stream.error = None
        await hass.async_block_till_done()
        await asyncio.sleep(0)
        await hass.async_block_till_done()
    assert stream.runs >= 2
    assert stream.running


async def test_failed_resync_retries_until_it_works(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.set_connected(False)
    mock_client.get_topology.side_effect = UnifiAccessConnectionError("booting")
    stream.set_connected(True)
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_UNAVAILABLE

    mock_client.get_topology.side_effect = None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await _settle(hass)
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_ON
    # Back to push only.
    assert config_entry.runtime_data.update_interval is None


async def test_push_during_resync_wins_over_the_snapshot(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    release = asyncio.Event()
    snapshot = config_entry.runtime_data.data  # Intercom online

    async def slow_topology() -> Topology:
        await release.wait()
        topology: Topology = snapshot
        return topology

    mock_client.get_topology.side_effect = slow_topology
    stream.set_connected(False)
    stream.set_connected(True)
    await asyncio.sleep(0)
    stream.push(device_update(INTERCOM_ID, online=False))
    release.set()
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_OFF


@pytest.mark.parametrize(
    "event",
    [
        device_update("new-device", online=True),
        device_update(VIEWER_IDS[0], online=None, alias="Renamed"),
        device_update(VIEWER_IDS[0], online=None, location_id="elsewhere"),
        push_frame("access.data.location.update", {"id": DOOR_ID, "name": "Back Door"}),
    ],
)
async def test_structural_change_rereads_topology(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    event: AccessEvent,
) -> None:
    await _setup(hass, config_entry)
    calls = mock_client.get_topology.await_count
    mock_stream[0].push(event)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await _settle(hass)
    assert mock_client.get_topology.await_count == calls + 1
