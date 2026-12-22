"""Call target devices: from extensions[] and system-log names."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import Topology, UnifiAccessConnectionError

from custom_components.unifi_access_intercom import async_remove_config_entry_device
from custom_components.unifi_access_intercom.const import DOMAIN, STALE_AFTER

from .conftest import (
    CALL_TARGET_IDS,
    INTERCOM_ID,
    VIEWER_IDS,
    StreamList,
    admin_pair,
    intercom_frame,
    load,
    pass_time,
    recorded_topology,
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


async def _wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delay: timedelta = STALE_AFTER
) -> None:
    freezer.tick(delay)
    await pass_time(hass, 0)
    await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _names(
    device_registry: dr.DeviceRegistry, entry: MockConfigEntry
) -> dict[str, str | None]:
    return {k: d.name for k, d in _call_targets(device_registry, entry).items()}


SECOND = "intercom0000000000000dddd"


def _two_intercoms() -> Topology:
    topology = recorded_topology()
    first = topology.intercoms[0]
    return replace(topology, intercoms=(first, replace(first, id=SECOND)))


def _frame_of(device_id: str, *extensions: dict[str, Any]) -> Any:
    frame = intercom_frame(*extensions)
    object.__setattr__(frame, "device_id", device_id)
    return frame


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


async def test_unlisted_targets_go_after_a_while(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A", C: "Old C"}
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(intercom_frame(admin_pair(A), admin_pair(B)))
    await _wait(hass, freezer, STALE_AFTER - timedelta(seconds=5))
    assert set(_call_targets(device_registry, config_entry)) == {A, B, C}
    await _wait(hass, freezer, timedelta(seconds=5))
    assert set(_call_targets(device_registry, config_entry)) == {A, B}
    # The log still names C; that does not bring it back, not even at a start.
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert set(_call_targets(device_registry, config_entry)) == {A, B}
    # A Ring or the directory does.
    config_entry.runtime_data.call_targets.async_learn_from_ring(C, "New C")
    assert _names(device_registry, config_entry)[C] == "New C"


async def test_one_empty_directory_removes_nothing(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(intercom_frame(admin_pair(A)))
    stream.push(intercom_frame())
    await _wait(hass, freezer, STALE_AFTER / 2)
    stream.push(intercom_frame(admin_pair(A)))
    stream.push(intercom_frame())
    # Back in between: the time starts anew.
    await _wait(hass, freezer, STALE_AFTER / 2)
    assert set(_call_targets(device_registry, config_entry)) == {A}
    await _wait(hass, freezer, STALE_AFTER / 2)
    assert _call_targets(device_registry, config_entry) == {}


async def test_nothing_goes_while_disconnected(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.set_connected(True)
    stream.push(intercom_frame(admin_pair(A)))
    stream.push(intercom_frame())
    stream.set_connected(False)
    await _wait(hass, freezer, timedelta(seconds=15))
    await _wait(hass, freezer)
    assert set(_call_targets(device_registry, config_entry)) == {A}
    stream.set_connected(True)
    await pass_time(hass, 0)
    assert _call_targets(device_registry, config_entry) == {}


async def test_second_intercom_keeps_its_targets_until_it_told(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    mock_client.get_topology.return_value = _two_intercoms()
    mock_client.get_call_target_names.return_value = {A: "Entry A", B: "Entry B"}
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(_frame_of(INTERCOM_ID, admin_pair(A)))
    await _wait(hass, freezer)
    assert set(_call_targets(device_registry, config_entry)) == {A, B}
    stream.push(_frame_of(SECOND, admin_pair(B)))
    await _wait(hass, freezer)
    assert set(_call_targets(device_registry, config_entry)) == {A, B}
    assert config_entry.runtime_data.call_targets[B].intercom_id == SECOND
    # It is still the second one's after a restart, before any directory.
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.runtime_data.call_targets[B].intercom_id == SECOND


@pytest.mark.parametrize("order", [(INTERCOM_ID, SECOND), (SECOND, INTERCOM_ID)])
async def test_target_of_two_intercoms_belongs_to_the_lowest_id(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    order: tuple[str, str],
) -> None:
    mock_client.get_topology.return_value = _two_intercoms()
    await _setup(hass, config_entry)
    for intercom_id in order:
        mock_stream[0].push(_frame_of(intercom_id, admin_pair(A)))
    await hass.async_block_till_done()
    intercom = device_registry.async_get_device_by_identifier(
        (DOMAIN, INTERCOM_ID), config_entry.entry_id
    )
    assert intercom is not None
    (target,) = _call_targets(device_registry, config_entry).values()
    assert target.via_device_id == intercom.id


async def test_replaced_intercom(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(intercom_frame(admin_pair(A), admin_pair(B)))
    # The new one tells its directory before the Topology lists it.
    stream.push(_frame_of(SECOND, admin_pair(A)))
    topology = _two_intercoms()
    mock_client.get_topology.return_value = replace(
        topology, intercoms=topology.intercoms[1:]
    )
    await _refresh(hass, config_entry)
    targets = config_entry.runtime_data.call_targets
    assert targets[A].intercom_id == targets[B].intercom_id == INTERCOM_ID
    # The old directory counts for a while, then its Call targets follow.
    await _wait(hass, freezer)
    assert targets[A].intercom_id == targets[B].intercom_id == SECOND
    await _wait(hass, freezer)
    assert set(_call_targets(device_registry, config_entry)) == {A}


async def test_names_follow_the_viewer_until_a_ring(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(intercom_frame(viewer_pair(A, VIEWER_IDS[0])))
    await hass.async_block_till_done()
    doorbell = entity_registry.async_get_entity_id("event", DOMAIN, f"{A}_doorbell")
    topology = recorded_topology()
    mock_client.get_topology.return_value = replace(
        topology,
        viewers=tuple(
            replace(v, alias="Kitchen") if v.id == VIEWER_IDS[0] else v
            for v in topology.viewers
        ),
    )
    await _refresh(hass, config_entry)
    assert _names(device_registry, config_entry) == {A: "Kitchen"}
    config_entry.runtime_data.call_targets.async_learn_from_ring(A, "Flat 2")
    assert _names(device_registry, config_entry) == {A: "Flat 2"}
    assert doorbell == entity_registry.async_get_entity_id(
        "event", DOMAIN, f"{A}_doorbell"
    )
    # Nobody rang for long: the log is empty, the name stays.
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_stream[-1].push(intercom_frame(viewer_pair(A, VIEWER_IDS[0])))
    await hass.async_block_till_done()
    assert _names(device_registry, config_entry) == {A: "Flat 2"}


async def test_first_start_with_stored_names(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Devices of an older version: made-up names are told from real ones."""
    config_entry.add_to_hass(hass)
    for target_id, name in ((A, "Flat 2"), (B, "Viewer A"), (C, "Call target 00c3")):
        device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, target_id)},
            model="Call target",
            name=name,
        )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _names(device_registry, config_entry) == {
        A: "Flat 2",
        B: "Viewer A",
        C: "Call target 00c3",
    }
    mock_stream[0].push(
        intercom_frame(*(viewer_pair(t, VIEWER_IDS[1]) for t in (A, B, C)))
    )
    await hass.async_block_till_done()
    assert _names(device_registry, config_entry) == {
        A: "Flat 2",
        B: "Viewer B",
        C: "Viewer B",
    }


async def test_stored_names_are_deleted_with_the_entry(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    await _setup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    key = f"{DOMAIN}.{config_entry.entry_id}.call_targets"
    assert hass_storage[key]["data"]["names"] == {A: "Entry A"}
    await hass.config_entries.async_remove(config_entry.entry_id)
    assert key not in hass_storage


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
    freezer: FrozenDateTimeFactory,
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
    await _wait(hass, freezer)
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
