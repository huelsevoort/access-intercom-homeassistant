"""Config flow: connect to a controller with an Access API token."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from ipaddress import ip_address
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
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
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
from .discovery import (
    Console,
    async_console_at,
    async_gateway_console,
    async_has_access,
    async_identify,
    async_scan,
)

_LOGGER = logging.getLogger(__name__)

STEP_DISCOVERY_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_API_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        probatio.Required(CONF_VERIFY_SSL, default=DEFAULT_VERIFY_SSL): bool,
    }
)


def user_schema(consoles: list[Console]) -> probatio.Schema:
    """Build the connection form; consoles found can be picked as the host."""
    host: SelectSelector | TextSelector = TextSelector()
    if consoles:
        host = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=c.host, label=f"{c.label} ({c.host})")
                    for c in consoles
                ],
                custom_value=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
    return probatio.Schema(
        {
            probatio.Required(CONF_HOST): host,
            probatio.Required(CONF_PORT, default=DEFAULT_PORT): probatio.All(
                NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
                ),
                probatio.Coerce(int),
            ),
            **STEP_DISCOVERY_SCHEMA.schema,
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
        self._consoles: list[Console] = []
        self._searched = False
        self._placeholders: dict[str, str] = {}
        self._search: asyncio.Task[list[Console]] | None = None
        self._discovered: Console | None = None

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

    async def _async_known_entry(self, console: Console) -> ConfigEntry | None:
        """Return the entry of this console, whichever address it uses.

        Entries from before discovery are keyed on their host. They move to the
        console's MAC here, so a later change of address can be followed.
        """
        for entry in self._async_current_entries(include_ignore=False):
            host = entry.data[CONF_HOST]
            known = host == console.host or entry.unique_id == console.unique_id
            if not known and console.mac and entry.unique_id == host:
                known = (await async_identify(self.hass, host)).mac == console.mac
            if known:
                if console.mac and entry.unique_id == host:
                    self.hass.config_entries.async_update_entry(
                        entry, unique_id=console.mac
                    )
                return entry
        return None

    async def _async_follow(self, entry: ConfigEntry, console: Console) -> None:
        """Move an entry to the console's new address.

        A console has an address in every VLAN, so the configured one is only
        replaced once Access no longer answers there. Host names stay: DNS
        follows the console by itself.
        """
        old = entry.data[CONF_HOST]
        if old == console.host or entry.data[CONF_PORT] != DEFAULT_PORT:
            return
        try:
            ip_address(old)
        except ValueError:
            return
        if await async_has_access(self.hass, old):
            return
        data = {**entry.data, CONF_HOST: console.host}
        if (stream := entry.data.get(CONF_RTSPS_URL)) and URL(stream).host == old:
            data[CONF_RTSPS_URL] = str(URL(stream).with_host(console.host))
        _LOGGER.info("UniFi Access moved from %s to %s", old, console.host)
        self.hass.config_entries.async_update_entry(entry, data=data)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)

    async def async_step_ssdp(
        self, discovery_info: SsdpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a console that announced itself over SSDP."""
        host = URL(discovery_info.ssdp_location or "").host
        if not host:
            return self.async_abort(reason="no_access")
        return await self._async_discovered(host)

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a Ubiquiti device seen on the network."""
        return await self._async_discovered(discovery_info.ip)

    async def _async_discovered(self, host: str) -> ConfigFlowResult:
        """Offer the console at or behind an address if it is new."""
        # One device triggers several flows at once; only the first goes on.
        await self.async_set_unique_id(host)
        # An access point, camera or the Intercom itself gives away the console
        # too: it is mostly their router.
        console = await async_console_at(
            self.hass, host
        ) or await async_gateway_console(self.hass)
        if console is None:
            return self.async_abort(reason="no_access")
        if entry := await self._async_known_entry(console):
            await self._async_follow(entry, console)
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(console.unique_id)
        self._abort_if_unique_id_configured()
        self._discovered = console
        self.context["title_placeholders"] = {
            "name": console.label,
            "host": console.host,
        }
        return await self.async_step_discovery_confirm()

    async def _async_connect(self, data: dict[str, Any]) -> dict[str, str]:
        """Test the connection and keep it for the camera step."""
        host = data[CONF_HOST]
        topology, errors, self._placeholders = await self._async_test(
            host,
            data[CONF_PORT],
            data[CONF_API_TOKEN],
            verify_ssl=data[CONF_VERIFY_SSL],
        )
        if topology is not None:
            self._title = (
                topology.intercoms[0].display_name if topology.intercoms else host
            )
            self._data = data
        return errors

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the token of a discovered console."""
        console = self._discovered
        assert console is not None  # noqa: S101
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._async_connect(
                {CONF_HOST: console.host, CONF_PORT: DEFAULT_PORT, **user_input}
            )
            if not errors:
                return await self.async_step_camera()
        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=self.add_suggested_values_to_schema(
                STEP_DISCOVERY_SCHEMA, user_input
            ),
            errors=errors,
            description_placeholders={
                "name": console.label,
                "host": console.host,
                **self._placeholders,
            },
        )

    async def _async_new(self, consoles: list[Console]) -> list[Console]:
        """Leave out the consoles that are set up already."""
        return [c for c in consoles if await self._async_known_entry(c) is None]

    async def async_step_search(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Show progress while the network is searched."""
        if self._search is None:
            self._search = self.hass.async_create_task(
                async_scan(self.hass), eager_start=False
            )
        if not self._search.done():
            return self.async_show_progress(
                step_id="search",
                progress_action="search",
                progress_task=self._search,
            )
        self._consoles = await self._async_new(self._search.result())
        return self.async_show_progress_done(next_step_id="user")

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for host, port, token and TLS verification, then test them."""
        if not self._searched:
            self._searched = True
            gateway = await async_gateway_console(self.hass)
            self._consoles = await self._async_new([gateway] if gateway else [])
            if not self._consoles:
                return await self.async_step_search()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip().lower()
            self._async_abort_entries_match({CONF_HOST: host})
            errors = await self._async_connect({**user_input, CONF_HOST: host})
            if not errors:
                console = await async_identify(self.hass, host)
                if await self._async_known_entry(console):
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(
                    console.unique_id, raise_on_progress=False
                )
                self._abort_if_unique_id_configured()
                return await self.async_step_camera()
        suggested = user_input
        if suggested is None and self._consoles:
            suggested = {CONF_HOST: self._consoles[0].host}
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                user_schema(self._consoles), suggested
            ),
            errors=errors,
            description_placeholders=self._placeholders or None,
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
            if host != entry.data[CONF_HOST]:
                self._async_abort_entries_match({CONF_HOST: host})
            topology, errors, placeholders = await self._async_test(
                host,
                user_input[CONF_PORT],
                entry.data[CONF_API_TOKEN],
                verify_ssl=user_input[CONF_VERIFY_SSL],
            )
            if topology is not None:
                unique_id = (await async_identify(self.hass, host)).unique_id
                if unique_id == entry.data[CONF_HOST]:
                    # Same host, no MAC this time: keep the one known before.
                    unique_id = entry.unique_id or host
                if unique_id != entry.unique_id:
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()
                try:
                    camera = await self._camera_data(user_input)
                except InvalidStreamError as err:
                    errors[CONF_RTSPS_URL] = err.error
                else:
                    data = {k: v for k, v in entry.data.items() if k != CONF_RTSPS_URL}
                    return self.async_update_reload_and_abort(
                        entry,
                        unique_id=unique_id,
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
