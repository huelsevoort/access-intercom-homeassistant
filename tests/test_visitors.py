"""Visitor actions and the Intercom's PIN / QR access method sensors."""

from __future__ import annotations

import base64
import json
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import (
    AccessMethods,
    UnifiAccessConnectionError,
    UnifiAccessPermissionError,
    parse_event,
)

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, INTERCOM_ID, StreamList


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _door_device(device_registry: dr.DeviceRegistry, entry: MockConfigEntry) -> str:
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, DOOR_ID), entry.entry_id
    )
    assert device is not None
    return device.id


async def _create(hass: HomeAssistant, **data: Any) -> Any:
    return await hass.services.async_call(
        DOMAIN, "create_visitor", data, blocking=True, return_response=True
    )


@pytest.fixture
async def door(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> str:
    await _setup(hass, config_entry)
    return _door_device(device_registry, config_entry)


async def test_create_with_pin(
    hass: HomeAssistant,
    mock_client: MagicMock,
    door: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    end = dt_util.utcnow() + timedelta(hours=2)
    response = await _create(
        hass, door=door, first_name="Guest", last_name="One", end=end.isoformat()
    )
    assert response == {"visitor_id": "visitor-1", "pin": "4711", "qr_code": None}
    args = mock_client.create_visitor.await_args
    assert args.args == ("Guest", "One")
    assert args.kwargs["door_ids"] == [DOOR_ID]
    assert args.kwargs["end"] == end.replace(microsecond=args.kwargs["end"].microsecond)
    mock_client.assign_pin.assert_awaited_once_with("visitor-1", "4711")
    assert "4711" not in caplog.text


async def test_create_with_qr(
    hass: HomeAssistant, mock_client: MagicMock, door: str
) -> None:
    mock_client.get_access_methods.return_value = AccessMethods(
        {"pin_code": False, "qr_code": True}
    )
    start = dt_util.utcnow() + timedelta(days=1)
    response = await _create(
        hass,
        door=door,
        first_name="Guest",
        last_name="One",
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        pin=False,
        qr_code=True,
    )
    assert response["pin"] is None
    assert base64.b64decode(response["qr_code"]) == b"\x89PNGqr"
    mock_client.assign_pin.assert_not_awaited()


@pytest.mark.parametrize(
    ("methods", "data", "key"),
    [
        ({"pin_code": False}, {}, "pin_disabled"),
        ({"qr_code": False}, {"pin": False, "qr_code": True}, "qr_disabled"),
        ({}, {"pin": False}, "visitor_no_credential"),
    ],
)
async def test_disabled_method_creates_nothing(
    hass: HomeAssistant,
    mock_client: MagicMock,
    door: str,
    methods: dict[str, bool],
    data: dict[str, Any],
    key: str,
) -> None:
    mock_client.get_access_methods.return_value = AccessMethods(methods)
    with pytest.raises(ServiceValidationError) as err:
        await _create(
            hass,
            door=door,
            first_name="G",
            last_name="O",
            end=(dt_util.utcnow() + timedelta(hours=1)).isoformat(),
            **data,
        )
    assert err.value.translation_key == key
    mock_client.create_visitor.assert_not_awaited()


async def test_unknown_methods_use_last_known(
    hass: HomeAssistant, mock_client: MagicMock, door: str
) -> None:
    # Setup read PIN as enabled; a failed fresh read keeps that.
    mock_client.get_access_methods.side_effect = UnifiAccessPermissionError("x")
    response = await _create(
        hass,
        door=door,
        first_name="G",
        last_name="O",
        end=(dt_util.utcnow() + timedelta(hours=1)).isoformat(),
    )
    assert response["pin"] == "4711"


async def test_window_and_door_validation(
    hass: HomeAssistant,
    mock_client: MagicMock,
    door: str,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _create(
            hass,
            door=door,
            first_name="G",
            last_name="O",
            end=(dt_util.utcnow() - timedelta(hours=1)).isoformat(),
        )
    assert err.value.translation_key == "visitor_window"
    intercom = device_registry.async_get_device_by_identifier(
        (DOMAIN, INTERCOM_ID), config_entry.entry_id
    )
    assert intercom is not None
    for device_id in (intercom.id, "nope"):
        with pytest.raises(ServiceValidationError) as err:
            await _create(
                hass,
                door=device_id,
                first_name="G",
                last_name="O",
                end=(dt_util.utcnow() + timedelta(hours=1)).isoformat(),
            )
        assert err.value.translation_key == "door_not_found"


async def test_failed_step_rolls_back(
    hass: HomeAssistant, mock_client: MagicMock, door: str
) -> None:
    mock_client.assign_pin.side_effect = UnifiAccessConnectionError("down")
    end = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    with pytest.raises(HomeAssistantError) as err:
        await _create(hass, door=door, first_name="G", last_name="O", end=end)
    assert err.value.translation_key == "visitor_failed"
    mock_client.delete_visitor.assert_awaited_once_with("visitor-1")
    # A failed rollback is logged, the error still raised.
    mock_client.delete_visitor.side_effect = UnifiAccessConnectionError("down")
    with pytest.raises(HomeAssistantError):
        await _create(hass, door=door, first_name="G", last_name="O", end=end)
    mock_client.create_visitor.side_effect = UnifiAccessConnectionError("down")
    with pytest.raises(HomeAssistantError):
        await _create(hass, door=door, first_name="G", last_name="O", end=end)


async def test_cancel_and_delete(
    hass: HomeAssistant,
    mock_client: MagicMock,
    door: str,
    config_entry: MockConfigEntry,
) -> None:
    data = {"config_entry_id": config_entry.entry_id, "visitor_id": "visitor-1"}
    await hass.services.async_call(DOMAIN, "cancel_visitor", data, blocking=True)
    mock_client.cancel_visitor.assert_awaited_once_with("visitor-1")
    await hass.services.async_call(DOMAIN, "delete_visitor", data, blocking=True)
    mock_client.delete_visitor.assert_awaited_once_with("visitor-1")
    mock_client.cancel_visitor.side_effect = UnifiAccessConnectionError("x")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "cancel_visitor", data, blocking=True)


async def test_entry_checks(
    hass: HomeAssistant,
    mock_client: MagicMock,
    door: str,
    config_entry: MockConfigEntry,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "cancel_visitor",
            {"config_entry_id": "missing", "visitor_id": "v"},
            blocking=True,
        )
    assert err.value.translation_key == "entry_not_found"
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "cancel_visitor",
            {"config_entry_id": config_entry.entry_id, "visitor_id": "v"},
            blocking=True,
        )
    assert err.value.translation_key == "entry_not_loaded"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_access_method_sensors(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    door: str,
    entity_registry: er.EntityRegistry,
) -> None:
    def state(method: str) -> str:
        entity_id = entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{INTERCOM_ID}_{method}_enabled"
        )
        assert entity_id is not None
        current = hass.states.get(entity_id)
        assert current is not None
        return current.state

    assert state("pin_code") == STATE_ON
    assert state("qr_code") == STATE_OFF
    (stream,) = mock_stream
    for data in (
        {"id": INTERCOM_ID, "access_method": {"qr_code": {"enabled": "yes"}}},
        {"id": INTERCOM_ID, "access_method": {"qr_code": {"enabled": "yes"}}},
    ):
        event = parse_event(
            json.dumps({"event": "access.data.v2.device.update", "data": data})
        )
        assert event is not None
        stream.push(event)
    await hass.async_block_till_done()
    assert state("qr_code") == STATE_ON
    assert state("pin_code") == STATE_ON


async def test_access_method_sensors_unavailable_when_unreadable(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    mock_client.get_access_methods.side_effect = UnifiAccessPermissionError("x")
    await _setup(hass, config_entry)
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{INTERCOM_ID}_pin_code_enabled"
    )
    assert entity_id is not None
    current = hass.states.get(entity_id)
    assert current is not None
    assert current.state == STATE_UNAVAILABLE


async def test_qr_code_sensor_disabled_by_default(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{INTERCOM_ID}_qr_code_enabled"
    )
    assert entity_id is not None
    entry = entity_registry.async_get(entity_id)
    assert entry is not None
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
