"""The Intercom's camera, from the RTSPS URL the owner entered."""

from __future__ import annotations

import logging
from typing import override

from homeassistant.components.camera import DOMAIN as CAMERA_DOMAIN
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.helper import async_get_stream_image
from homeassistant.components.stream import CONF_VERIFY_SSL as STREAM_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Device, Topology

from .const import CONF_PREVIEW_CROP_CAMERA, CONF_RTSPS_URL, DOMAIN
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .crop import entry_crop
from .entity import (
    UnifiAccessIntercomEntity,
    async_add_tracked_entities,
    site_intercom,
)
from .hap.camera_picture import PictureError
from .hap.crop import Crop, crop_jpeg

_LOGGER = logging.getLogger(__name__)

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
        crop = (
            entry_crop(entry)
            if entry.options.get(CONF_PREVIEW_CROP_CAMERA, True)
            else None
        )

        def build(_: Topology) -> list[IntercomCamera]:
            intercom = site_intercom(coordinator)
            return (
                [IntercomCamera(coordinator, intercom, url, crop)] if intercom else []
            )

        async_add_tracked_entities(entry, async_add_entities, build)
        return
    registry = er.async_get(hass)
    for intercom in coordinator.data.intercoms:
        unique_id = f"{intercom.id}_{IntercomCamera.key}"
        if entity_id := registry.async_get_entity_id(CAMERA_DOMAIN, DOMAIN, unique_id):
            registry.async_remove(entity_id)


class IntercomCamera(UnifiAccessIntercomEntity, Camera):
    """Live view and still pictures of the Intercom."""

    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM
    key = "camera"

    def __init__(
        self,
        coordinator: UnifiAccessIntercomCoordinator,
        intercom: Device,
        url: str,
        crop: Crop | None = None,
    ) -> None:
        """Stream the URL; Protect's certificate only names unifi.local."""
        super().__init__(coordinator, intercom)
        Camera.__init__(self)
        self._url = url
        self._crop = crop
        self.stream_options[STREAM_VERIFY_SSL] = False

    @override
    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the picture or the chosen part of it; HA scales it.

        The stream is only started for it if there is no other source.
        """
        homekit = self.coordinator.homekit
        if homekit is not None and homekit.pictures is not None:
            try:
                return await homekit.pictures.plain(self._crop)
            except PictureError as err:
                _LOGGER.debug("Home Assistant gets a picture of the stream: %s", err)
        image = await async_get_stream_image(self)
        if image is None or self._crop is None:
            return image
        return await self.hass.async_add_executor_job(crop_jpeg, image, self._crop)

    @override
    async def stream_source(self) -> str:
        """Return the RTSPS URL."""
        return self._url
