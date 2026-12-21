"""Diagnostics: the state that helps debugging, nothing that identifies a home."""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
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
    RTSPS_URL,
    TOKEN,
    USER_INPUT,
    VIEWER_IDS,
    StreamList,
    intercom_frame,
    viewer_pair,
)

REDACTED = "**REDACTED**"
RESIDENT = "Resident Surname"


async def _diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_client: MagicMock,
    mock_stream: StreamList,
) -> tuple[MockConfigEntry, dict[str, Any]]:
    mock_client.get_call_target_names.return_value = {CALL_TARGET_IDS[0]: RESIDENT}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=HOST,
        data={**USER_INPUT, CONF_RTSPS_URL: RTSPS_URL},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    mock_stream[0].push(intercom_frame(viewer_pair(CALL_TARGET_IDS[0], VIEWER_IDS[0])))
    await hass.async_block_till_done()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    return entry, cast("dict[str, Any]", diagnostics)


async def test_diagnostics_leave_out_secrets_and_names(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_client: MagicMock,
    mock_stream: StreamList,
) -> None:
    entry, diagnostics = await _diagnostics(hass, hass_client, mock_client, mock_stream)
    dumped = json.dumps(diagnostics)
    secrets = (
        TOKEN,
        HOST,
        RTSPS_URL,
        "streamkey",
        entry.data["webhook_id"],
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
    for key in ("api_token", "host", "rtsps_url", "webhook_id"):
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
    }
    assert diagnostics["call_targets_authoritative"] is True
    assert diagnostics["connected"] is True
    assert diagnostics["rings"] == {
        "webhook_error": None,
        "webhook_confirmed": False,
        "log_fallback_polling": True,
    }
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
    assert diagnostics["rings"]["webhook_error"] == (
        "Cannot reach https://**REDACTED**:12445"
    )
