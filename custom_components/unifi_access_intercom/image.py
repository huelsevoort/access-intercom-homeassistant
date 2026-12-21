"""The latest Door thumbnail, shown on the Intercom."""

from __future__ import annotations

from datetime import datetime
from typing import override

from homeassistant.components.image import Image, ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from unifi_access_intercom import Door, Topology, UnifiAccessError

from .const import DOMAIN
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .entity import (
    UnifiAccessIntercomEntity,
    access_chain_doors,
    async_add_tracked_entities,
)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a thumbnail per Door an Intercom releases."""
    coordinator = entry.runtime_data

    def build(topology: Topology) -> list[DoorThumbnail]:
        entities = []
        for door in access_chain_doors(topology):
            intercom = topology.intercom_of(door)
            assert intercom is not None  # noqa: S101 - filtered by access_chain_doors
            entities.append(DoorThumbnail(hass, coordinator, intercom.id, door))
        return entities

    async_add_tracked_entities(entry, async_add_entities, build)


class DoorThumbnail(UnifiAccessIntercomEntity, ImageEntity):
    """The picture Access took at the Door's last activity.

    Lives on the Intercom device (whose camera took it). It follows the
    Topology: a new ``thumbnail_path`` means a new picture.
    """

    _attr_content_type = "image/jpeg"
    _attr_translation_key = "door_thumbnail"
    key = "thumbnail"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: UnifiAccessIntercomCoordinator,
        intercom_id: str,
        door: Door,
    ) -> None:
        """Key on the Door, attach to the Intercom."""
        super().__init__(coordinator, door)
        ImageEntity.__init__(self, hass)
        self._door_id = door.id
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, intercom_id)})
        self._attr_translation_placeholders = {"door": door.name}
        self._path: str | None = None
        self._version: tuple[str | None, datetime | None] | None = None
        self._take(door)

    def _take(self, door: Door) -> None:
        """Adopt the Door's thumbnail if it is a new one.

        A new path or a newer timestamp both mean a new picture, in case the
        controller rewrites the file in place.
        """
        version = (door.thumbnail_path, door.thumbnail_updated_at)
        if version == self._version:
            return
        self._version = version
        self._path = door.thumbnail_path
        self._cached_image = None
        self._attr_image_last_updated = (
            (door.thumbnail_updated_at or dt_util.utcnow()) if self._path else None
        )

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        doors = self.coordinator.data.doors
        if door := next((d for d in doors if d.id == self._door_id), None):
            self._take(door)
        super()._handle_coordinator_update()

    @override
    async def async_image(self) -> bytes | None:
        """Download each new thumbnail once."""
        if self._cached_image is not None:
            return self._cached_image.content
        if (version := self._version) is None or (path := self._path) is None:
            return None
        try:
            content = await self.coordinator.client.get_static(path)
        except UnifiAccessError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="thumbnail_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        # A newer thumbnail may have arrived while this one downloaded.
        if version == self._version:
            self._cached_image = Image(self.content_type, content)
        return content
