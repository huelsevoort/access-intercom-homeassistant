"""Firmware versions: system log at setup, then WebSocket and webhook events."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
from unifi_access_intercom import Device, UnifiAccessConnectionError, parse_event

from custom_components.unifi_access_intercom.const import DOMAIN
from custom_components.unifi_access_intercom.entity import serial_number

from .conftest import HOST, INTERCOM_ID, VIEWER_IDS, StreamList
from .test_rings import _post, incoming

UPGRADED = {INTERCOM_ID: "1.12.16", VIEWER_IDS[0]: "1.5.35"}


def test_serial_is_the_mac_id() -> None:
    def device(device_id: str) -> Device:
        return Device.from_api({"id": device_id, "type": "UA-G3-Intercom"})

    assert serial_number(device("8478aabbccf2")) == "8478AABBCCF2"
    assert serial_number(device(INTERCOM_ID)) is None


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _device(hass: HomeAssistant, item_id: str) -> dr.DeviceEntry:
    entry_id = hass.config_entries.async_entries(DOMAIN)[0].entry_id
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, item_id), entry_id
    )
    assert device is not None
    return device


async def test_setup_reads_firmware_from_the_log(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    mock_client.get_upgraded_firmware.return_value = UPGRADED
    await _setup(hass, config_entry)
    intercom = _device(hass, INTERCOM_ID)
    assert intercom.sw_version == "1.12.16"
    assert intercom.configuration_url == f"https://{HOST}/access/"
    assert _device(hass, VIEWER_IDS[0]).sw_version == "1.5.35"
    assert _device(hass, VIEWER_IDS[1]).sw_version is None


async def test_unreadable_log_leaves_firmware_empty(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    mock_client.get_upgraded_firmware.side_effect = UnifiAccessConnectionError("down")
    await _setup(hass, config_entry)
    assert config_entry.runtime_data.firmware == {}
    assert _device(hass, INTERCOM_ID).sw_version is None


async def test_device_update_sets_firmware(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    mock_client.get_upgraded_firmware.return_value = UPGRADED
    await _setup(hass, config_entry)
    frame = {
        "event": "access.data.v2.device.update",
        "event_object_id": "00000000-0000-4000-8000-000000000002",
        "data": {
            "id": INTERCOM_ID,
            "alias": "Front Door",
            "online": True,
            "firmware": "v1.12.17.0",
            "version": "vua-g3-intercom-1.12.17",
            "hw_type": "GA",
        },
        "meta": {"object_type": "device", "all_field": False},
    }
    event = parse_event(json.dumps(frame))
    assert event is not None
    mock_stream[-1].push(event)
    await hass.async_block_till_done()
    assert _device(hass, INTERCOM_ID).sw_version == "1.12.17"


async def test_webhook_delivery_sets_firmware(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    await _setup(hass, config_entry)
    assert _device(hass, INTERCOM_ID).sw_version is None
    payload = incoming()
    payload["data"]["device"]["firmware"] = "v1.12.16.0"
    assert await _post(hass_client_no_auth, config_entry, payload) == 200
    await hass.async_block_till_done()
    assert _device(hass, INTERCOM_ID).sw_version == "1.12.16"
