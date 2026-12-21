"""Site-wide evacuation and lockdown, on the Intercom device (ADR 0002)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Topology, UnifiAccessError

from .const import DOMAIN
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
    """Add both switches to the site's Intercom (they act on the whole site)."""
    coordinator = entry.runtime_data

    def build(_: Topology) -> list[EmergencySwitch]:
        intercom = site_intercom(coordinator)
        if intercom is None:
            return []
        return [
            EmergencySwitch(coordinator, intercom.id, mode)
            for mode in ("evacuation", "lockdown")
        ]

    async_add_tracked_entities(entry, async_add_entities, build)


class EmergencySwitch(UnifiAccessIntercomEntity, SwitchEntity):
    """Evacuation unlocks every Door of the site, lockdown locks them all."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: UnifiAccessIntercomCoordinator, intercom_id: str, mode: str
    ) -> None:
        """Key the switch on its mode."""
        self.key = mode
        self._mode = mode
        self._attr_translation_key = mode
        super().__init__(coordinator, intercom_id)

    @property
    def available(self) -> bool:
        """Unavailable until the status could be read."""
        return super().available and self.coordinator.emergency is not None

    @property
    def is_on(self) -> bool | None:
        """Return the mode from the latest known status."""
        status = self.coordinator.emergency
        return None if status is None else bool(getattr(status, self._mode))

    async def async_turn_on(self, **kwargs: Any) -> None:  # noqa: ANN401, ARG002
        """Turn the mode on for the whole site."""
        await self._async_set(value=True)

    async def async_turn_off(self, **kwargs: Any) -> None:  # noqa: ANN401, ARG002
        """Turn the mode off for the whole site."""
        await self._async_set(value=False)

    async def _async_set(self, *, value: bool) -> None:
        status = self.coordinator.emergency
        assert status is not None  # noqa: S101 - unavailable otherwise
        updated = replace(status, **{self._mode: value})
        try:
            await self.coordinator.client.set_emergency(updated)
        except UnifiAccessError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="emergency_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.coordinator.async_set_emergency(updated)
