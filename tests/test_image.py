"""Door thumbnail image entity on the Intercom."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.image import async_get_image
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import Topology, UnifiAccessConnectionError, parse_event

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, INTERCOM_ID, THUMBNAIL, StreamList, load

IMAGE = "image.front_door_front_door_thumbnail"
RECORDED_PATH = "/preview/reader_000000000000_door000000000000000947d_1766300000.jpg"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _push_thumbnail(streams: StreamList, path: str) -> None:
    event = parse_event(
        json.dumps(
            {
                "event": "access.data.location.update",
                "data": {"unique_id": DOOR_ID, "extras": {"door_thumbnail": path}},
            }
        )
    )
    assert event is not None
    streams[0].push(event)


def _topology(path: str | None, updated: int | None) -> Topology:
    doors = copy.deepcopy(load("doors.json"))
    doors[0]["extras"] = (
        {"door_thumbnail": path, "door_thumbnail_last_update": updated} if path else {}
    )
    return Topology.from_api(load("devices.json"), doors)


async def test_thumbnail_entity_on_the_intercom(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    await _setup(hass, config_entry)
    state = hass.states.get(IMAGE)
    assert state is not None
    assert state.state == datetime.fromtimestamp(1766300000, UTC).isoformat()

    entity = entity_registry.async_get(IMAGE)
    assert entity is not None
    assert entity.unique_id == f"{DOOR_ID}_thumbnail"
    device = device_registry.async_get(entity.device_id or "")
    assert device is not None
    assert device.identifiers == {(DOMAIN, INTERCOM_ID)}

    image = await async_get_image(hass, IMAGE)
    assert image.content == THUMBNAIL
    assert image.content_type == "image/jpeg"
    mock_client.get_static.assert_awaited_once_with(RECORDED_PATH)

    # Served from cache until the thumbnail changes.
    await async_get_image(hass, IMAGE)
    assert mock_client.get_static.await_count == 1


async def test_thumbnail_follows_location_update(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    await async_get_image(hass, IMAGE)
    reads = mock_client.get_topology.await_count

    new_path = "/preview/reader_000000000000_door000000000000000947d_1766300600.jpg"
    mock_client.get_topology.return_value = _topology(new_path, 1766300600)
    _push_thumbnail(mock_stream, new_path)
    await hass.async_block_till_done()
    # The push names the new picture; one read fetches its timestamp.
    assert mock_client.get_topology.await_count == reads + 1

    state = hass.states.get(IMAGE)
    assert state is not None
    assert state.state == datetime.fromtimestamp(1766300600, UTC).isoformat()
    await async_get_image(hass, IMAGE)
    mock_client.get_static.assert_awaited_with(new_path)
    assert mock_client.get_static.await_count == 2

    # Same thumbnail again: no read, no new download.
    _push_thumbnail(mock_stream, new_path)
    await hass.async_block_till_done()
    assert mock_client.get_topology.await_count == reads + 1
    await async_get_image(hass, IMAGE)
    assert mock_client.get_static.await_count == 2


async def test_thumbnail_without_timestamp_uses_time_of_change(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-12-21 12:00:00+00:00")
    mock_client.get_topology.return_value = _topology(RECORDED_PATH, None)
    await _setup(hass, config_entry)
    state = hass.states.get(IMAGE)
    assert state is not None
    assert state.state == "2026-12-21T12:00:00+00:00"


async def test_no_thumbnail_yet(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    mock_client.get_topology.return_value = _topology(None, None)
    await _setup(hass, config_entry)
    state = hass.states.get(IMAGE)
    assert state is not None
    assert state.state == STATE_UNKNOWN
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, IMAGE)
    mock_client.get_static.assert_not_awaited()


async def test_thumbnail_download_error(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    mock_client.get_static.side_effect = UnifiAccessConnectionError("down")
    await _setup(hass, config_entry)
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, IMAGE)


async def test_thumbnail_keeps_last_picture_when_door_vanishes(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    before = hass.states.get(IMAGE)
    assert before is not None
    mock_client.get_topology.return_value = Topology.from_api(load("devices.json"), [])
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    after = hass.states.get(IMAGE)
    assert after is not None
    assert after.state == before.state


async def test_thumbnail_rewritten_in_place(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry)
    await async_get_image(hass, IMAGE)
    mock_client.get_topology.return_value = _topology(RECORDED_PATH, 1766300900)
    # Seen on any full read, e.g. the resync after a reconnect.
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(IMAGE)
    assert state is not None
    assert state.state == datetime.fromtimestamp(1766300900, UTC).isoformat()
    await async_get_image(hass, IMAGE)
    assert mock_client.get_static.await_count == 2


async def test_thumbnail_changing_during_download_is_not_cached_stale(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    new_path = "/preview/reader_000000000000_door000000000000000947d_1766300600.jpg"
    fresh = b"\xff\xd8\xff\xe0fresh"

    async def download(path: str) -> bytes:
        if path == RECORDED_PATH:
            coordinator.async_set_updated_data(_topology(new_path, 1766300600))
            return THUMBNAIL
        return fresh

    mock_client.get_static.side_effect = download
    assert (await async_get_image(hass, IMAGE)).content == THUMBNAIL
    assert (await async_get_image(hass, IMAGE)).content == fresh
    mock_client.get_static.assert_awaited_with(new_path)
