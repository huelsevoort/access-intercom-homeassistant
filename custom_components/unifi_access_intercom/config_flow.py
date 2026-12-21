"""Config flow: connect to a controller with an Access API token."""

from __future__ import annotations

import logging
from typing import Any

import probatio
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from unifi_access_intercom import (
    UnifiAccessAuthenticationError,
    UnifiAccessClient,
    UnifiAccessError,
    UnifiAccessPermissionError,
)

from .const import CONF_VERIFY_SSL, DEFAULT_PORT, DEFAULT_VERIFY_SSL, DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): TextSelector(),
        probatio.Required(CONF_PORT, default=DEFAULT_PORT): probatio.All(
            NumberSelector(
                NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
            ),
            probatio.Coerce(int),
        ),
        probatio.Required(CONF_API_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        probatio.Required(CONF_VERIFY_SSL, default=DEFAULT_VERIFY_SSL): bool,
    }
)


class UnifiAccessIntercomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one config entry per Access controller."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for host, port, token and TLS verification, then test them."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip().lower()
            # The developer API exposes no controller id, so the host is the id.
            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()
            client = UnifiAccessClient(
                async_get_clientsession(
                    self.hass, verify_ssl=user_input[CONF_VERIFY_SSL]
                ),
                host,
                user_input[CONF_API_TOKEN],
                port=user_input[CONF_PORT],
                verify_ssl=user_input[CONF_VERIFY_SSL],
            )
            try:
                topology = await client.get_topology()
                missing = await client.missing_permissions()
            except UnifiAccessAuthenticationError:
                errors["base"] = "invalid_auth"
            except UnifiAccessPermissionError:
                errors["base"] = "missing_permission"
                placeholders["missing"] = "devices, locations"
            except UnifiAccessError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error while connecting")
                errors["base"] = "unknown"
            else:
                if missing:
                    errors["base"] = "missing_permission"
                    placeholders["missing"] = ", ".join(sorted(missing))
                else:
                    title = (
                        topology.intercoms[0].display_name
                        if topology.intercoms
                        else host
                    )
                    return self.async_create_entry(
                        title=title, data={**user_input, CONF_HOST: host}
                    )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, user_input
            ),
            errors=errors,
            description_placeholders=placeholders or None,
        )
