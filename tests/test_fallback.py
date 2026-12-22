"""Ring fallback: system log polling and the repair issue."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
from unifi_access_intercom import UnifiAccessConnectionError

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import (
    CALL_TARGET_IDS,
    DOOR_ID,
    INTERCOM_ID,
    VIEWER_IDS,
    StreamList,
    intercom_frame,
    viewer_pair,
)
from .test_rings import _event_state, _post, completed, incoming

A, B, _ = CALL_TARGET_IDS


def log_ring(log_id: str, target: str = A, name: str = "1 Entry A") -> dict[str, Any]:
    return {
        "_id": log_id,
        "_source": {
            "event": {"type": "access.remotecall.request"},
            "target": [
                {"type": "UA-G3-Intercom", "id": INTERCOM_ID},
                {"type": "door", "id": DOOR_ID},
                {"type": "directory", "id": target, "display_name": name},
            ],
        },
    }


def log_missed(log_id: str) -> dict[str, Any]:
    return {
        "_id": log_id,
        "_source": {
            "event": {
                "type": "access.door.unlock",
                "result": "BLOCKED",
                "log_key": "access.doorbell.missed.from_door_to_viewer",
            },
            "target": [{"type": "UA-G3-Intercom", "id": INTERCOM_ID}],
        },
    }


async def _tick(hass: HomeAssistant, seconds: int = 6) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"webhook_{entry.entry_id}")


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, mock_stream: StreamList
) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (stream,) = mock_stream
    stream.push(
        intercom_frame(viewer_pair(A, VIEWER_IDS[0]), viewer_pair(B, VIEWER_IDS[1]))
    )
    await hass.async_block_till_done()


async def test_registration_failure_polls_log_and_raises_issue(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    mock_client.list_webhooks.side_effect = UnifiAccessConnectionError("down")
    # The baseline poll sees an old Ring, which must not fire.
    mock_client.get_system_logs.return_value = [log_ring("old")]
    await _setup(hass, config_entry, mock_stream)
    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.translation_key == "webhook_failed"
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["error"] == "down"

    await _tick(hass)
    assert _event_state(hass, entity_registry, A).state == STATE_UNKNOWN
    mock_client.get_system_logs.return_value = [log_ring("new"), log_ring("old")]
    await _tick(hass)
    state = _event_state(hass, entity_registry, A)
    assert state.attributes["event_type"] == "ring"
    assert state.attributes["request_id"] == "new"
    assert state.attributes["call_target_name"] == "Entry A"
    assert state.attributes["capture_path"] is None
    intercom = _event_state(hass, entity_registry, INTERCOM_ID)
    assert intercom.attributes["event_type"] == "ring"

    mock_client.get_system_logs.return_value = [
        log_missed("m1"),
        log_ring("new"),
        log_ring("old"),
    ]
    await _tick(hass)
    assert _event_state(hass, entity_registry, A).attributes["event_type"] == "missed"
    # The issue stays: the webhook never worked.
    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.translation_key == "webhook_failed"


async def test_unconfirmed_webhook_then_log_ring_raises_issue_delivery_clears(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    await _setup(hass, config_entry, mock_stream)
    rings = config_entry.runtime_data.rings
    assert rings.as_diagnostics()["log_fallback_polling"]
    assert _issue(hass, config_entry) is None
    await _tick(hass)
    mock_client.get_system_logs.return_value = [log_ring("r1")]
    await _tick(hass)
    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.translation_key == "webhook_unreachable"

    assert await _post(hass_client_no_auth, config_entry, completed(400, "x")) == 200
    await hass.async_block_till_done()
    assert _issue(hass, config_entry) is None
    assert not rings.as_diagnostics()["log_fallback_polling"]
    assert rings.as_diagnostics()["webhook_confirmed"]
    calls = mock_client.get_system_logs.await_count
    await _tick(hass)
    assert mock_client.get_system_logs.await_count == calls
    # Later deliveries change nothing.
    assert await _post(hass_client_no_auth, config_entry, completed(400, "y")) == 200


async def test_bad_signature_issue(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    await _setup(hass, config_entry, mock_stream)
    await _tick(hass)
    status = await _post(
        hass_client_no_auth,
        config_entry,
        incoming(),
        secret="wrong",  # noqa: S106
    )
    assert status == 401
    mock_client.get_system_logs.return_value = [log_ring("r1")]
    await _tick(hass)
    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.translation_key == "webhook_signature"


async def test_log_ring_after_webhook_ring_fires_once(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry, mock_stream)
    await _tick(hass)
    fired: list[str] = []
    entity_id = entity_registry.async_get_entity_id("event", DOMAIN, f"{A}_doorbell")

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if (
            event.data["entity_id"] == entity_id
            and new
            and "request_id" in (new.attributes)
        ):
            fired.append(new.attributes["request_id"])

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    # The delivery comes while the log is being read, so both tell of the Ring.
    answer = asyncio.Event()

    async def slow(**_: Any) -> list[Any]:
        await answer.wait()
        return [log_ring("other", B, "2 Entry B"), log_ring("late")]

    mock_client.get_system_logs.side_effect = slow
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await asyncio.sleep(0)
    await _post(hass_client_no_auth, config_entry, incoming())
    answer.set()
    await hass.async_block_till_done()
    assert fired == ["request000000000000000001"]
    # A Ring of another Call target at that time is a Ring of its own.
    state = _event_state(hass, entity_registry, B)
    assert state.attributes["request_id"] == "other"


async def test_poll_errors_and_unmatched_missed_are_tolerated(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry, mock_stream)
    mock_client.get_system_logs.side_effect = UnifiAccessConnectionError("x")
    await _tick(hass)
    mock_client.get_system_logs.side_effect = None
    await _tick(hass)
    mock_client.get_system_logs.return_value = [log_missed("m1")]
    await _tick(hass)
    assert _event_state(hass, entity_registry, A).state == STATE_UNKNOWN


async def test_overlapping_polls_are_skipped(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    await _setup(hass, config_entry, mock_stream)
    release = asyncio.Event()

    async def slow(**_: Any) -> list[Any]:
        await release.wait()
        return []

    mock_client.get_system_logs.side_effect = slow
    calls = mock_client.get_system_logs.await_count
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await asyncio.sleep(0)
    # A registration that fails now has the log read again, while it is read.
    mock_client.list_webhooks.side_effect = UnifiAccessConnectionError("down")
    await config_entry.runtime_data.rings.async_check()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=12))
    await asyncio.sleep(0)
    assert mock_client.get_system_logs.await_count == calls + 1
    release.set()
    await hass.async_block_till_done()
    await _tick(hass)
    assert mock_client.get_system_logs.await_count == calls + 2


async def test_unload_stops_polling_and_drops_issue(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    mock_client.list_webhooks.side_effect = UnifiAccessConnectionError("down")
    await _setup(hass, config_entry, mock_stream)
    assert _issue(hass, config_entry) is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, config_entry) is None
    calls = mock_client.get_system_logs.await_count
    await _tick(hass)
    assert mock_client.get_system_logs.await_count == calls
