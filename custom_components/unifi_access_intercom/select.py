"""The Door's lock rule as a select, plus the ``set_lock_rule`` action."""

from __future__ import annotations

from typing import Final

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import LockRuleType, UnifiAccessError

from .const import DOMAIN
from .coordinator import UnifiAccessIntercomConfigEntry
from .entity import (
    UnifiAccessIntercomEntity,
    access_chain_doors,
    async_add_tracked_entities,
)

PARALLEL_UPDATES = 1

# Options shown; "custom" only while a custom rule is active, since picking
# it needs an interval (use the action for that).
SCHEDULE: Final = "schedule"
LOCK_NOW: Final = "lock_now"
CUSTOM: Final = "custom"
BASE_OPTIONS: Final = [SCHEDULE, "keep_unlock", "keep_lock", LOCK_NOW]
_RULE_BY_OPTION: Final = {
    SCHEDULE: LockRuleType.RESET,
    "keep_unlock": LockRuleType.KEEP_UNLOCK,
    "keep_lock": LockRuleType.KEEP_LOCK,
    LOCK_NOW: LockRuleType.LOCK_EARLY,
}


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a lock rule select per Door an Intercom releases."""
    coordinator = entry.runtime_data
    async_add_tracked_entities(
        entry,
        async_add_entities,
        lambda topology: [
            LockRuleSelect(coordinator, d) for d in access_chain_doors(topology)
        ],
    )


class LockRuleSelect(UnifiAccessIntercomEntity, SelectEntity):
    """Hold the Door open or locked, or return it to its schedule."""

    _attr_translation_key = "lock_rule"
    key = "lock_rule"

    @property
    def available(self) -> bool:
        """Unavailable until the lock rule could be read."""
        return super().available and self._item_id in self.coordinator.lock_rules

    @property
    def current_option(self) -> str | None:
        """Map the rule: no temporary rule (or ``schedule``) means schedule."""
        rule = self.coordinator.lock_rules.get(self._item_id)
        if rule is None:
            return None
        if rule.type in {LockRuleType.KEEP_LOCK, LockRuleType.KEEP_UNLOCK}:
            return rule.type.value
        if rule.type is LockRuleType.CUSTOM:
            return CUSTOM
        return SCHEDULE

    @property
    def options(self) -> list[str]:
        """Offer ``custom`` only while it is the current rule."""
        if self.current_option == CUSTOM:
            return [*BASE_OPTIONS, CUSTOM]
        return list(BASE_OPTIONS)

    async def async_select_option(self, option: str) -> None:
        """Apply the rule; picking the active custom rule changes nothing."""
        if option == CUSTOM:
            return
        await self.async_set_lock_rule(_RULE_BY_OPTION[option])

    async def async_set_lock_rule(
        self, rule: LockRuleType, interval: int | None = None
    ) -> None:
        """Set any lock rule (the action's entry point) and read it back."""
        try:
            await self.coordinator.client.set_lock_rule(
                self._item_id, rule, interval=interval
            )
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="interval_required"
            ) from err
        except UnifiAccessError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="lock_rule_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self.coordinator.async_refresh_lock_rule(self._item_id)
