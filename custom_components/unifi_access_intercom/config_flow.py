"""Config flow: connect to a controller with an Access API token."""

from __future__ import annotations

import logging
from typing import Any

import probatio
from homeassistant.components.stream import (
    CONF_VERIFY_SSL as STREAM_VERIFY_SSL,
)
from homeassistant.components.stream import (
    StreamClientError,
    StreamOpenClientError,
    async_check_stream_client_error,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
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
from yarl import URL

from .const import (
    CONF_RTSPS_URL,
    CONF_VERIFY_SSL,
    DEFAULT_PORT,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
)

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

# Optional: an empty form skips the camera.
STEP_CAMERA_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_RTSPS_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)

_STREAM_SCHEMES = frozenset({"rtsps", "rtsp"})
_STREAM_ERRORS = {
    StreamClientError.Unauthorized: "stream_unauthorized",
    StreamClientError.Forbidden: "stream_unauthorized",
    StreamClientError.NotFound: "stream_not_found",
}


class InvalidStreamError(Exception):
    """The RTSPS URL is malformed or the stream does not open."""

    def __init__(self, error: str) -> None:
        """Carry the translation key of the form error."""
        super().__init__(error)
        self.error = error


def normalize_stream_url(raw: str) -> str:
    """Turn what the owner pasted into a URL HA's stream can open.

    Protect's copy button adds ``?enableSrtp``. FFmpeg 9.1 opens the stream
    either way (checked live), so it is dropped only to store one canonical
    URL. Scrypted / Homebridge write RTSPS without SRTP as ``rtspx://``.
    Plain ``rtsp://`` (port 7447) is accepted but never proposed.
    """
    try:
        url = URL(raw.strip())
    except ValueError as err:
        error = "invalid_stream_url"
        raise InvalidStreamError(error) from err
    if url.scheme == "rtspx":
        url = url.with_scheme("rtsps")
    if url.scheme not in _STREAM_SCHEMES or not url.host:
        error = "invalid_stream_url"
        raise InvalidStreamError(error)
    if "enableSrtp" in url.query:
        url = url.without_query_params("enableSrtp")
    return str(url)


async def async_validate_stream(hass: HomeAssistant, raw: str) -> str:
    """Open the stream once, TLS unverified, and return the URL to store."""
    url = normalize_stream_url(raw)
    try:
        # HA annotates the options as str values, yet validates verify_ssl as bool.
        await async_check_stream_client_error(
            hass,
            url,
            {STREAM_VERIFY_SSL: False},  # type: ignore[dict-item]
        )
    except StreamOpenClientError as err:
        error = _STREAM_ERRORS.get(err.error_code, "stream_failed")
        raise InvalidStreamError(error) from err
    except HomeAssistantError as err:
        error = "stream_failed"
        raise InvalidStreamError(error) from err
    return url


class UnifiAccessIntercomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one config entry per Access controller."""

    VERSION = 1

    def __init__(self) -> None:
        """Hold the connection data until the camera step finishes."""
        self._data: dict[str, Any] = {}
        self._title = ""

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
                    self._data = {**user_input, CONF_HOST: host}
                    self._title = title
                    return await self.async_step_camera()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, user_input
            ),
            errors=errors,
            description_placeholders=placeholders or None,
        )

    async def async_step_camera(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optionally take the Intercom's RTSPS URL from Protect."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                camera = await self._camera_data(user_input)
            except InvalidStreamError as err:
                errors[CONF_RTSPS_URL] = err.error
            else:
                return self.async_create_entry(
                    title=self._title, data={**self._data, **camera}
                )
        return self.async_show_form(
            step_id="camera",
            data_schema=self.add_suggested_values_to_schema(
                STEP_CAMERA_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the RTSPS URL; host, port and TLS follow with #34."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                camera = await self._camera_data(user_input)
            except InvalidStreamError as err:
                errors[CONF_RTSPS_URL] = err.error
            else:
                data = {k: v for k, v in entry.data.items() if k != CONF_RTSPS_URL}
                return self.async_update_reload_and_abort(
                    entry, data={**data, **camera}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_CAMERA_SCHEMA,
                user_input if user_input is not None else entry.data,
            ),
            errors=errors,
        )

    async def _camera_data(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Validate the entered URL; an empty field means no camera."""
        if not (raw := (user_input.get(CONF_RTSPS_URL) or "").strip()):
            return {}
        return {CONF_RTSPS_URL: await async_validate_stream(self.hass, raw)}
