"""Config flow: success, errors and duplicate controllers."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST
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


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_reauth_takes_a_new_token(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    result = await config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["host"] == HOST

    mock_client.get_topology.side_effect = UnifiAccessAuthenticationError("401")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_token": "still-wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    mock_client.get_topology.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_token": "new-token"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert {**config_entry.data, "webhook_id": None} == {
        **USER_INPUT,
        "api_token": "new-token",
        "webhook_id": None,
    }
    _, host, token = mock_client.factory.call_args.args
    assert (host, token) == (HOST, "new-token")


async def test_reauth_lists_missing_permissions(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    result = await config_entry.start_reauth_flow(hass)
    mock_client.missing_permissions.return_value = {Permission.WEBHOOKS}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_token": "limited"}
    )
    assert result["errors"] == {"base": "missing_permission"}
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["missing"] == "webhooks"


async def test_reconfigure_moves_to_a_new_address(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"

    new = {"host": "Access.Example", "port": 443, "verify_ssl": True}
    mock_client.get_topology.side_effect = UnifiAccessConnectionError("down")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new)
    assert result["errors"] == {"base": "cannot_connect"}

    mock_client.get_topology.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.unique_id == "access.example"
    assert {**config_entry.data, "webhook_id": None} == {
        **USER_INPUT,
        "host": "access.example",
        "port": 443,
        "verify_ssl": True,
        "webhook_id": None,
    }
    _, host, token = mock_client.factory.call_args.args
    assert (host, token) == ("access.example", USER_INPUT["api_token"])
    assert mock_client.factory.call_args.kwargs == {"port": 443, "verify_ssl": True}


async def test_reconfigure_refuses_another_entrys_controller(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id="192.0.2.99", data={**USER_INPUT, "host": "x"}
    ).add_to_hass(hass)
    await _setup(hass, config_entry)
    result = await config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.99"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert config_entry.data[CONF_HOST] == HOST
