"""Rings via the controller webhook: registration, deliveries, events."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.network import NoURLAvailableError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
from unifi_access_intercom import (
    RING_WEBHOOK_EVENTS,
    RingOutcome,
    UnifiAccessConnectionError,
    WebhookEndpoint,
)

from custom_components.unifi_access_intercom.const import CONF_WEBHOOK_ID, DOMAIN
from custom_components.unifi_access_intercom.rings import (
    MAX_TRACKED,
    RingEvent,
    RingEventType,
    RingTracker,
)

from .conftest import (
    CALL_TARGET_IDS,
    DOOR_ID,
    INTERCOM_ID,
    INTERNAL_URL,
    VIEWER_IDS,
    WEBHOOK_SECRET,
    StreamList,
    intercom_frame,
    viewer_pair,
)

A, B, _ = CALL_TARGET_IDS
REQUEST = "request000000000000000001"


def incoming(
    target: str = A, name: str = "1 Entry A", request: str = REQUEST
) -> dict[str, Any]:
    return {
        "event": "access.doorbell.incoming",
        "data": {
            "location": {
                "id": DOOR_ID,
                "extras": {"door_thumbnail": "/preview/capture_1.jpg"},
            },
            "device": {"id": INTERCOM_ID, "device_type": "UA-G3-Intercom"},
            "actor": None,
            "object": {
                "directory_id": target,
                "directory_name": name,
                "request_id": request,
            },
        },
    }


def completed(code: int, request: str = REQUEST) -> dict[str, Any]:
    return {
        "event": "access.doorbell.completed",
        "data": {
            "device": {"id": INTERCOM_ID},
            "object": {"reason_code": code, "request_id": request},
        },
    }


def signed(body: bytes, secret: str = WEBHOOK_SECRET) -> dict[str, str]:
    t = int(time.time())
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256)
    return {"Signature": f"t={t},v1={mac.hexdigest()}"}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _webhook_path(entry: MockConfigEntry) -> str:
    return f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}"


async def _post(
    hass_client_no_auth: ClientSessionGenerator,
    entry: MockConfigEntry,
    payload: dict[str, Any],
    *,
    secret: str = WEBHOOK_SECRET,
    chunked: bool = False,
) -> int:
    client = await hass_client_no_auth()
    body = json.dumps(payload).encode()

    async def chunks() -> AsyncIterator[bytes]:
        yield body[:10]
        yield body[10:]

    response = await client.post(
        _webhook_path(entry),
        data=chunks() if chunked else body,
        headers=signed(body, secret),
    )
    return response.status


def _event_state(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, item_id: str
) -> Any:
    entity_id = entity_registry.async_get_entity_id(
        "event", DOMAIN, f"{item_id}_doorbell"
    )
    assert entity_id is not None, item_id
    return hass.states.get(entity_id)


@pytest.fixture
async def loaded(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> MagicMock:
    mock_client.get_call_target_names.return_value = {A: "Entry A"}
    await _setup(hass, config_entry)
    (stream,) = mock_stream
    stream.push(
        intercom_frame(viewer_pair(A, VIEWER_IDS[0]), viewer_pair(B, VIEWER_IDS[1]))
    )
    await hass.async_block_till_done()
    return mock_client


async def test_registers_controller_endpoint(
    hass: HomeAssistant, loaded: MagicMock, config_entry: MockConfigEntry
) -> None:
    loaded.create_webhook.assert_awaited_once()
    name, url = loaded.create_webhook.await_args.args
    assert name == f"Home Assistant ({config_entry.entry_id})"
    assert url == f"{INTERNAL_URL}{_webhook_path(config_entry)}"


async def test_ring_fires_intercom_and_call_target(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    assert _event_state(hass, entity_registry, B).state == STATE_UNKNOWN
    assert (
        await _post(hass_client_no_auth, config_entry, incoming(), chunked=True) == 200
    )
    await hass.async_block_till_done()
    for item in (INTERCOM_ID, A):
        state = _event_state(hass, entity_registry, item)
        assert state.attributes["event_type"] == "ring"
        assert state.attributes["device_class"] == "doorbell"
        assert state.attributes["call_target_id"] == A
        assert state.attributes["call_target_name"] == "Entry A"
        assert state.attributes["request_id"] == REQUEST
        assert state.attributes["capture_path"] == "/preview/capture_1.jpg"
    assert _event_state(hass, entity_registry, B).state == STATE_UNKNOWN

    assert await _post(hass_client_no_auth, config_entry, completed(400)) == 200
    await hass.async_block_till_done()
    for item in (INTERCOM_ID, A):
        assert _event_state(hass, entity_registry, item).attributes["event_type"] == (
            "answered"
        )


@pytest.mark.parametrize(
    ("code", "expected", "noted"),
    [
        (400, "answered", "answered (code 400)"),
        (105, "missed", "missed (code 105)"),
        (108, "ring", "ended (code 108), no event"),
    ],
)
async def test_outcomes(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
    code: int,
    expected: str,
    noted: str,
) -> None:
    await _post(hass_client_no_auth, config_entry, incoming())
    await _post(hass_client_no_auth, config_entry, completed(code))
    await hass.async_block_till_done()
    assert _event_state(hass, entity_registry, A).attributes["event_type"] == expected
    # The diagnostics tell how it ended, also when no event says so.
    coordinator = config_entry.runtime_data
    assert coordinator.journal.as_diagnostics()[-1].endswith(f"[ring] {noted}")
    assert coordinator.rings.as_diagnostics()["webhook_events"] == {
        "access.doorbell.incoming": 1,
        "access.doorbell.completed": 1,
    }


async def test_repeats_and_unknown_requests_fire_once(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    await _post(hass_client_no_auth, config_entry, completed(105, "unknown"))
    await hass.async_block_till_done()
    assert _event_state(hass, entity_registry, A).state == STATE_UNKNOWN
    await _post(hass_client_no_auth, config_entry, incoming())
    await hass.async_block_till_done()
    first = _event_state(hass, entity_registry, A).state
    await _post(hass_client_no_auth, config_entry, incoming())
    await hass.async_block_till_done()
    assert _event_state(hass, entity_registry, A).state == first
    await _post(hass_client_no_auth, config_entry, completed(105))
    await hass.async_block_till_done()
    missed = _event_state(hass, entity_registry, A).state
    # 108 follows 105 on a missed Ring: nothing more.
    await _post(hass_client_no_auth, config_entry, completed(105))
    await hass.async_block_till_done()
    assert _event_state(hass, entity_registry, A).state == missed


async def test_ring_names_unknown_call_target(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    await _post(hass_client_no_auth, config_entry, incoming(B, "2 Entry B"))
    await hass.async_block_till_done()
    state = _event_state(hass, entity_registry, B)
    assert state.attributes["call_target_name"] == "Entry B"


async def test_bad_signature_rejected_and_logged_once(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for _ in range(2):
        status = await _post(
            hass_client_no_auth,
            config_entry,
            incoming(),
            secret="wrong",  # noqa: S106
        )
        assert status == 401
    await hass.async_block_till_done()
    assert caplog.text.count("bad signature") == 1
    assert _event_state(hass, entity_registry, A).state == STATE_UNKNOWN


async def test_junk_and_other_events_are_accepted_and_ignored(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    for payload in (
        {"not": "an event"},
        {"event": "access.door.unlock", "data": {}},
        incoming(request=""),
        incoming(B, name=""),
    ):
        assert await _post(hass_client_no_auth, config_entry, payload) == 200
    await hass.async_block_till_done()
    # Only the nameless Ring of B fired, and B kept its Viewer name.
    state = _event_state(hass, entity_registry, B)
    assert state.attributes["call_target_name"] == "Viewer B"


async def test_unload_deletes_endpoint_and_reload_reuses_webhook_id(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    webhook_id = config_entry.data[CONF_WEBHOOK_ID]
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    loaded.delete_webhook.assert_awaited_once_with("endpoint-0001")
    assert loaded.create_webhook.await_count == 2
    assert config_entry.data[CONF_WEBHOOK_ID] == webhook_id
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert loaded.delete_webhook.await_count == 2
    # The HA webhook is gone too.
    assert await _post(hass_client_no_auth, config_entry, incoming()) == 200
    assert hass.data["webhook"].get(webhook_id) is None


async def test_existing_endpoint_is_updated_not_duplicated(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    name = f"Home Assistant ({config_entry.entry_id})"
    mock_client.list_webhooks.return_value = [
        WebhookEndpoint("old-1", name, "http://old/", RING_WEBHOOK_EVENTS, "s1"),
        WebhookEndpoint("old-2", name, "http://old/", RING_WEBHOOK_EVENTS, "s2"),
        WebhookEndpoint("other", "Someone else", "http://x/", (), "s3"),
    ]
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.create_webhook.assert_not_awaited()
    mock_client.delete_webhook.assert_awaited_once_with("old-2")
    mock_client.update_webhook.assert_awaited_once()
    assert mock_client.update_webhook.await_args.args[0] == "old-1"


async def test_matching_endpoint_is_kept(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
    entity_registry: er.EntityRegistry,
) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_WEBHOOK_ID: "fixed-id"}
    )
    name = f"Home Assistant ({config_entry.entry_id})"
    url = f"{INTERNAL_URL}/api/webhook/fixed-id"
    mock_client.list_webhooks.return_value = [
        WebhookEndpoint("kept", name, url, RING_WEBHOOK_EVENTS, WEBHOOK_SECRET)
    ]
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.create_webhook.assert_not_awaited()
    mock_client.update_webhook.assert_not_awaited()
    assert await _post(hass_client_no_auth, config_entry, incoming()) == 200
    await hass.async_block_till_done()
    assert (
        _event_state(hass, entity_registry, INTERCOM_ID).attributes["event_type"]
        == "ring"
    )


async def test_registration_failure_keeps_setup(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_client.list_webhooks.side_effect = UnifiAccessConnectionError("down")
    await _setup(hass, config_entry)
    assert "Could not register the Ring webhook" in caplog.text
    # Deliveries before registration are refused.
    assert await _post(hass_client_no_auth, config_entry, incoming()) == 503
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    mock_client.delete_webhook.assert_not_awaited()


async def test_no_url_keeps_setup(
    hass: HomeAssistant,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "custom_components.unifi_access_intercom.webhook.webhook.async_generate_url",
        side_effect=NoURLAvailableError,
    ):
        await _setup(hass, config_entry)
    assert "no_url" in caplog.text
    mock_client.create_webhook.assert_not_awaited()


async def test_delete_failure_on_unload_is_logged(
    hass: HomeAssistant,
    loaded: MagicMock,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    loaded.delete_webhook.side_effect = UnifiAccessConnectionError("down")
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert "Could not delete the controller webhook" in caplog.text


async def test_tracker_forgets_oldest(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    tracker = RingTracker(hass, entry)

    def ring(request: str) -> RingEvent:
        return RingEvent(RingEventType.RING, None, request, None, None, None)

    for n in range(MAX_TRACKED + 1):
        assert tracker.async_ring(ring(str(n)))
    assert tracker.async_outcome("1", RingOutcome.MISSED)
    # The first one was forgotten: its outcome is unknown, its Ring new again.
    assert not tracker.async_outcome("0", RingOutcome.MISSED)
    assert tracker.async_ring(ring("0"))


async def test_tracker_last_open_ring(hass: HomeAssistant) -> None:
    tracker = RingTracker(hass, MockConfigEntry(domain=DOMAIN))
    tracker.async_ring(RingEvent(RingEventType.RING, "i1", "a", None, None, None))
    tracker.async_ring(RingEvent(RingEventType.RING, "i2", "b", None, None, None))
    assert tracker.last_open_ring(None) == "b"
    assert tracker.last_open_ring("i1") == "a"
    tracker.async_outcome("b", RingOutcome.MISSED)
    assert tracker.last_open_ring(None) == "a"
