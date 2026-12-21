"""The UniFi Access Intercom integration."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from homeassistant.const import (
    CONF_API_TOKEN,
    CONF_HOST,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.typing import ConfigType
from unifi_access_intercom import UnifiAccessClient

from .const import CONF_VERIFY_SSL, DOMAIN
from .coordinator import (
    MAINTENANCE_INTERVAL,
    UnifiAccessIntercomConfigEntry,
    UnifiAccessIntercomCoordinator,
    call_targets_signal,
)
from .crop import async_register_crop_views
from .day_detail import scene_file
from .entity import (
    StaleDevices,
    async_known_call_targets,
    async_register_devices,
    async_sync_call_target_devices,
    topology_item_ids,
)
from .fallback import RingFallback
from .homekit import HomeKitDoorbells, async_register_qr_view
from .overlay import async_register_overlay_views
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
    async_register_crop_views(hass)
    async_register_overlay_views(hass)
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
    entry.async_on_unload(coordinator.async_cancel_grace)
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
    coordinator.async_remember_call_targets(async_known_call_targets(hass, entry))
    ring_webhook = RingWebhook(hass, entry, coordinator)
    fallback = RingFallback(hass, entry, coordinator)
    coordinator.webhook = ring_webhook
    coordinator.fallback = fallback
    entry.async_on_unload(ring_webhook.async_stop)
    entry.async_on_unload(fallback.async_stop)
    await asyncio.gather(coordinator.async_backfill(), ring_webhook.async_start())
    # Until a delivery proves the webhook works, the log covers Rings.
    fallback.async_start()
    entry.async_create_background_task(
        hass, coordinator.async_run_event_stream(), "unifi_access_intercom events"
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass,
            coordinator.async_maintain,
            MAINTENANCE_INTERVAL,
            name="unifi_access_intercom maintenance",
            cancel_on_shutdown=True,
        )
    )
    homekit = HomeKitDoorbells(hass, entry, coordinator)
    coordinator.homekit = homekit
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _async_start_homekit(hass, entry, homekit)
    started_with = _homekit_config(entry)

    async def reload_on_change(
        hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
    ) -> None:
        """Options or HomeKit doorbells changed: start over."""
        if _homekit_config(entry) != started_with:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(reload_on_change))
    return True


async def _async_start_homekit(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    homekit: HomeKitDoorbells,
) -> None:
    """Start the HomeKit doorbells; Rings and entities work without them."""

    async def stop(_event: Event) -> None:
        """Say goodbye to Home and end every ffmpeg before HA exits."""
        await homekit.async_stop()

    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, stop))
    try:
        await homekit.async_start()
    except Exception:
        _LOGGER.exception(
            "The HomeKit doorbells could not start; the rest of the integration "
            "is not affected"
        )
        entry.runtime_data.journal.add("homekit", "could not start")
        await homekit.async_stop()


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
    ids = {i for d, i in device.identifiers if d == DOMAIN}
    if any(coordinator.async_forget_call_target(i) for i in ids):
        return True
    current = topology_item_ids(coordinator.data) | coordinator.call_targets.keys()
    return not ids & current
