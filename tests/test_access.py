"""Door access events from ``access.logs.add``."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import AccessEvent, parse_event

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import DOOR_ID, StreamList


def log_frame(
    provider: str,
    actor_type: str,
    *,
    door: str = DOOR_ID,
    message: str = "Unlock",
    result: str = "ACCESS",
) -> AccessEvent:
    data: dict[str, Any] = {
        # The controller leaves both empty in these frames.
        "_id": "",
        "@timestamp": "",
        "tag": "access",
        "_source": {
            "event": {
                "type": "access.door.unlock",
                "display_message": message,
                "result": result,
            },
            "actor": {"id": "a1", "type": actor_type, "display_name": "Resident One"},
            "authentication": {"credential_provider": provider},
            "target": [
                {"type": "door", "id": door},
                {"type": "activities_resource", "id": "capture-1"},
            ],
        },
    }
    event = parse_event(json.dumps({"event": "access.logs.add", "data": data}))
    assert event is not None
    return event


async def _state(hass: HomeAssistant, entity_registry: er.EntityRegistry) -> Any:
    entity_id = entity_registry.async_get_entity_id(
        "event", DOMAIN, f"{DOOR_ID}_access"
    )
    assert entity_id is not None
    return hass.states.get(entity_id)


async def test_access_events(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert (await _state(hass, entity_registry)).state == STATE_UNKNOWN
    (stream,) = mock_stream

    stream.push(log_frame("PIN_CODE", "visitor"))
    await hass.async_block_till_done()
    state = await _state(hass, entity_registry)
    assert state.attributes["event_type"] == "pin"
    assert state.attributes["result"] == "granted"
    assert state.attributes["actor_type"] == "visitor"
    assert state.attributes["capture_id"] == "capture-1"
    # No resident names anywhere in the state.
    assert "Resident One" not in json.dumps(dict(state.attributes))

    stream.push(log_frame("REMOTE_THROUGH_UAH", "intercom"))
    await hass.async_block_till_done()
    assert (await _state(hass, entity_registry)).attributes["event_type"] == "viewer"

    # Other Doors, missed Rings and non-access logs fire nothing here.
    before = (await _state(hass, entity_registry)).state
    stream.push(log_frame("PIN_CODE", "visitor", door="other-door"))
    stream.push(
        log_frame(
            "",
            "device",
            message="Call Missed",
            result="BLOCKED",
        )
    )
    stream.push(
        parse_event(json.dumps({"event": "access.logs.add", "data": {}}))  # type: ignore[arg-type]
    )
    await hass.async_block_till_done()
    assert (await _state(hass, entity_registry)).state == before
