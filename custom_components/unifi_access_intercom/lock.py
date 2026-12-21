"""The Door's lock: unlock from HA, state pushed by the controller."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import UnifiAccessError

from .const import DOMAIN
from .coordinator import UnifiAccessIntercomConfigEntry
from .entity import (
    UnifiAccessIntercomEntity,
    access_chain_doors,
    async_add_tracked_entities,
)

PARALLEL_UPDATES = 1

# Shown as who unlocked the Door in the Access system log.
ACTOR_ID: Final = "home_assistant"
ACTOR_NAME: Final = "Home Assistant"


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a lock per Door an Intercom releases."""
    coordinator = entry.runtime_data
    async_add_tracked_entities(
        entry,
        async_add_entities,
        lambda topology: [
            DoorLock(coordinator, d) for d in access_chain_doors(topology)
        ],
    )


class DoorLock(UnifiAccessIntercomEntity, LockEntity):
    """Unlock the Door once; the controller locks it again by itself.

    Locking is a lock rule ("lock now"), not this entity's job.
    """

    _attr_name = None
    key = "lock"

    @property
    def is_locked(self) -> bool | None:
        """Return the lock relay state from the latest Topology."""
        door = next(
            (d for d in self.coordinator.data.doors if d.id == self._item_id), None
        )
        return door.is_locked if door else None

    async def async_unlock(self, **kwargs: Any) -> None:  # noqa: ANN401, ARG002
        """Unlock the Door, named "Home Assistant" in the Access log."""
        try:
            await self.coordinator.client.unlock_door(
                self._item_id, actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        except UnifiAccessError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unlock_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_lock(self, **kwargs: Any) -> None:  # noqa: ANN401, ARG002
        """Refuse: the controller relocks by itself."""
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="lock_not_supported"
        )
