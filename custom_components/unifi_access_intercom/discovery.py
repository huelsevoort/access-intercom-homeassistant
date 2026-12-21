"""Find UniFi consoles that run Access, on the network and at given addresses."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from unifi_access_intercom import (
    UnifiAccessApiError,
    UnifiAccessClient,
    UnifiAccessError,
)
from unifi_discovery import AIOUnifiScanner

from .const import DEFAULT_PORT

_LOGGER = logging.getLogger(__name__)

# Shorter broadcast scans miss consoles and bypass the library's result cache.
SCAN_TIMEOUT = 10
PROBE_TIMEOUT = 5
_ROUTES = Path("/proc/net/route")
_ROUTE_COLUMNS = 4
_FLAG_GATEWAY = 0x2
_MAC_DIGITS = 12


@dataclass(frozen=True, slots=True)
class Console:
    """A UniFi console, as it describes itself without a login."""

    host: str
    mac: str | None = None
    name: str | None = None

    @property
    def unique_id(self) -> str:
        """The MAC, which survives a new address; the host if it is unknown."""
        return self.mac or self.host

    @property
    def label(self) -> str:
        """The name to show in the flow."""
        return self.name or "UniFi"


def default_gateway() -> str | None:
    """Read the IPv4 default gateway from Linux's routing table."""
    try:
        lines = _ROUTES.read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        columns = line.split()
        if len(columns) < _ROUTE_COLUMNS:
            continue
        _, destination, gateway, flags = columns[:_ROUTE_COLUMNS]
        if int(destination, 16) == 0 and int(flags, 16) & _FLAG_GATEWAY:
            return str(IPv4Address(bytes.fromhex(gateway)[::-1]))
    return None


async def async_has_access(
    hass: HomeAssistant, host: str, port: int = DEFAULT_PORT
) -> bool:
    """Tell whether the Access developer API answers, without a token.

    It refuses the request, and that refusal is what tells Access apart from a
    console that runs only other applications.
    """
    client = UnifiAccessClient(
        async_get_clientsession(hass, verify_ssl=False),
        host,
        "",
        port=port,
        verify_ssl=False,
    )
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            await client.request("GET", "/devices")
    except UnifiAccessApiError:
        return True
    except UnifiAccessError, TimeoutError:
        return False
    return True


async def async_identify(hass: HomeAssistant, host: str) -> Console:
    """Ask UniFi OS for the console's name and MAC; both may stay unknown."""
    session = async_get_clientsession(hass, verify_ssl=False)
    try:
        async with (
            asyncio.timeout(PROBE_TIMEOUT),
            session.get(f"https://{host}/api/system") as response,
        ):
            system: Any = await response.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("No system information from %s: %s", host, err)
        return Console(host)
    if not isinstance(system, dict):
        return Console(host)
    mac = str(system.get("mac") or "").replace(":", "")
    return Console(
        host,
        mac=format_mac(mac) if len(mac) == _MAC_DIGITS else None,
        name=str(system.get("name") or "") or None,
    )


async def async_console_at(hass: HomeAssistant, host: str) -> Console | None:
    """Return the console at an address if it runs Access."""
    if not await async_has_access(hass, host):
        return None
    return await async_identify(hass, host)


async def _async_consoles_at(
    hass: HomeAssistant, hosts: Iterable[str]
) -> list[Console]:
    """Check addresses in parallel; a console with several counts once."""
    found = await asyncio.gather(*(async_console_at(hass, host) for host in hosts))
    consoles: dict[str, Console] = {}
    for console in found:
        if console is not None:
            consoles.setdefault(console.unique_id, console)
    return list(consoles.values())


async def async_gateway_console(hass: HomeAssistant) -> Console | None:
    """Return the network's router if it is a console with Access.

    This takes no broadcast, so it is quick, and it finds a Dream Machine from
    every VLAN that it routes.
    """
    gateway = await hass.async_add_executor_job(default_gateway)
    return await async_console_at(hass, gateway) if gateway else None


async def async_scan(hass: HomeAssistant) -> list[Console]:
    """Broadcast for consoles in Home Assistant's own networks."""
    try:
        devices = await AIOUnifiScanner().async_scan(timeout=SCAN_TIMEOUT)
    except Exception:  # A failed search must not block manual setup.
        _LOGGER.exception("Could not search the network for UniFi consoles")
        return []
    return await _async_consoles_at(hass, (device.source_ip for device in devices))
