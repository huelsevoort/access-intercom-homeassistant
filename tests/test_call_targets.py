"""Call target devices: from extensions[] and system-log names."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import Topology, UnifiAccessConnectionError

from custom_components.unifi_access_intercom import async_remove_config_entry_device
from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import (
    CALL_TARGET_IDS,
    INTERCOM_ID,
    VIEWER_IDS,
    StreamList,
    admin_pair,
    intercom_frame,
    load,
    viewer_pair,
)

A, B, C = CALL_TARGET_IDS


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _call_targets(
    device_registry: dr.DeviceRegistry, entry: MockConfigEntry
) -> dict[str, dr.DeviceEntry]:
    return {
        identifier: device
        for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id)
        for domain, identifier in device.identifiers
        if domain == DOMAIN and identifier.startswith("directory")
    }


async def test_log_names_give_devices_before_any_frame(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A", B: "Entry B"}
    await _setup(hass, config_entry)

    since = mock_client.get_call_target_names.await_args.kwargs["since"]
    assert abs(dt_util.utcnow() - timedelta(days=30) - since) < timedelta(minutes=1)
    targets = _call_targets(device_registry, config_entry)
    assert {k: d.name for k, d in targets.items()} == {A: "Entry A", B: "Entry B"}
    intercom = device_registry.async_get_device_by_identifier(
        (DOMAIN, INTERCOM_ID), config_entry.entry_id
    )
    assert intercom is not None
    for device in targets.values():
        assert device.via_device_id == intercom.id
        assert device.model == "Call target"
        assert device.connections == set()


async def test_extensions_add_never_rung_targets(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(
        intercom_frame(
            viewer_pair(A, VIEWER_IDS[0]),
            viewer_pair(B, VIEWER_IDS[1]),
            admin_pair(B),
            admin_pair(C),
        )
    )
    await hass.async_block_till_done()
    targets = _call_targets(device_registry, config_entry)
    # B was never rung: named after its Viewer. C rings app users only.
    assert {k: d.name for k, d in targets.items()} == {
        A: "Entry A",
        B: "Viewer B",
        C: "Call target 00c3",
    }


async def test_targets_removed_on_controller_disappear(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A", C: "Old C"}
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(intercom_frame(admin_pair(A), admin_pair(B)))
    await hass.async_block_till_done()
    assert set(_call_targets(device_registry, config_entry)) == {A, B}
    # The same directory again changes nothing; a smaller one removes B.
    stream.push(intercom_frame(admin_pair(A), admin_pair(B)))
    stream.push(intercom_frame(admin_pair(A)))
    await hass.async_block_till_done()
    assert set(_call_targets(device_registry, config_entry)) == {A}


async def test_frame_without_extensions_keeps_log_targets(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(intercom_frame(None))
    await hass.async_block_till_done()
    assert set(_call_targets(device_registry, config_entry)) == {A}


async def test_frames_of_other_devices_are_ignored(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    frame = intercom_frame(admin_pair(A))
    object.__setattr__(frame, "device_id", VIEWER_IDS[0])
    stream.push(frame)
    await hass.async_block_till_done()
    assert _call_targets(device_registry, config_entry) == {}


async def test_backfill_failure_does_not_block_setup(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_client.get_call_target_names.side_effect = UnifiAccessConnectionError("x")
    await _setup(hass, config_entry)
    assert _call_targets(device_registry, config_entry) == {}
    assert "Call target names" in caplog.text
    (stream,) = mock_stream
    stream.push(intercom_frame(viewer_pair(A, VIEWER_IDS[0])))
    await hass.async_block_till_done()
    assert {
        k: d.name for k, d in _call_targets(device_registry, config_entry).items()
    } == {A: "Viewer A"}


async def test_no_intercom_no_call_targets(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    mock_client.get_topology.return_value = Topology.from_api([], load("doors.json"))
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    await _setup(hass, config_entry)
    assert _call_targets(device_registry, config_entry) == {}


async def test_restart_keeps_targets_the_log_forgot(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A", B: "Entry B"}
    await _setup(hass, config_entry)
    doorbell = entity_registry.async_get_entity_id("event", DOMAIN, f"{B}_doorbell")
    assert doorbell is not None

    # B was last rung long ago, and the controller has pushed nothing yet.
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(doorbell)
    assert state is not None
    assert state.state != STATE_UNAVAILABLE
    targets = _call_targets(device_registry, config_entry)
    assert {k: d.name for k, d in targets.items()} == {A: "Entry A", B: "Entry B"}

    # Its list has the last word.
    mock_stream[-1].push(intercom_frame(admin_pair(A)))
    await hass.async_block_till_done()
    assert set(_call_targets(device_registry, config_entry)) == {A}
    # One that comes back gets its doorbell back, too.
    mock_stream[-1].push(intercom_frame(admin_pair(A), admin_pair(B)))
    await hass.async_block_till_done()
    assert set(_call_targets(device_registry, config_entry)) == {A, B}
    assert entity_registry.async_get_entity_id("event", DOMAIN, f"{B}_doorbell")


async def test_owner_can_delete_only_a_remembered_target(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A", B: "Entry B"}
    await _setup(hass, config_entry)
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    targets = _call_targets(device_registry, config_entry)
    assert not await async_remove_config_entry_device(hass, config_entry, targets[A])
    assert await async_remove_config_entry_device(hass, config_entry, targets[B])
    assert set(config_entry.runtime_data.call_targets) == {A}
    # Once the controller lists them, all of them are its business.
    mock_stream[-1].push(intercom_frame(admin_pair(A), admin_pair(B)))
    await hass.async_block_till_done()
    targets = _call_targets(device_registry, config_entry)
    assert not await async_remove_config_entry_device(hass, config_entry, targets[B])
