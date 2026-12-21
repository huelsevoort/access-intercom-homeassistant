"""Door control: unlock, lock state and door position."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.lock import LockState
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import AccessEvent, UnifiAccessConnectionError, parse_event

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, StreamList, pass_time


def frame(name: str, data: dict[str, Any]) -> AccessEvent:
    event = parse_event(json.dumps({"event": name, "data": data}))
    assert event is not None
    return event


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(entity_registry: er.EntityRegistry, platform: str, key: str) -> str:
    entity_id = entity_registry.async_get_entity_id(
        platform, DOMAIN, f"{DOOR_ID}_{key}"
    )
    assert entity_id is not None
    return entity_id


@pytest.fixture
async def loaded(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> MagicMock:
    mock_client.unlock_door = AsyncMock()
    await _setup(hass, config_entry)
    return mock_client


async def test_initial_state(
    hass: HomeAssistant, loaded: MagicMock, entity_registry: er.EntityRegistry
) -> None:
    lock = hass.states.get(_entity_id(entity_registry, "lock", "lock"))
    assert lock is not None
    assert lock.state == LockState.LOCKED
    position = hass.states.get(_entity_id(entity_registry, "binary_sensor", "door"))
    assert position is not None
    assert position.state == STATE_ON
    assert position.attributes["device_class"] == "door"


async def test_unlock_calls_api_with_actor(
    hass: HomeAssistant, loaded: MagicMock, entity_registry: er.EntityRegistry
) -> None:
    entity_id = _entity_id(entity_registry, "lock", "lock")
    await hass.services.async_call(
        "lock", "unlock", {ATTR_ENTITY_ID: entity_id}, blocking=True
    )
    loaded.unlock_door.assert_awaited_once_with(
        DOOR_ID, actor_id="home_assistant", actor_name="Home Assistant"
    )


async def test_unlock_error_is_translated(
    hass: HomeAssistant, loaded: MagicMock, entity_registry: er.EntityRegistry
) -> None:
    loaded.unlock_door.side_effect = UnifiAccessConnectionError("down")
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "lock",
            "unlock",
            {ATTR_ENTITY_ID: _entity_id(entity_registry, "lock", "lock")},
            blocking=True,
        )
    assert err.value.translation_key == "unlock_failed"


async def test_lock_is_rejected(
    hass: HomeAssistant, loaded: MagicMock, entity_registry: er.EntityRegistry
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "lock",
            "lock",
            {ATTR_ENTITY_ID: _entity_id(entity_registry, "lock", "lock")},
            blocking=True,
        )
    assert err.value.translation_key == "lock_not_supported"


async def test_pushed_state_updates_entities(
    hass: HomeAssistant,
    loaded: MagicMock,
    mock_stream: StreamList,
    entity_registry: er.EntityRegistry,
) -> None:
    lock_id = _entity_id(entity_registry, "lock", "lock")
    door_id = _entity_id(entity_registry, "binary_sensor", "door")
    (stream,) = mock_stream
    stream.push(
        frame(
            "access.data.v2.location.update",
            {"id": DOOR_ID, "state": {"lock": "unlocked", "dps": "close"}},
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get(lock_id).state == LockState.UNLOCKED  # type: ignore[union-attr]
    assert hass.states.get(door_id).state == STATE_OFF  # type: ignore[union-attr]
    stream.push(
        frame(
            "access.data.location.update",
            {"unique_id": DOOR_ID, "door_lock_relay_status": "lock"},
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get(lock_id).state == LockState.LOCKED  # type: ignore[union-attr]
    assert hass.states.get(door_id).state == STATE_OFF  # type: ignore[union-attr]


async def test_unavailable_while_disconnected(
    hass: HomeAssistant,
    loaded: MagicMock,
    mock_stream: StreamList,
    entity_registry: er.EntityRegistry,
) -> None:
    (stream,) = mock_stream
    stream.set_connected(False)
    await pass_time(hass, 11)
    lock = hass.states.get(_entity_id(entity_registry, "lock", "lock"))
    assert lock is not None
    assert lock.state == STATE_UNAVAILABLE
