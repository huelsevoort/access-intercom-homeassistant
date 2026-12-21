"""Lock rule select, set_lock_rule action, evacuation and lockdown switches."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_OPTION,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import (
    EmergencyStatus,
    LockRule,
    LockRuleType,
    Topology,
    UnifiAccessConnectionError,
    UnifiAccessPermissionError,
    parse_event,
)

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, INTERCOM_ID, StreamList, load, pass_time


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _id(entity_registry: er.EntityRegistry, platform: str, unique_id: str) -> str:
    entity_id = entity_registry.async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None
    return entity_id


def _state(hass: HomeAssistant, entity_id: str) -> Any:
    state = hass.states.get(entity_id)
    assert state is not None
    return state


async def test_select_reflects_and_sets_rule(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    select = _id(entity_registry, "select", f"{DOOR_ID}_lock_rule")
    state = _state(hass, select)
    assert state.state == "schedule"
    assert state.attributes["options"] == [
        "schedule",
        "keep_unlock",
        "keep_lock",
        "lock_now",
    ]
    mock_client.get_lock_rule.return_value = LockRule(
        LockRuleType.KEEP_UNLOCK, None, "keep_unlock"
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: select, ATTR_OPTION: "keep_unlock"},
        blocking=True,
    )
    mock_client.set_lock_rule.assert_awaited_with(
        DOOR_ID, LockRuleType.KEEP_UNLOCK, interval=None
    )
    assert _state(hass, select).state == "keep_unlock"

    for option, rule in (
        ("schedule", LockRuleType.RESET),
        ("lock_now", LockRuleType.LOCK_NOW),
        ("keep_lock", LockRuleType.KEEP_LOCK),
    ):
        await hass.services.async_call(
            "select",
            "select_option",
            {ATTR_ENTITY_ID: select, ATTR_OPTION: option},
            blocking=True,
        )
        mock_client.set_lock_rule.assert_awaited_with(DOOR_ID, rule, interval=None)


async def test_action_sets_custom_interval(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    select = _id(entity_registry, "select", f"{DOOR_ID}_lock_rule")
    mock_client.get_lock_rule.return_value = LockRule(
        LockRuleType.CUSTOM, None, "custom"
    )
    await hass.services.async_call(
        DOMAIN,
        "set_lock_rule",
        {ATTR_ENTITY_ID: select, "rule": "custom", "interval": 15},
        blocking=True,
    )
    mock_client.set_lock_rule.assert_awaited_with(
        DOOR_ID, LockRuleType.CUSTOM, interval=15
    )
    state = _state(hass, select)
    assert state.state == "custom"
    assert "custom" in state.attributes["options"]
    # Picking the active custom rule again changes nothing.
    calls = mock_client.set_lock_rule.await_count
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: select, ATTR_OPTION: "custom"},
        blocking=True,
    )
    assert mock_client.set_lock_rule.await_count == calls


async def test_action_errors(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    select = _id(entity_registry, "select", f"{DOOR_ID}_lock_rule")
    mock_client.set_lock_rule.side_effect = ValueError("lock rule")
    with pytest.raises(ServiceValidationError) as validation:
        await hass.services.async_call(
            DOMAIN,
            "set_lock_rule",
            {ATTR_ENTITY_ID: select, "rule": "custom"},
            blocking=True,
        )
    assert validation.value.translation_key == "interval_required"
    mock_client.set_lock_rule.side_effect = UnifiAccessConnectionError("down")
    with pytest.raises(HomeAssistantError) as failed:
        await hass.services.async_call(
            DOMAIN,
            "set_lock_rule",
            {ATTR_ENTITY_ID: select, "rule": "keep_lock"},
            blocking=True,
        )
    assert failed.value.translation_key == "lock_rule_failed"


async def test_unreadable_settings_make_entities_unavailable(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    mock_client.get_lock_rule.side_effect = UnifiAccessPermissionError("x")
    mock_client.get_emergency.side_effect = UnifiAccessPermissionError("x")
    await _setup(hass, config_entry)
    for platform, unique_id in (
        ("select", f"{DOOR_ID}_lock_rule"),
        ("switch", f"{INTERCOM_ID}_evacuation"),
        ("switch", f"{INTERCOM_ID}_lockdown"),
    ):
        entity_id = _id(entity_registry, platform, unique_id)
        assert _state(hass, entity_id).state == STATE_UNAVAILABLE
    # A failed re-read after a change keeps the state unavailable too.
    await config_entry.runtime_data.async_refresh_lock_rule(DOOR_ID)
    assert DOOR_ID not in config_entry.runtime_data.lock_rules


async def test_rule_set_elsewhere_is_read_once_the_door_reports_it(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    select = _id(entity_registry, "select", f"{DOOR_ID}_lock_rule")

    async def push(**state: Any) -> None:
        event = parse_event(
            json.dumps(
                {
                    "event": "access.data.v2.location.update",
                    "data": {"id": DOOR_ID, "state": state},
                }
            )
        )
        assert event is not None
        mock_stream[0].push(event)
        await pass_time(hass, 0)

    await push(lock="locked")
    reads = mock_client.get_lock_rule.await_count
    # The same again, or a frame that says nothing about the lock: no read.
    await push(lock="locked")
    await push(dps="open")
    assert mock_client.get_lock_rule.await_count == reads

    mock_client.get_lock_rule.return_value = LockRule(
        LockRuleType.KEEP_UNLOCK, None, "keep_unlock"
    )
    await push(lock="unlocked", remain_unlock={"type": "keep_unlock", "until": 0})
    assert mock_client.get_lock_rule.await_count == reads + 1
    assert _state(hass, select).state == "keep_unlock"


async def test_emergency_switches(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry)
    evacuation = _id(entity_registry, "switch", f"{INTERCOM_ID}_evacuation")
    lockdown = _id(entity_registry, "switch", f"{INTERCOM_ID}_lockdown")
    assert _state(hass, evacuation).state == STATE_OFF

    await hass.services.async_call(
        "switch", "turn_on", {ATTR_ENTITY_ID: lockdown}, blocking=True
    )
    mock_client.set_emergency.assert_awaited_with(
        EmergencyStatus(evacuation=False, lockdown=True)
    )
    assert _state(hass, lockdown).state == STATE_ON
    await hass.services.async_call(
        "switch", "turn_off", {ATTR_ENTITY_ID: lockdown}, blocking=True
    )
    assert _state(hass, lockdown).state == STATE_OFF

    # Pushed settings update the switches; partial frames keep the rest.
    (stream,) = mock_stream
    for data in ({"evacuation": True}, {"pin_code_length": 6}, {"lockdown": "yes"}):
        event = parse_event(
            json.dumps({"event": "access.data.setting.update", "data": data})
        )
        assert event is not None
        stream.push(event)
    await hass.async_block_till_done()
    assert _state(hass, evacuation).state == STATE_ON
    assert _state(hass, lockdown).state == STATE_ON

    mock_client.set_emergency.side_effect = UnifiAccessConnectionError("down")
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "switch", "turn_off", {ATTR_ENTITY_ID: evacuation}, blocking=True
        )
    assert err.value.translation_key == "emergency_failed"


async def test_setting_push_before_status_is_known(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    mock_client.get_emergency.side_effect = UnifiAccessConnectionError("x")
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    event = parse_event(
        json.dumps({"event": "access.data.setting.update", "data": {"lockdown": True}})
    )
    assert event is not None
    stream.push(event)
    await hass.async_block_till_done()
    assert config_entry.runtime_data.emergency is None


async def test_no_intercom_no_switches(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    mock_client.get_topology.return_value = Topology.from_api([], load("doors.json"))
    await _setup(hass, config_entry)
    assert (
        entity_registry.async_get_entity_id("switch", DOMAIN, f"{INTERCOM_ID}_lockdown")
        is None
    )
