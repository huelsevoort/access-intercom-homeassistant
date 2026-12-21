"""The UniFi Access Intercom integration."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.typing import ConfigType
from unifi_access_intercom import UnifiAccessClient

from .const import CONF_VERIFY_SSL, DOMAIN
from .coordinator import (
    UnifiAccessIntercomConfigEntry,
    UnifiAccessIntercomCoordinator,
    call_targets_signal,
)
from .day_detail import scene_file
from .entity import (
    StaleDevices,
    async_register_devices,
    async_sync_call_target_devices,
    topology_item_ids,
)
from .fallback import RingFallback
from .homekit import HomeKitDoorbells, async_register_qr_view
from .services import async_setup_services
from .webhook import RingWebhook

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.LOCK,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:  # noqa: ARG001
    """Register the actions."""
    async_setup_services(hass)
    async_register_qr_view(hass)
    return True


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
    await coordinator.async_backfill_firmware()
    async_register_devices(hass, entry, coordinator.data)

    stale = StaleDevices(hass, entry)

    @callback
    def sync_devices() -> None:
        """Follow the controller: add new devices, drop vanished ones."""
        if coordinator.last_update_success:
            async_register_devices(hass, entry, coordinator.data)
            stale.async_check(coordinator.data)

    # Added before the platforms' listeners, so devices exist first.
    entry.async_on_unload(coordinator.async_add_listener(sync_devices))
    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            call_targets_signal(entry),
            callback(lambda: async_sync_call_target_devices(hass, entry)),
        )
    )
    await coordinator.async_backfill_call_target_names()
    ring_webhook = RingWebhook(hass, entry, coordinator)
    fallback = RingFallback(hass, entry, coordinator)
    coordinator.webhook = ring_webhook
    coordinator.fallback = fallback
    entry.async_on_unload(ring_webhook.async_stop)
    entry.async_on_unload(fallback.async_stop)
    if not await ring_webhook.async_start():
        _LOGGER.warning(
            "Could not register the Ring webhook on the controller, "
            "Rings come from the system log a few seconds late: %s",
            ring_webhook.error,
        )
    # Until the first delivery proves the webhook works, the log covers Rings.
    fallback.async_start(ring_webhook.error)
    entry.async_create_background_task(
        hass, coordinator.async_run_event_stream(), "unifi_access_intercom events"
    )
    homekit = HomeKitDoorbells(hass, entry, coordinator)
    coordinator.homekit = homekit
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await homekit.async_start()
    started_with = _homekit_config(entry)

    async def reload_on_change(
        hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
    ) -> None:
        """Options or HomeKit doorbells changed: start over."""
        if _homekit_config(entry) != started_with:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(reload_on_change))
    return True


def _homekit_config(entry: UnifiAccessIntercomConfigEntry) -> object:
    """Return what the HomeKit doorbells were started with: options and subentries."""
    return (
        dict(entry.options),
        {sid: (s.title, dict(s.data)) for sid, s in entry.subentries.items()},
    )


async def async_unload_entry(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> bool:
    """Stop the HomeKit doorbells, then unload the platforms."""
    if (homekit := entry.runtime_data.homekit) is not None:
        await homekit.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> None:
    """Delete the HomeKit doorbells' state (pairings and keys)."""
    await hass.async_add_executor_job(_remove_homekit_state, hass, entry.entry_id)


def _remove_homekit_state(hass: HomeAssistant, entry_id: str) -> None:
    storage = Path(hass.config.path(STORAGE_DIR))
    for path in storage.glob(f"{DOMAIN}.{entry_id}.homekit.*.state"):
        path.unlink(missing_ok=True)
    scene_file(hass, entry_id).unlink(missing_ok=True)


async def async_remove_config_entry_device(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
    device: dr.DeviceEntry,
) -> bool:
    """Let the owner delete a device only once the controller dropped it."""
    coordinator = entry.runtime_data
    current = topology_item_ids(coordinator.data) | coordinator.call_targets.keys()
    return not any(d == DOMAIN and i in current for d, i in device.identifiers)
