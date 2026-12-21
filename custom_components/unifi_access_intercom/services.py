"""Actions: ``set_lock_rule`` on the lock rule select, and visitors.

Visitor PINs and QR codes are secrets for a guest: they go back only as the
action's response and are never logged.
"""

from __future__ import annotations

import base64
import logging
from typing import TYPE_CHECKING, Final

import probatio as vol
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import service
from homeassistant.helpers.typing import VolDictType
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonValueType
from unifi_access_intercom import AccessMethods, LockRuleType, UnifiAccessError

from .const import DOMAIN

if TYPE_CHECKING:
    from datetime import datetime

    from .coordinator import UnifiAccessIntercomCoordinator

_LOGGER = logging.getLogger(__package__)

ATTR_DOOR: Final = "door"
ATTR_FIRST_NAME: Final = "first_name"
ATTR_LAST_NAME: Final = "last_name"
ATTR_START: Final = "start"
ATTR_END: Final = "end"
ATTR_PIN: Final = "pin"
ATTR_QR_CODE: Final = "qr_code"
ATTR_VISITOR_ID: Final = "visitor_id"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"

ATTR_RULE: Final = "rule"
ATTR_INTERVAL: Final = "interval"
SETTABLE_RULES: Final = [
    LockRuleType.KEEP_UNLOCK.value,
    LockRuleType.KEEP_LOCK.value,
    LockRuleType.CUSTOM.value,
    LockRuleType.RESET.value,
    LockRuleType.LOCK_EARLY.value,
    LockRuleType.LOCK_NOW.value,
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
    hass.services.async_register(
        DOMAIN,
        "create_visitor",
        _async_create_visitor,
        schema=CREATE_VISITOR_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    for name in ("cancel_visitor", "delete_visitor"):
        hass.services.async_register(
            DOMAIN, name, _async_remove_visitor, schema=VISITOR_SCHEMA
        )


CREATE_VISITOR_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DOOR): cv.string,
        vol.Required(ATTR_FIRST_NAME): vol.All(cv.string, vol.Length(min=1)),
        vol.Required(ATTR_LAST_NAME): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional(ATTR_START): cv.datetime,
        vol.Required(ATTR_END): cv.datetime,
        vol.Optional(ATTR_PIN, default=True): cv.boolean,
        vol.Optional(ATTR_QR_CODE, default=False): cv.boolean,
    }
)
VISITOR_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_VISITOR_ID): cv.string,
    }
)


def _coordinator(hass: HomeAssistant, entry_id: str) -> UnifiAccessIntercomCoordinator:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_not_found"
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_not_loaded"
        )
    coordinator: UnifiAccessIntercomCoordinator = entry.runtime_data
    return coordinator


def _door(
    hass: HomeAssistant, device_id: str
) -> tuple[UnifiAccessIntercomCoordinator, str, str]:
    """Resolve a Door device to its coordinator, Door id and Intercom id."""
    device = dr.async_get(hass).async_get(device_id)
    ids = [i for d, i in device.identifiers if d == DOMAIN] if device else []
    for entry_id in device.config_entries if device else ():
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            continue
        coordinator = _coordinator(hass, entry_id)
        topology = coordinator.data
        for door in topology.doors:
            if door.id in ids and (intercom := topology.intercom_of(door)):
                return coordinator, door.id, intercom.id
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="door_not_found"
    )


async def _methods(
    coordinator: UnifiAccessIntercomCoordinator, intercom_id: str
) -> AccessMethods:
    """Read the Intercom's access methods fresh; fall back to what is known."""
    try:
        methods = await coordinator.client.get_access_methods(intercom_id)
    except UnifiAccessError as err:
        _LOGGER.debug("Could not read access methods: %s", err)
        return coordinator.access_methods.get(intercom_id, AccessMethods())
    coordinator.access_methods[intercom_id] = methods
    return methods


async def _async_create_visitor(call: ServiceCall) -> ServiceResponse:
    """Create a visitor for a Door with a PIN and/or QR code.

    Checks first that the Intercom accepts the method; if it does not, or
    any step fails, nothing is left on the controller.
    """
    data = call.data
    coordinator, door_id, intercom_id = _door(call.hass, data[ATTR_DOOR])
    start: datetime = dt_util.as_utc(data.get(ATTR_START) or dt_util.utcnow())
    end: datetime = dt_util.as_utc(data[ATTR_END])
    if end <= start:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="visitor_window"
        )
    want_pin, want_qr = data[ATTR_PIN], data[ATTR_QR_CODE]
    if not want_pin and not want_qr:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="visitor_no_credential"
        )
    methods = await _methods(coordinator, intercom_id)
    for wanted, enabled, key in (
        (want_pin, methods.pin, "pin_disabled"),
        (want_qr, methods.qr, "qr_disabled"),
    ):
        if wanted and enabled is False:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=key)
    client = coordinator.client
    try:
        visitor = await client.create_visitor(
            data[ATTR_FIRST_NAME],
            data[ATTR_LAST_NAME],
            start=start,
            end=end,
            door_ids=[door_id],
        )
    except UnifiAccessError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="visitor_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    response: dict[str, JsonValueType] = {
        ATTR_VISITOR_ID: visitor.id,
        ATTR_PIN: None,
        ATTR_QR_CODE: None,
    }
    try:
        if want_pin:
            pin = await client.generate_pin()
            await client.assign_pin(visitor.id, pin)
            response[ATTR_PIN] = pin
        if want_qr:
            await client.assign_qr(visitor.id)
            image = await client.download_qr(visitor.id)
            response[ATTR_QR_CODE] = base64.b64encode(image).decode()
    except UnifiAccessError as err:
        try:
            await client.delete_visitor(visitor.id)
        except UnifiAccessError as cleanup:
            _LOGGER.warning("Could not remove the half-created visitor: %s", cleanup)
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="visitor_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    return response


async def _async_remove_visitor(call: ServiceCall) -> None:
    """Cancel (keep the record) or delete a visitor."""
    coordinator = _coordinator(call.hass, call.data[ATTR_CONFIG_ENTRY_ID])
    remove = (
        coordinator.client.delete_visitor
        if call.service == "delete_visitor"
        else coordinator.client.cancel_visitor
    )
    try:
        await remove(call.data[ATTR_VISITOR_ID])
    except UnifiAccessError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="visitor_failed",
            translation_placeholders={"error": str(err)},
        ) from err
