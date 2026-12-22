"""The Ring webhook looks after itself, and the log steps in when it cannot."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
from unifi_access_intercom import (
    RING_WEBHOOK_EVENTS,
    AccessEvent,
    UnifiAccessConnectionError,
    WebhookEndpoint,
    parse_event,
)

from custom_components.unifi_access_intercom import ring_log
from custom_components.unifi_access_intercom.const import (
    CONF_WEBHOOK_CONFIRMED,
    CONF_WEBHOOK_ID,
    DOMAIN,
)

from .conftest import (
    CALL_TARGET_IDS,
    INTERNAL_URL,
    VIEWER_IDS,
    WEBHOOK_SECRET,
    StreamList,
    intercom_frame,
    pass_time,
    viewer_pair,
)
from .test_fallback import _setup, log_missed, log_ring
from .test_live_state import push_frame
from .test_rings import _event_state, _post, completed, incoming

A, B, _ = CALL_TARGET_IDS
WATCH = 301
POLL = 6


def at(hit: dict[str, Any], when: datetime) -> dict[str, Any]:
    """Give a log hit the controller's timestamp."""
    hit["_source"]["event"]["published"] = int(when.timestamp() * 1000)
    return hit


def ours(entry: MockConfigEntry, **changes: Any) -> WebhookEndpoint:
    """Our endpoint as the controller lists it."""
    values: dict[str, Any] = {
        "id": "endpoint-0001",
        "name": f"Home Assistant ({entry.entry_id})",
        "endpoint": f"{INTERNAL_URL}/api/webhook/{entry.data[CONF_WEBHOOK_ID]}",
        "events": RING_WEBHOOK_EVENTS,
        "secret": WEBHOOK_SECRET,
    }
    return WebhookEndpoint(**{**values, **changes})


