"""Config flow: connect to a controller with an Access API token."""

from __future__ import annotations

import logging
from collections.abc import Mapping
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
    Topology,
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

STEP_REAUTH_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_API_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


def reconfigure_schema(data: Mapping[str, Any]) -> probatio.Schema:
    """Build the reconfigure form with the entry's connection as defaults."""
    return probatio.Schema(
        {
            probatio.Required(CONF_HOST, default=data[CONF_HOST]): TextSelector(),
            probatio.Required(CONF_PORT, default=data[CONF_PORT]): probatio.All(
                NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
                ),
                probatio.Coerce(int),
            ),
            probatio.Required(CONF_VERIFY_SSL, default=data[CONF_VERIFY_SSL]): bool,
            probatio.Optional(CONF_RTSPS_URL): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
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

    async def _async_test(
        self, host: str, port: int, token: str, *, verify_ssl: bool
    ) -> tuple[Topology | None, dict[str, str], dict[str, str]]:
        """Read the Topology and probe permissions; return it or form errors."""
        client = UnifiAccessClient(
            async_get_clientsession(self.hass, verify_ssl=verify_ssl),
            host,
            token,
            port=port,
            verify_ssl=verify_ssl,
        )
        try:
            topology = await client.get_topology()
            missing = await client.missing_permissions()
        except UnifiAccessAuthenticationError:
            return None, {"base": "invalid_auth"}, {}
        except UnifiAccessPermissionError:
            missing_all = {"missing": "devices, locations"}
            return None, {"base": "missing_permission"}, missing_all
        except UnifiAccessError:
            return None, {"base": "cannot_connect"}, {}
        except Exception:
            _LOGGER.exception("Unexpected error while connecting")
            return None, {"base": "unknown"}, {}
        if missing:
            return (
                None,
                {"base": "missing_permission"},
                {"missing": ", ".join(sorted(missing))},
            )
        return topology, {}, {}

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
            topology, errors, placeholders = await self._async_test(
                host,
                user_input[CONF_PORT],
                user_input[CONF_API_TOKEN],
                verify_ssl=user_input[CONF_VERIFY_SSL],
            )
            if topology is not None:
                self._title = (
                    topology.intercoms[0].display_name if topology.intercoms else host
                )
                self._data = {**user_input, CONF_HOST: host}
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

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, Any],  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Start reauth: the controller rejected the token."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new token and test it against the same controller."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {CONF_HOST: entry.data[CONF_HOST]}
        if user_input is not None:
            topology, errors, extra = await self._async_test(
                entry.data[CONF_HOST],
                entry.data[CONF_PORT],
                user_input[CONF_API_TOKEN],
                verify_ssl=entry.data[CONF_VERIFY_SSL],
            )
            placeholders.update(extra)
            if topology is not None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_API_TOKEN: user_input[CONF_API_TOKEN]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_SCHEMA,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change host, port, TLS verification and the RTSPS URL.

        Devices and entities are keyed on Access ids, not the host, so a new
        address keeps them all.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip().lower()
            if host != entry.unique_id:
                await self.async_set_unique_id(host)
                self._abort_if_unique_id_configured()
            topology, errors, placeholders = await self._async_test(
                host,
                user_input[CONF_PORT],
                entry.data[CONF_API_TOKEN],
                verify_ssl=user_input[CONF_VERIFY_SSL],
            )
            if topology is not None:
                try:
                    camera = await self._camera_data(user_input)
                except InvalidStreamError as err:
                    errors[CONF_RTSPS_URL] = err.error
                else:
                    data = {k: v for k, v in entry.data.items() if k != CONF_RTSPS_URL}
                    return self.async_update_reload_and_abort(
                        entry,
                        unique_id=host,
                        data={
                            **data,
                            CONF_HOST: host,
                            CONF_PORT: user_input[CONF_PORT],
                            CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
                            **camera,
                        },
                    )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                reconfigure_schema(entry.data),
                user_input if user_input is not None else entry.data,
            ),
            errors=errors,
            description_placeholders=placeholders or None,
        )

    async def _camera_data(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Validate the entered URL; an empty field means no camera."""
        if not (raw := (user_input.get(CONF_RTSPS_URL) or "").strip()):
            return {}
        return {CONF_RTSPS_URL: await async_validate_stream(self.hass, raw)}
