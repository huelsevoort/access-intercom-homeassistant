"""The Intercom's camera, from the RTSPS URL the owner entered."""

from __future__ import annotations

from typing import override

from homeassistant.components.camera import DOMAIN as CAMERA_DOMAIN
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.stream import CONF_VERIFY_SSL as STREAM_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Device, Topology

from .const import CONF_RTSPS_URL, DOMAIN
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .entity import (
    UnifiAccessIntercomEntity,
    async_add_tracked_entities,
    site_intercom,
)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the camera when the owner gave a stream URL.

    One URL per entry, so it belongs to the site's Intercom (the lowest id,
    whatever order the API lists them in). Once the URL is removed, the camera
    goes too instead of lingering as unavailable.
    """
    coordinator = entry.runtime_data
    url: str | None = entry.data.get(CONF_RTSPS_URL)
    if url:

        def build(_: Topology) -> list[IntercomCamera]:
            intercom = site_intercom(coordinator)
            return [IntercomCamera(coordinator, intercom, url)] if intercom else []

        async_add_tracked_entities(entry, async_add_entities, build)
        return
    registry = er.async_get(hass)
    for intercom in coordinator.data.intercoms:
        unique_id = f"{intercom.id}_{IntercomCamera.key}"
        if entity_id := registry.async_get_entity_id(CAMERA_DOMAIN, DOMAIN, unique_id):
            registry.async_remove(entity_id)


class IntercomCamera(UnifiAccessIntercomEntity, Camera):
    """Live view of the Intercom; snapshots are frames from the stream."""

    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM
    key = "camera"

    def __init__(
        self, coordinator: UnifiAccessIntercomCoordinator, intercom: Device, url: str
    ) -> None:
        """Stream the URL; Protect's certificate only names unifi.local."""
        super().__init__(coordinator, intercom)
        Camera.__init__(self)
        self._url = url
        self.stream_options[STREAM_VERIFY_SSL] = False

    @property
    @override
    def use_stream_for_stills(self) -> bool:
        """Take snapshots from the stream; Access has no live still."""
        return True

    @override
    async def stream_source(self) -> str:
        """Return the RTSPS URL."""
        return self._url
