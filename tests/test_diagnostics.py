"""Diagnostics: the state that helps debugging, nothing that identifies a home."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any, cast
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
from unifi_access_intercom import UnifiAccessConnectionError

from custom_components.unifi_access_intercom.const import CONF_RTSPS_URL, DOMAIN

from .conftest import (
    CALL_TARGET_IDS,
    DOOR_ID,
    HOST,
    INTERCOM_ID,
    INTERNAL_URL,
    RTSPS_URL,
    TOKEN,
    USER_INPUT,
    VIEWER_IDS,
    StreamList,
    intercom_frame,
    viewer_pair,
)
from .test_rings import _post, incoming

REDACTED = "**REDACTED**"
RESIDENT = "Resident Surname"


async def _diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_client: MagicMock,
    mock_stream: StreamList,
    post: ClientSessionGenerator | None = None,
) -> tuple[MockConfigEntry, dict[str, Any]]:
    mock_client.get_call_target_names.return_value = {CALL_TARGET_IDS[0]: RESIDENT}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=HOST,
        data={**USER_INPUT, CONF_RTSPS_URL: RTSPS_URL},
    )
    entry.add_to_hass(hass)
    # Before any client starts the web server.
    assert await async_setup_component(hass, "diagnostics", {})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    mock_stream[0].push(intercom_frame(viewer_pair(CALL_TARGET_IDS[0], VIEWER_IDS[0])))
    if post is not None:
        assert await _post(post, entry, incoming(CALL_TARGET_IDS[0])) == HTTPStatus.OK
    await hass.async_block_till_done()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    return entry, cast("dict[str, Any]", diagnostics)


async def test_diagnostics_leave_out_secrets_and_names(
    hass: HomeAssistant,
    internal_url: None,
    hass_client: ClientSessionGenerator,
    hass_client_no_auth: ClientSessionGenerator,
    mock_client: MagicMock,
    mock_stream: StreamList,
) -> None:
    # A Ring as well, so everything that remembers one is in the download.
    entry, diagnostics = await _diagnostics(
        hass, hass_client, mock_client, mock_stream, hass_client_no_auth
    )
    assert any("rang (webhook)" in line for line in diagnostics["journal"])
    dumped = json.dumps(diagnostics)
    secrets = (
        TOKEN,
        HOST,
        RTSPS_URL,
        "streamkey",
        entry.data["webhook_id"],
        INTERNAL_URL,
        RESIDENT,
        # Device names, Viewer aliases (resident names), the Door's name.
        "Front Door",
        "Viewer A",
        "UA Intercom Viewer",
        # The thumbnail path carries the reader's MAC; ids can be MACs.
        "reader_",
        INTERCOM_ID,
        DOOR_ID,
        *VIEWER_IDS,
        *CALL_TARGET_IDS,
    )
    for secret in secrets:
        assert secret not in dumped, secret
    data = diagnostics["entry"]["data"]
    for key in (
        "api_token",
        "host",
        "rtsps_url",
        "webhook_id",
        "webhook_confirmed_url",
    ):
        assert data[key] == REDACTED
    assert data["verify_ssl"] is False


async def test_diagnostics_show_the_state(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_client: MagicMock,
    mock_stream: StreamList,
) -> None:
    _, diagnostics = await _diagnostics(hass, hass_client, mock_client, mock_stream)
    topology = diagnostics["topology"]
    (intercom,) = topology["intercoms"]
    intercom_id = intercom["id"]
    assert intercom_id.startswith("id_")
    assert intercom["model"] == "UA-G3-Intercom"
    assert intercom["is_online"] is True
    assert intercom["capabilities"] == ["pin_code", "qr_code"]
    assert intercom["name"] == intercom["alias"] == REDACTED
    assert len(topology["viewers"]) == len(VIEWER_IDS)
    viewer_a = topology["viewers"][0]["id"]
    (door,) = topology["doors"]
    door_id = door["id"]
    # Within one download the pseudonyms line up.
    assert intercom["location_id"] == door_id
    assert door["position_status"] == "open"
    assert door["thumbnail_path"] == REDACTED

    (target,) = diagnostics["call_targets"]
    assert target["id"].startswith("id_")
    assert target == {
        "id": target["id"],
        "intercom_id": intercom_id,
        "name": REDACTED,
        "viewer_ids": [viewer_a],
        "has_app_users": False,
        "listed": True,
    }
    assert diagnostics["call_targets_complete"] is True
    assert diagnostics["connected"] is True
    assert diagnostics["rings"] == {
        "webhook_error": None,
        "webhook_confirmed": False,
        "webhook_deliveries": 0,
        "webhook_events": {},
        "webhook_rejected": 0,
        "webhook_last_delivery": None,
        "log_fallback_polling": True,
        "log_reads": 1,
        "log_read_failures": 0,
    }
    assert diagnostics["last_update_success"] is True
    assert diagnostics["traffic"] == {
        "client": {
            "requests": 0,
            "failures": 0,
            "slowest_s": 0.0,
            "last_failure": None,
            "last_failure_at": None,
        },
        "stream": {
            "connects": 0,
            "frames": 1,
            "unreadable": 0,
            "last_frame_at": None,
            "events": {"access.data.device.update": 1},
        },
    }
    assert diagnostics["connection_losses"] == 0
    assert diagnostics["token_rejections"] == 0
    assert any("[webhook]" in line for line in diagnostics["journal"])
    assert diagnostics["lock_rules"] == {
        door_id: {"type": None, "ended_at": None, "raw_type": None}
    }
    assert diagnostics["emergency"] == {"evacuation": False, "lockdown": False}
    assert diagnostics["access_methods"] == {
        intercom_id: {"pin_code": True, "qr_code": False}
    }


async def test_webhook_error_hides_the_host(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_client: MagicMock,
    mock_stream: StreamList,
) -> None:
    mock_client.list_webhooks.side_effect = UnifiAccessConnectionError(
        f"Cannot reach https://{HOST}:12445"
    )
    _, diagnostics = await _diagnostics(hass, hass_client, mock_client, mock_stream)
    assert diagnostics["rings"]["webhook_error"] == "Cannot reach https://..."
