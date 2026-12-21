"""Diagnostics never carry the token, the host or the RTSPS URL."""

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

from custom_components.unifi_access_intercom.const import CONF_RTSPS_URL, DOMAIN

from .conftest import HOST, RTSPS_URL, TOKEN, USER_INPUT


async def test_diagnostics_redact_secrets(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, mock_client: MagicMock
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=HOST,
        data={**USER_INPUT, CONF_RTSPS_URL: RTSPS_URL},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = cast(
        "dict[str, Any]",
        await get_diagnostics_for_config_entry(hass, hass_client, entry),
    )
    dumped = json.dumps(diagnostics)
    for secret in (TOKEN, HOST, RTSPS_URL, "streamkey"):
        assert secret not in dumped
    assert diagnostics["entry"]["data"][CONF_RTSPS_URL] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["verify_ssl"] is False
    assert diagnostics["topology"] == {"intercoms": 1, "viewers": 2, "doors": 1}
