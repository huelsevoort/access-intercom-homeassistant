"""Finding consoles: the probes, the picker, discovered tiles, new addresses."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_IGNORE,
    SOURCE_SSDP,
    SOURCE_USER,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import UnifiAccessAuthenticationError
from unifi_discovery import AIOUnifiScanner

from custom_components.unifi_access_intercom import config_flow, discovery
from custom_components.unifi_access_intercom.const import DOMAIN
from custom_components.unifi_access_intercom.discovery import Console

from .conftest import HOST, RTSPS_URL, USER_INPUT, FakeNetwork

MAC = "02:00:00:00:00:01"
NEW_HOST = "192.0.2.77"
VLAN_HOST = "198.51.100.1"
TOKEN_INPUT = {k: USER_INPUT[k] for k in ("api_token", "verify_ssl")}
DEVICES = f"https://{HOST}:12445/api/v1/developer/devices"
SYSTEM = f"https://{HOST}/api/system"


async def _dhcp(hass: HomeAssistant, ip: str = HOST) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_DHCP},
        data=DhcpServiceInfo(ip=ip, hostname="", macaddress="020000000001"),
    )


async def _ssdp(hass: HomeAssistant, location: str | None) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=SsdpServiceInfo(
            ssdp_usn="usn", ssdp_st="st", upnp={}, ssdp_location=location
        ),
    )


async def _user(hass: HomeAssistant) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )


def _host_field(result: ConfigFlowResult) -> tuple[Any, Any]:
    """Return the suggested host and the hosts offered for picking."""
    schema = result["data_schema"]
    assert schema is not None
    for key, selector in schema.schema.items():
        if key == "host":
            options = selector.config.get("options", [])
            return (key.description or {}).get("suggested_value"), options
    pytest.fail("no host field")


# --- The probes ---


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"status": 401, "json": {"code": "CODE_UNAUTHORIZED"}}, True),
        ({"json": {"code": "CODE_AUTH_FAILED", "msg": ""}}, True),
        ({"json": {"code": "SUCCESS", "data": []}}, True),
        ({"status": 404}, False),
        ({"exc": TimeoutError()}, False),
    ],
)
async def test_access_is_recognised_by_its_refusal(
    hass: HomeAssistant,
    aioclient_mock: Any,
    answer: dict[str, Any],
    expected: bool,  # noqa: FBT001
) -> None:
    aioclient_mock.get(DEVICES, **answer)
    assert await discovery.async_has_access(hass, HOST) is expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (
            {"json": {"mac": "020000000001", "name": "Home"}},
            Console(HOST, MAC, "Home"),
        ),
        ({"json": {"mac": "junk"}}, Console(HOST)),
        ({"json": ["unexpected"]}, Console(HOST)),
        ({"text": "<html>"}, Console(HOST)),
        ({"exc": TimeoutError()}, Console(HOST)),
    ],
)
async def test_identify(
    hass: HomeAssistant,
    aioclient_mock: Any,
    answer: dict[str, Any],
    expected: Console,
) -> None:
    aioclient_mock.get(SYSTEM, **answer)
    assert await discovery.async_identify(hass, HOST) == expected


ROUTE_HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        (
            (
                "end0\t000A0A0A\t00000000\t0001\t0\t0\t0\t00FFFFFF\n"
                "\n"
                "end0\t00000000\t0A0200C0\t0003\t0\t0\t0\t00000000\n"
            ),
            HOST,
        ),
        ("tun0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\n", None),
        (None, None),
    ],
)
async def test_gateway_console(
    hass: HomeAssistant,
    aioclient_mock: Any,
    tmp_path: Path,
    table: str | None,
    expected: str | None,
) -> None:
    aioclient_mock.get(DEVICES, status=401)
    aioclient_mock.get(SYSTEM, json={})
    routes = tmp_path / "route"
    if table is not None:
        routes.write_text(ROUTE_HEADER + table)
    with patch.object(discovery, "_ROUTES", routes):
        console = await discovery.async_gateway_console(hass)
    assert console == (Console(expected) if expected else None)


async def test_scan_keeps_each_console_with_access_once(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    for host in (HOST, VLAN_HOST):
        aioclient_mock.get(f"https://{host}:12445/api/v1/developer/devices", status=401)
        aioclient_mock.get(f"https://{host}/api/system", json={"mac": "020000000001"})
    aioclient_mock.get(
        f"https://{NEW_HOST}:12445/api/v1/developer/devices", exc=TimeoutError()
    )
    devices = [SimpleNamespace(source_ip=ip) for ip in (HOST, VLAN_HOST, NEW_HOST)]
    with patch.object(AIOUnifiScanner, "async_scan", AsyncMock(return_value=devices)):
        assert await discovery.async_scan(hass) == [Console(HOST, MAC)]


async def test_failed_scan_finds_nothing(hass: HomeAssistant) -> None:
    with patch.object(AIOUnifiScanner, "async_scan", AsyncMock(side_effect=OSError)):
        assert await discovery.async_scan(hass) == []


# --- Adding the integration by hand ---


async def test_router_is_preselected(
    hass: HomeAssistant, mock_client: MagicMock, network: FakeNetwork
) -> None:
    network.gateway = Console(HOST, MAC, "Home")
    network.add(HOST, MAC, "Home")
    result = await _user(hass)
    assert _host_field(result) == (HOST, [{"value": HOST, "label": f"Home ({HOST})"}])
    assert network.scans == 0

    flow_id = result["flow_id"]
    await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == MAC


@pytest.mark.parametrize("found", [[Console(HOST, MAC)], []])
async def test_network_is_searched_when_the_router_has_no_access(
    hass: HomeAssistant, network: FakeNetwork, found: list[Console]
) -> None:
    network.gateway = None
    network.scan = found
    result = await _user(hass)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "search"
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    suggested, options = _host_field(result)
    assert suggested == (HOST if found else None)
    assert len(options) == len(found)


async def test_configured_console_is_not_offered_again(
    hass: HomeAssistant, network: FakeNetwork, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    network.gateway = Console(HOST, MAC)
    result = await _user(hass)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()


async def test_same_console_at_another_address_is_refused(
    hass: HomeAssistant,
    mock_client: MagicMock,
    network: FakeNetwork,
    config_entry: MockConfigEntry,
) -> None:
    config_entry.add_to_hass(hass)
    network.add(HOST, MAC)
    network.add(VLAN_HOST, MAC)
    result = await _user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, "host": VLAN_HOST}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- Discovered by Home Assistant ---


async def test_discovered_console_needs_only_the_token(
    hass: HomeAssistant, mock_client: MagicMock, network: FakeNetwork
) -> None:
    network.add(HOST, MAC, "Home")
    result = await _ssdp(hass, f"http://{HOST}:41417/rootDesc.xml")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"name": "Home", "host": HOST}
    flow_id = result["flow_id"]

    mock_client.get_topology.side_effect = UnifiAccessAuthenticationError("401")
    result = await hass.config_entries.flow.async_configure(flow_id, TOKEN_INPUT)
    assert result["errors"] == {"base": "invalid_auth"}

    mock_client.get_topology.side_effect = None
    result = await hass.config_entries.flow.async_configure(flow_id, TOKEN_INPUT)
    assert result["step_id"] == "camera"
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == USER_INPUT
    assert result["result"].unique_id == MAC


async def test_ubiquiti_device_leads_to_the_router(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    network.gateway = Console(HOST, MAC, "Home")
    result = await _dhcp(hass, "192.0.2.32")
    assert result["step_id"] == "discovery_confirm"
    # The next device behind the same router adds no second tile.
    result = await _dhcp(hass, "192.0.2.33")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


async def test_nothing_is_offered_without_access(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    network.gateway = None
    for result in (await _dhcp(hass), await _ssdp(hass, None)):
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "no_access"


async def test_ignored_console_stays_ignored(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=MAC, source=SOURCE_IGNORE).add_to_hass(
        hass
    )
    network.add(HOST, MAC)
    result = await _dhcp(hass)
    assert result["reason"] == "already_configured"


# --- A console that is set up already ---


def _entry(host: str = HOST, **data: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, unique_id=MAC, data={**USER_INPUT, "host": host, **data}
    )


async def test_entry_from_before_discovery_moves_to_the_mac(
    hass: HomeAssistant, network: FakeNetwork, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    network.add(HOST, MAC)
    network.add(VLAN_HOST, MAC)
    result = await _dhcp(hass, VLAN_HOST)
    assert result["reason"] == "already_configured"
    assert config_entry.unique_id == MAC
    assert config_entry.data["host"] == HOST


async def test_entry_follows_the_console_to_a_new_address(
    hass: HomeAssistant, network: FakeNetwork
) -> None:
    entry = _entry(rtsps_url=RTSPS_URL.replace("192.0.2.1:", f"{HOST}:"))
    entry.add_to_hass(hass)
    network.add(NEW_HOST, MAC)
    with (
        patch.object(config_flow, "SILENT_GAP_S", 0),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await _dhcp(hass, NEW_HOST)
        # A second device gives the console away at the same time.
        await _dhcp(hass, NEW_HOST)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == NEW_HOST
    assert entry.data["rtsps_url"] == f"rtsps://{NEW_HOST}:7441/streamkey0000000"
    reload.assert_called_once_with(entry.entry_id)


@pytest.mark.parametrize("change", ["restarted", "gone", "other", "removed"])
async def test_the_token_goes_to_no_other_address_too_soon(
    hass: HomeAssistant, network: FakeNetwork, change: str
) -> None:
    """Anybody in the network can say to be the console while that restarts."""
    entry = _entry()
    entry.add_to_hass(hass)
    network.add(NEW_HOST, MAC)
    asked = 0

    async def has_access(_hass: HomeAssistant, host: str) -> bool:
        nonlocal asked
        assert host == entry.data["host"] == HOST
        asked += 1
        if asked == 5:
            match change:
                case "restarted":
                    network.add(HOST, MAC)
                case "gone":
                    del network.consoles[NEW_HOST]
                case "other":
                    network.add(NEW_HOST, "02:00:00:00:00:02")
                case "removed":
                    await hass.config_entries.async_remove(entry.entry_id)
        return host in network.consoles

    with (
        patch.object(config_flow, "SILENT_GAP_S", 0),
        patch.object(config_flow, "async_has_access", has_access),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await _dhcp(hass, NEW_HOST)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data["host"] == HOST
    reload.assert_not_called()
    assert asked == (5 if change == "restarted" else config_flow.SILENT_CHECKS)


@pytest.mark.parametrize(
    "entry", [_entry("unifi.example"), _entry(port=443)], ids=["name", "port"]
)
async def test_entry_with_own_routing_keeps_its_address(
    hass: HomeAssistant, network: FakeNetwork, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    before = dict(entry.data)
    network.add(NEW_HOST, MAC)
    result = await _dhcp(hass, NEW_HOST)
    assert result["reason"] == "already_configured"
    assert dict(entry.data) == before


async def test_reconfigure_without_an_answer_keeps_the_mac(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == MAC