@pytest.fixture
async def confirmed(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> MagicMock:
    """An entry whose webhook delivered once."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_stream[0].push(
        intercom_frame(viewer_pair(A, VIEWER_IDS[0]), viewer_pair(B, VIEWER_IDS[1]))
    )
    mock_client.list_webhooks.return_value = [ours(config_entry)]
    assert await _post(hass_client_no_auth, config_entry, completed(400, "x")) == 200
    await pass_time(hass, 0)
    return mock_client


def _state(entry: MockConfigEntry) -> dict[str, Any]:
    """How Rings come in, as the diagnostics tell."""
    state: dict[str, Any] = entry.runtime_data.rings.as_diagnostics()
    return state


def _translation_key(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"webhook_{entry.entry_id}")
    return issue.translation_key if issue else None


async def _refused(
    hass: HomeAssistant, entry: MockConfigEntry, client: ClientSessionGenerator
) -> None:
    """A delivery with a wrong signature: the webhook is no longer trusted."""
    assert await _post(client, entry, incoming(), secret="old") == 401  # noqa: S106
    await pass_time(hass, 0)


async def test_proven_webhook_leaves_the_log_alone(
    hass: HomeAssistant, confirmed: MagicMock, config_entry: MockConfigEntry
) -> None:
    assert _state(config_entry)["webhook_confirmed"]
    reads = _state(config_entry)["log_reads"]
    await pass_time(hass, 60)
    assert _state(config_entry)["log_reads"] == reads
    await pass_time(hass, WATCH)
    assert _state(config_entry)["log_reads"] == reads + 1

    # It stays proven over a restart, and nothing is asked every few seconds.
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _state(config_entry)["webhook_confirmed"]
    assert not _state(config_entry)["log_fallback_polling"]
    await pass_time(hass, 60)
    assert _state(config_entry)["log_reads"] == 1


async def test_new_address_has_to_prove_itself(
    hass: HomeAssistant, confirmed: MagicMock, config_entry: MockConfigEntry
) -> None:
    hass.config.internal_url = "http://192.0.2.51:8123"
    await pass_time(hass, 3601)
    confirmed.update_webhook.assert_awaited_once()
    assert confirmed.update_webhook.await_args.args[2].startswith("http://192.0.2.51")
    assert _state(config_entry)["log_fallback_polling"]


async def test_ring_the_webhook_kept_quiet_about(
    hass: HomeAssistant,
    confirmed: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    hass_client_no_auth: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    created = confirmed.create_webhook.await_count
    confirmed.get_system_logs.return_value = [
        at(log_ring("lost"), dt_util.utcnow() + timedelta(seconds=30))
    ]
    await pass_time(hass, WATCH)
    # It rings, late, and the endpoint is made anew.
    state = _event_state(hass, entity_registry, A)
    assert state.attributes["request_id"] == "lost"
    assert "webhook stopped delivering" in caplog.text
    assert _translation_key(hass, config_entry) == "webhook_unreachable"
    assert CONF_WEBHOOK_CONFIRMED not in config_entry.data
    confirmed.delete_webhook.assert_awaited_once_with("endpoint-0001")
    assert confirmed.create_webhook.await_count == created + 1
    # From now on the log is the source, seconds late.
    assert _state(config_entry)["log_fallback_polling"]
    reads = _state(config_entry)["log_reads"]
    await pass_time(hass, POLL)
    assert _state(config_entry)["log_reads"] == reads + 1

    # The next delivery settles it.
    assert await _post(hass_client_no_auth, config_entry, incoming()) == 200
    await hass.async_block_till_done()
    assert _state(config_entry)["webhook_confirmed"]
    assert _translation_key(hass, config_entry) is None


async def test_ring_found_too_late_does_not_ring(
    hass: HomeAssistant,
    confirmed: MagicMock,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Long after the start, and the last read was a while ago.
    freezer.tick(3000)
    monkeypatch.setattr(ring_log, "RECENT_S", -1)
    confirmed.get_system_logs.return_value = [
        log_missed("m"),
        at(log_ring("old"), dt_util.utcnow() - timedelta(minutes=4)),
    ]
    await pass_time(hass, WATCH)
    assert _event_state(hass, entity_registry, A).state == STATE_UNKNOWN
    assert _state(config_entry)["log_fallback_polling"]
    journal = config_entry.runtime_data.journal.as_diagnostics()
    assert any("too late to ring" in line for line in journal)


async def test_ring_the_webhook_told_is_no_reason_to_worry(
    hass: HomeAssistant,
    confirmed: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    assert await _post(hass_client_no_auth, config_entry, incoming()) == 200
    confirmed.get_system_logs.return_value = [
        log_missed("m"),
        at(log_ring("same"), dt_util.utcnow() + timedelta(seconds=2)),
        # Before this start: the previous instance dealt with it.
        at(log_ring("before", B), dt_util.utcnow() - timedelta(minutes=4)),
    ]
    await pass_time(hass, WATCH)
    assert _state(config_entry)["webhook_confirmed"]


def _missed_call() -> AccessEvent:
    return push_frame(
        "access.logs.add",
        {
            "_source": {
                "event": {
                    "type": "access.door.unlock",
                    "result": "BLOCKED",
                    "log_key": "access.doorbell.missed.from_door_to_viewer",
                }
            }
        },
    )


async def test_missed_call_on_the_stream_has_the_log_read_at_once(
    hass: HomeAssistant,
    confirmed: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    reads = _state(config_entry)["log_reads"]
    mock_stream[0].push(_missed_call())
    await pass_time(hass, 4)
    assert _state(config_entry)["log_reads"] == reads + 1
    # While the log is the source it is read all the time anyway.
    await _refused(hass, config_entry, hass_client_no_auth)
    assert _state(config_entry)["log_fallback_polling"]
    mock_stream[0].push(_missed_call())
    await pass_time(hass, 4)
    assert _state(config_entry)["log_reads"] == reads + 1


async def test_failed_registration_heals(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_client.list_webhooks.side_effect = UnifiAccessConnectionError("booting")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _translation_key(hass, config_entry) == "webhook_failed"
    await pass_time(hass, 31)
    assert mock_client.list_webhooks.await_count == 2
    # The pause doubles, and one warning is enough.
    await pass_time(hass, 31)
    assert mock_client.list_webhooks.await_count == 2
    assert caplog.text.count("Could not register the Ring webhook") == 1

    mock_client.list_webhooks.side_effect = None
    await pass_time(hass, 61)
    mock_client.create_webhook.assert_awaited_once()
    assert _translation_key(hass, config_entry) is None
    assert _state(config_entry)["webhook_error"] is None
    assert _state(config_entry)["log_fallback_polling"]


async def test_deleted_endpoint_is_made_again(
    hass: HomeAssistant,
    confirmed: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
) -> None:
    created = confirmed.create_webhook.await_count
    await pass_time(hass, 3601)
    assert confirmed.create_webhook.await_count == created
    # Someone deleted it, or the console was restored from a backup.
    confirmed.list_webhooks.return_value = []
    mock_stream[0].set_connected(False)
    mock_stream[0].set_connected(True)
    await pass_time(hass, 0)
    assert confirmed.create_webhook.await_count == created + 1
    assert _state(config_entry)["webhook_confirmed"]


async def test_failed_check_keeps_a_working_webhook(
    hass: HomeAssistant, confirmed: MagicMock, config_entry: MockConfigEntry
) -> None:
    confirmed.list_webhooks.side_effect = UnifiAccessConnectionError("busy")
    rings = config_entry.runtime_data.rings
    await rings.async_check()
    assert _state(config_entry)["webhook_confirmed"]
    assert _translation_key(hass, config_entry) is None
    # A check that comes before the retry takes its place.
    confirmed.list_webhooks.side_effect = None
    await rings.async_check()
    calls = confirmed.list_webhooks.await_count
    await pass_time(hass, 31)
    assert confirmed.list_webhooks.await_count == calls


async def test_endpoint_without_secret_is_replaced(
    hass: HomeAssistant, confirmed: MagicMock, config_entry: MockConfigEntry
) -> None:
    rings = config_entry.runtime_data.rings
    created = confirmed.create_webhook.await_count
    # We know the secret of our own one, wherever it is in the list.
    confirmed.list_webhooks.return_value = [
        ours(config_entry, id="stray", secret=None),
        ours(config_entry, secret=None),
    ]
    await rings.async_check()
    confirmed.delete_webhook.assert_awaited_once_with("stray")
    assert confirmed.create_webhook.await_count == created
    # Not of another one: its deliveries could never be checked.
    confirmed.list_webhooks.return_value = [ours(config_entry, id="stray", secret=None)]
    await rings.async_check()
    assert confirmed.create_webhook.await_count == created + 1


async def test_wrong_signature_gets_a_new_endpoint_once_an_hour(
    hass: HomeAssistant,
    confirmed: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    created = confirmed.create_webhook.await_count
    for _ in range(3):
        status = await _post(
            hass_client_no_auth,
            config_entry,
            incoming(),
            secret="old",  # noqa: S106
        )
        assert status == 401
    await pass_time(hass, 0)
    assert confirmed.create_webhook.await_count == created + 1
    assert _state(config_entry)["log_fallback_polling"]
    assert _state(config_entry)["webhook_rejected"] == 3


async def test_failed_replacement_falls_back_to_the_log(
    hass: HomeAssistant,
    confirmed: MagicMock,
    config_entry: MockConfigEntry,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    confirmed.create_webhook.side_effect = UnifiAccessConnectionError("full")
    rings = config_entry.runtime_data.rings
    await _refused(hass, config_entry, hass_client_no_auth)
    assert _state(config_entry)["log_fallback_polling"]
    assert _translation_key(hass, config_entry) == "webhook_failed"
    # Unloading in this state waits for nothing and deletes nothing.
    deleted = confirmed.delete_webhook.await_count
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert confirmed.delete_webhook.await_count == deleted
    listed = confirmed.list_webhooks.await_count
    await rings.async_check()
    assert confirmed.list_webhooks.await_count == listed


async def test_unload_while_talking_to_the_controller_leaves_nothing(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    rings = config_entry.runtime_data.rings
    journal = config_entry.runtime_data.journal
    answer = asyncio.Event()

    async def slow_log(**_: Any) -> list[Any]:
        await answer.wait()
        return [log_ring("during")]

    async def slow_list() -> list[Any]:
        await answer.wait()
        raise UnifiAccessConnectionError

    mock_client.get_system_logs.side_effect = slow_log
    mock_client.list_webhooks.side_effect = slow_list
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=POLL))
    check = asyncio.create_task(rings.async_check())
    await asyncio.sleep(0)
    assert _state(config_entry)["log_reads"] == 2
    unload = asyncio.create_task(
        hass.config_entries.async_unload(config_entry.entry_id)
    )
    await asyncio.sleep(0.05)
    answer.set()
    assert await unload
    await check
    await hass.async_block_till_done()
    assert not rings.as_diagnostics()["log_fallback_polling"]
    assert not any("[ring]" in line for line in journal.as_diagnostics())
    assert _translation_key(hass, config_entry) is None


async def test_unreadable_log_is_asked_less_often(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.get_system_logs.side_effect = UnifiAccessConnectionError("down")
    await pass_time(hass, POLL)
    assert _state(config_entry)["log_read_failures"] == 1
    await pass_time(hass, POLL)
    assert _state(config_entry)["log_read_failures"] == 1
    for _ in range(6):
        await pass_time(hass, 61)
    assert _state(config_entry)["log_read_failures"] == 7
    mock_client.get_system_logs.side_effect = None
    await pass_time(hass, 61)
    assert _state(config_entry)["log_read_failures"] == 0
    reads = _state(config_entry)["log_reads"]
    await pass_time(hass, POLL)
    assert _state(config_entry)["log_reads"] == reads + 1


async def test_missed_call_never_ends_a_later_ring(
    hass: HomeAssistant,
    internal_url: None,
    mock_client: MagicMock,
    mock_stream: StreamList,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await _setup(hass, config_entry, mock_stream)
    await pass_time(hass, POLL)
    now = dt_util.utcnow()
    ring = at(log_ring("ring"), now)
    earlier = at(log_missed("earlier"), now - timedelta(minutes=1))
    mock_client.get_system_logs.return_value = [earlier, ring]
    await pass_time(hass, POLL)
    state = _event_state(hass, entity_registry, A)
    assert state.attributes["event_type"] == "ring"
    later = at(log_missed("later"), now + timedelta(minutes=1))
    mock_client.get_system_logs.return_value = [later, earlier, ring]
    await pass_time(hass, POLL)
    state = _event_state(hass, entity_registry, A)
    assert state.attributes["event_type"] == "missed"


def test_missed_call_frame_is_no_access_attempt() -> None:
    event = _missed_call()
    assert parse_event("Hello") is None
    assert event.access is None  # type: ignore[attr-defined]
