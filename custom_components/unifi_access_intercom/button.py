"""Start over with what the night picture learned about the camera's view."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Topology

from .const import CONF_NIGHT_PICTURE
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .entity import (
    UnifiAccessIntercomEntity,
    async_add_tracked_entities,
    site_intercom,
)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the button to the site's Intercom while the night picture is on."""
    if not entry.options.get(CONF_NIGHT_PICTURE, False):
        return
    coordinator = entry.runtime_data

    def build(_: Topology) -> list[RelearnButton]:
        intercom = site_intercom(coordinator)
        return [RelearnButton(coordinator, intercom.id)] if intercom else []

    async_add_tracked_entities(entry, async_add_entities, build)


class RelearnButton(UnifiAccessIntercomEntity, ButtonEntity):
    """Forget the learned view, for example after the Intercom was moved."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "relearn_view"

    def __init__(
        self, coordinator: UnifiAccessIntercomCoordinator, intercom_id: str
    ) -> None:
        """One per site."""
        self.key = "relearn_view"
        super().__init__(coordinator, intercom_id)

    async def async_press(self) -> None:
        """Forget it; learning goes on by itself."""
        homekit = self.coordinator.homekit
        if homekit is not None and homekit.day_detail is not None:
            await homekit.day_detail.async_forget()
