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
    EmergencyStatus,
    LockRule,
    LockRuleType,
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessConnectionError,
    UnifiAccessPermissionError,
    parse_event,
)

from custom_components.unifi_access_intercom.const import DOMAIN
from custom_components.unifi_access_intercom.coordinator import (
    REJECTIONS_BEFORE_REAUTH,
)

from .conftest import (
    DOOR_ID,
    HOST,
    INTERCOM_ID,
    VIEWER_IDS,
    StreamList,
    load,
    pass_time,
    recorded_topology,
)

COORDINATOR = "custom_components.unifi_access_intercom.coordinator"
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
    await pass_time(hass, 11)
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
    await pass_time(hass, 11)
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
async def test_token_rejected_again_and_again_asks_for_a_new_one(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    mock_stream.error = error
    with patch(f"{COORDINATOR}.REJECTED_RETRY_S", 0.02):
        await _setup(hass, config_entry)
        (stream,) = mock_stream
        # A controller that starts up refuses valid tokens too: no alarm yet.
        assert "rejected the API token" not in caplog.text
        await stream.reached(REJECTIONS_BEFORE_REAUTH)
        await pass_time(hass, 11)
    # No reload loop: the entry stays loaded, entities go unavailable.
    assert config_entry.state is ConfigEntryState.LOADED
    assert len(mock_stream) == 1
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_UNAVAILABLE
    assert caplog.text.count("rejected the API token") == 1
    assert list(config_entry.async_get_active_flows(hass, {"reauth"}))

    # Should the token work again after all, the question goes away.
    stream.set_connected(True)
    await _settle(hass)
    assert config_entry.runtime_data.token_rejections == 0
    assert not list(config_entry.async_get_active_flows(hass, {"reauth"}))
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_ON


async def test_rejected_token_is_asked_for_once(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_stream.error = UnifiAccessAuthenticationError("401")
    with (
        patch(f"{COORDINATOR}.REJECTED_RETRY_S", 0),
        patch(f"{COORDINATOR}.REJECTED_RETRY_SLOW_S", 0.01),
    ):
        await _setup(hass, config_entry)
        (stream,) = mock_stream
        await stream.reached(REJECTIONS_BEFORE_REAUTH + 3)
    assert caplog.text.count("rejected the API token") == 1


async def test_short_interruption_stays_invisible(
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
    calls = mock_client.get_topology.await_count
    stream.set_connected(False)
    await hass.async_block_till_done()
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_ON
    stream.set_connected(True)
    await _settle(hass)
    # What happened meanwhile is read, and nothing goes unavailable later.
    assert mock_client.get_topology.await_count == calls + 1
    await pass_time(hass, 11)
    assert _state(hass, entity_registry, INTERCOM_ID) == STATE_ON
    assert _connection_lines(caplog) == []
    assert config_entry.runtime_data.connection_losses == 1


async def test_hourly_read_catches_what_was_not_pushed(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_OFF
    mock_client.get_topology.return_value = recorded_topology().with_online(
        VIEWER_IDS[1], is_online=True
    )
    await pass_time(hass, 3601)
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_ON

    # One failed read says nothing about the connection.
    mock_client.get_topology.side_effect = UnifiAccessConnectionError("busy")
    await pass_time(hass, 2 * 3601)
    assert _state(hass, entity_registry, VIEWER_IDS[1]) == STATE_ON

    # Without a connection the reconnect reads everything anyway.
    mock_stream[0].set_connected(False)
    await pass_time(hass, 11)
    calls = mock_client.get_topology.await_count
    await config_entry.runtime_data.async_maintain()
    assert mock_client.get_topology.await_count == calls


async def test_two_reads_at_once_do_not_mix_up(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    release = asyncio.Event()

    async def slow_topology() -> Topology:
        await release.wait()
        return recorded_topology()

    mock_client.get_topology.side_effect = slow_topology
    reads = asyncio.gather(coordinator.async_refresh(), coordinator.async_refresh())
    await asyncio.sleep(0)
    mock_stream[0].push(device_update(INTERCOM_ID, online=False))
    release.set()
    await reads
    assert coordinator.last_update_success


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
        await pass_time(hass, 11)
        assert _state(hass, entity_registry, INTERCOM_ID) == STATE_UNAVAILABLE
        assert "Event stream failed" in caplog.text
        # The next run succeeds and stays up.
        stream.error = None
        await _settle(hass)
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
    await pass_time(hass, 11)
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


async def test_push_while_the_door_settings_are_read_wins_too(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    coordinator = config_entry.runtime_data

    async def emergency() -> EmergencyStatus:
        """Everything changes just before the controller answers."""
        stream.push(
            push_frame(
                "access.data.location.update",
                {"unique_id": DOOR_ID, "door_lock_relay_status": "unlock"},
            )
        )
        stream.push(push_frame("access.data.setting.update", {"evacuation": "yes"}))
        return EmergencyStatus(evacuation=False, lockdown=False)

    async def lock_rule(_door_id: str) -> LockRule:
        coordinator.lock_rules[DOOR_ID] = newer
        return LockRule(None, None, None)

    newer = LockRule(LockRuleType.KEEP_UNLOCK, None, "keep_unlock")
    mock_client.get_emergency.side_effect = emergency
    mock_client.get_lock_rule.side_effect = lock_rule
    await coordinator.async_maintain()
    (door,) = [d for d in coordinator.data.doors if d.id == DOOR_ID]
    assert door.is_locked is False
    assert coordinator.emergency.evacuation is True
    assert coordinator.lock_rules[DOOR_ID] is newer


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
