"""Actions: ``set_lock_rule`` on the lock rule select."""

from __future__ import annotations

from typing import Final

import probatio as vol
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.helpers.typing import VolDictType
from unifi_access_intercom import LockRuleType

from .const import DOMAIN

ATTR_RULE: Final = "rule"
ATTR_INTERVAL: Final = "interval"
SETTABLE_RULES: Final = [
    LockRuleType.KEEP_UNLOCK.value,
    LockRuleType.KEEP_LOCK.value,
    LockRuleType.CUSTOM.value,
    LockRuleType.RESET.value,
    LockRuleType.LOCK_EARLY.value,
]


SET_LOCK_RULE_SCHEMA: VolDictType = {
    vol.Required(ATTR_RULE): vol.All(vol.In(SETTABLE_RULES), LockRuleType),
    vol.Optional(ATTR_INTERVAL): vol.All(cv.positive_int, vol.Range(min=1, max=1440)),
}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions once, at integration setup."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        "set_lock_rule",
        entity_domain=SELECT_DOMAIN,
        schema=SET_LOCK_RULE_SCHEMA,
        func="async_set_lock_rule",
    )
