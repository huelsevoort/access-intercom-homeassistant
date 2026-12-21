"""The UniFi Access Intercom integration."""

from __future__ import annotations

from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from unifi_access_intercom import UnifiAccessClient

from .const import CONF_VERIFY_SSL
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .entity import async_register_devices

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CAMERA,
    Platform.IMAGE,
    Platform.LOCK,
]


async def async_setup_entry(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> bool:
    """Connect to the controller and set up the Access chain devices."""
    verify_ssl: bool = entry.data[CONF_VERIFY_SSL]
    client = UnifiAccessClient(
        async_get_clientsession(hass, verify_ssl=verify_ssl),
        entry.data[CONF_HOST],
        entry.data[CONF_API_TOKEN],
        port=entry.data[CONF_PORT],
        verify_ssl=verify_ssl,
    )
    coordinator = UnifiAccessIntercomCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    async_register_devices(hass, entry, coordinator.data)
    entry.async_create_background_task(
        hass, coordinator.async_run_event_stream(), "unifi_access_intercom events"
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> bool:
    """Unload the platforms."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
