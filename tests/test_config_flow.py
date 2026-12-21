"""Config flow: success, errors and duplicate controllers."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import (
    Permission,
    Topology,
    UnifiAccessApiError,
    UnifiAccessAuthenticationError,
    UnifiAccessConnectionError,
    UnifiAccessPermissionError,
)

from custom_components.unifi_access_intercom.const import DOMAIN

from .conftest import HOST, USER_INPUT


async def _start(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    return str(result["flow_id"])


async def _connect(hass: HomeAssistant, flow_id: str) -> None:
    """Submit the user step and land on the optional camera step."""
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "camera"


async def test_user_flow_creates_entry(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    flow_id = await _start(hass)
    await _connect(hass, flow_id)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Front Door"
    assert result["data"] == USER_INPUT
    assert result["result"].unique_id == HOST
    _, host, token = mock_client.factory.call_args.args
    assert (host, token) == (HOST, USER_INPUT["api_token"])
    assert mock_client.factory.call_args.kwargs["verify_ssl"] is False


async def test_title_falls_back_to_host_without_intercom(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    mock_client.get_topology.return_value = Topology.from_api([], [])
    flow_id = await _start(hass)
    await _connect(hass, flow_id)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == HOST


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (UnifiAccessConnectionError("down"), "cannot_connect"),
        (UnifiAccessApiError("CODE_SYSTEM_ERROR"), "cannot_connect"),
        (UnifiAccessAuthenticationError("CODE_AUTH_FAILED"), "invalid_auth"),
        (UnifiAccessPermissionError("CODE_UNAUTHORIZED"), "missing_permission"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_user_flow_errors_then_recovers(
    hass: HomeAssistant,
    mock_client: MagicMock,
    error: Exception,
    expected: str,
) -> None:
    mock_client.get_topology.side_effect = error
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}

    mock_client.get_topology.side_effect = None
    await _connect(hass, flow_id)


async def test_user_flow_lists_missing_permissions(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    mock_client.missing_permissions.return_value = {
        Permission.WEBHOOKS,
        Permission.SYSTEM_LOG,
    }
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "missing_permission"}
    assert result["description_placeholders"] == {"missing": "system_log, webhooks"}


async def test_user_flow_aborts_for_configured_controller(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {**USER_INPUT, "host": HOST.upper()}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
