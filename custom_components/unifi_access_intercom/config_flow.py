"""Config flow: connect to a controller with an Access API token."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any, Final, override

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.config_entries import OptionsFlow as BaseOptionsFlow
from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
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
    CONF_AUDIO_GAIN,
    CONF_CALL_TARGET,
    CONF_HOMEKIT_CONTACT,
    CONF_HOMEKIT_HOLD,
    CONF_HOMEKIT_LOCK,
    CONF_HOMEKIT_PORT,
    CONF_LIVE_OTHERS_AWAY,
    CONF_LIVE_QUALITY,
    CONF_LIVE_QUALITY_AWAY,
    CONF_MOTION_DETECTION,
    CONF_MOTION_HOLD,
    CONF_MOTION_SENSITIVITY,
    CONF_NIGHT_PICTURE,
    CONF_PREVIEW_CROP_CAMERA,
    CONF_PROTECT_API_KEY,
    CONF_RECORDING_LEAD,
    CONF_RTSPS_URL,
    CONF_VERIFY_SSL,
    DEFAULT_AUDIO_GAIN,
    DEFAULT_MOTION_HOLD,
    DEFAULT_MOTION_SENSITIVITY,
    DEFAULT_PORT,
    DEFAULT_RECORDING_LEAD,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
    HOMEKIT_PORT_START,
    SUBENTRY_HOMEKIT,
)
from .crop import CROP_PAGE
from .discovery import (
    Console,
    async_console_at,
    async_gateway_console,
    async_has_access,
    async_identify,
    async_scan,
)
from .hap.quality import Quality
from .motion_zones import ZONES_PAGE
from .overlay import OVERLAY_PAGE
from .pages import PageSession, async_close_session, async_open_session
from .picture_look import LOOK_PAGE
from .protect import ProtectAuthError, ProtectError
from .protect_camera import async_check_protect_key
from .stream_url import InvalidStreamError, async_validate_stream

_LOGGER = logging.getLogger(__name__)

# How often, and how far apart, Access has to be silent at its old address before
# the token goes to a new one: longer than an update of the console takes.
SILENT_CHECKS: Final = 20
SILENT_GAP_S: Final = 60.0
_FOLLOWING: Final = f"{DOMAIN}_following"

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
            probatio.Optional(CONF_PROTECT_API_KEY): TextSelector(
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
        probatio.Optional(CONF_PROTECT_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


@callback
def _async_follow(hass: HomeAssistant, entry: ConfigEntry, console: Console) -> None:
    """Move an entry to the console's new address, if it really moved.

    A console has an address in every VLAN, so the configured one is only
    replaced once Access no longer answers there. Host names stay: DNS follows
    the console by itself.
    """
    old = entry.data[CONF_HOST]
    if old == console.host or entry.data[CONF_PORT] != DEFAULT_PORT:
        return
    try:
        ip_address(old)
    except ValueError:
        return
    following: set[tuple[str, str]] = hass.data.setdefault(_FOLLOWING, set())
    move = entry.entry_id, console.host
    if move in following:
        return
    following.add(move)

    async def follow() -> None:
        try:
            await _async_follow_if_silent(hass, entry, console)
        finally:
            following.discard(move)

    hass.async_create_background_task(follow(), "unifi_access_intercom new address")


async def _async_follow_if_silent(
    hass: HomeAssistant, entry: ConfigEntry, console: Console
) -> None:
    """Wait until the console is gone from its old address for good.

    Whoever is in the network can say to be the console, and the token opens the
    Door. While the console restarts, nobody would contradict.
    """
    old = entry.data[CONF_HOST]
    for _ in range(SILENT_CHECKS):
        if await async_has_access(hass, old):
            return
        await asyncio.sleep(SILENT_GAP_S)
    now = await async_console_at(hass, console.host)
    if (
        now is None
        or now.mac != console.mac
        or entry.data[CONF_HOST] != old
        or hass.config_entries.async_get_entry(entry.entry_id) is None
    ):
        return
    data = {**entry.data, CONF_HOST: console.host}
    if (stream := entry.data.get(CONF_RTSPS_URL)) and URL(stream).host == old:
        data[CONF_RTSPS_URL] = str(URL(stream).with_host(console.host))
    _LOGGER.info("UniFi Access moved from %s to %s", old, console.host)
    hass.config_entries.async_update_entry(entry, data=data)
    hass.config_entries.async_schedule_reload(entry.entry_id)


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
            _async_follow(self.hass, entry, console)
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
            camera, errors = await self._async_camera_data(
                user_input,
                self._data[CONF_HOST],
                verify_ssl=self._data[CONF_VERIFY_SSL],
            )
            if not errors:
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
                return self._async_update_and_reload(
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
                camera, errors = await self._async_camera_data(
                    user_input, host, verify_ssl=user_input[CONF_VERIFY_SSL]
                )
                if not errors:
                    data = {
                        k: v
                        for k, v in entry.data.items()
                        if k not in {CONF_RTSPS_URL, CONF_PROTECT_API_KEY}
                    }
                    return self._async_update_and_reload(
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

    @callback
    def _async_update_and_reload(
        self,
        entry: ConfigEntry,
        **changes: Any,  # noqa: ANN401 - passed on
    ) -> ConfigFlowResult:
        """Save the changes and start over, even when nothing changed.

        The entry's update listener leaves changed data alone, because the
        integration keeps its webhook there; so the reload is asked for here.
        """
        result = self.async_update_and_abort(entry, **changes)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return result

    async def _async_camera_data(
        self, user_input: dict[str, Any], host: str, *, verify_ssl: bool
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Check the camera fields; return what to store, or the form errors.

        Both are optional: an empty field means no camera, or no Protect.
        """
        data: dict[str, str] = {}
        if raw := (user_input.get(CONF_RTSPS_URL) or "").strip():
            try:
                data[CONF_RTSPS_URL] = await async_validate_stream(self.hass, raw)
            except InvalidStreamError as err:
                return {}, {CONF_RTSPS_URL: err.error}
        if key := (user_input.get(CONF_PROTECT_API_KEY) or "").strip():
            try:
                await async_check_protect_key(
                    self.hass, host, key, verify_ssl=verify_ssl
                )
            except ProtectAuthError:
                return {}, {CONF_PROTECT_API_KEY: "protect_invalid_auth"}
            except ProtectError:
                return {}, {CONF_PROTECT_API_KEY: "protect_cannot_connect"}
            data[CONF_PROTECT_API_KEY] = key
        return data, {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:  # noqa: ARG004
        """Microphone, motion, live view, night picture; pictures and cards."""
        return OptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls,
        config_entry: ConfigEntry,  # noqa: ARG003
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Offer a HomeKit doorbell per Call target."""
        return {SUBENTRY_HOMEKIT: HomeKitDoorbellFlow}


def seconds(low: int, high: int) -> probatio.All[Any]:
    """Return a slider for a time."""
    return probatio.All(
        NumberSelector(
            NumberSelectorConfig(
                min=low,
                max=high,
                step=1,
                unit_of_measurement="s",
                mode=NumberSelectorMode.SLIDER,
            )
        ),
        probatio.Coerce(float),
    )


OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_AUDIO_GAIN, default=DEFAULT_AUDIO_GAIN): probatio.All(
            NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=24,
                    step=1,
                    unit_of_measurement="dB",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
            probatio.Coerce(float),
        ),
        probatio.Required(CONF_MOTION_DETECTION, default=False): bool,
        probatio.Required(
            CONF_MOTION_SENSITIVITY, default=DEFAULT_MOTION_SENSITIVITY
        ): probatio.All(
            NumberSelector(
                NumberSelectorConfig(
                    min=1, max=100, step=1, mode=NumberSelectorMode.SLIDER
                )
            ),
            probatio.Coerce(int),
        ),
        probatio.Required(CONF_MOTION_HOLD, default=DEFAULT_MOTION_HOLD): (
            seconds(5, 120)
        ),
        probatio.Required(CONF_RECORDING_LEAD, default=DEFAULT_RECORDING_LEAD): (
            seconds(0, 10)
        ),
        probatio.Required(CONF_NIGHT_PICTURE, default=False): bool,
    }
)

QUALITY_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[str(quality) for quality in Quality],
        translation_key=CONF_LIVE_QUALITY,
        mode=SelectSelectorMode.DROPDOWN,
    )
)

LIVE_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_LIVE_QUALITY, default=str(Quality.AUTO)): (
            QUALITY_SELECTOR
        ),
        probatio.Required(CONF_LIVE_QUALITY_AWAY, default=str(Quality.AUTO)): (
            QUALITY_SELECTOR
        ),
        probatio.Required(CONF_LIVE_OTHERS_AWAY, default=False): bool,
    }
)

CROP_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_PREVIEW_CROP_CAMERA, default=True): bool}
)


class OptionsFlow(BaseOptionsFlow):
    """Microphone, motion, night picture and live view; the pages of our own."""

    def __init__(self) -> None:
        """Nothing waits until a page is opened."""
        self._session: PageSession | None = None
        self._saved: asyncio.Task[bool] | None = None

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Offer the topics; without a camera there is only one."""
        if not self.config_entry.data.get(CONF_RTSPS_URL):
            return await self.async_step_settings()
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "live", "look", "zones", "crop", "overlay"],
        )

    async def async_step_crop(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain the page that comes next, and ask where the crop applies."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        if user_input is not None:
            self._open_page(CROP_PAGE, user_input)
            return await self.async_step_crop_page()
        return self.async_show_form(
            step_id="crop",
            data_schema=self.add_suggested_values_to_schema(
                CROP_SCHEMA, self.config_entry.options
            ),
            last_step=False,
        )

    async def async_step_crop_page(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Wait for the page with the frame."""
        return self._wait_for_page("crop_page")

    async def async_step_look(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Open the page with the picture settings."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        self._open_page(LOOK_PAGE, {})
        return await self.async_step_look_page()

    async def async_step_look_page(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Wait for the page with the picture settings."""
        return self._wait_for_page("look_page")

    async def async_step_overlay(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Open the page where info cards are placed."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        self._open_page(OVERLAY_PAGE, {})
        return await self.async_step_overlay_page()

    async def async_step_overlay_page(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Wait for the page with the info cards."""
        return self._wait_for_page("overlay_page")

    async def async_step_zones(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Open the page where the zones of the motion detection are drawn."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        # Zones without motion detection would do nothing.
        self._open_page(ZONES_PAGE, {CONF_MOTION_DETECTION: True})
        return await self.async_step_zones_page()

    async def async_step_zones_page(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Wait for the page with the zones."""
        return self._wait_for_page("zones_page")

    def _open_page(self, page: str, options: dict[str, Any]) -> None:
        """Let a page work; what the dialog asked is saved with its choice."""
        self._session = PageSession(page, self.config_entry, options)
        async_open_session(self.hass, self._session)
        self._saved = self.hass.async_create_background_task(
            self._session.saved.wait(), f"unifi_access_intercom {page} page"
        )

    def _wait_for_page(self, step_id: str) -> ConfigFlowResult:
        """Link to the page and wait until it saved."""
        session, task = self._session, self._saved
        assert session is not None  # noqa: S101 - set by _open_page
        assert task is not None  # noqa: S101
        if task.done():
            return self.async_show_progress_done(next_step_id="page_saved")
        return self.async_show_progress(
            step_id=step_id,
            progress_action=step_id,
            # Translations may not hold HTML, and a plain link would open
            # inside Home Assistant's own window, which has no such page.
            description_placeholders={
                "link": f'<a href="{session.url}" target="_blank" rel="noreferrer">',
                "link_end": "</a>",
            },
            progress_task=task,
        )

    async def async_step_page_saved(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Finish; the page has saved the options already."""
        return self.async_create_entry(data=dict(self.config_entry.options))

    @callback
    @override
    def async_remove(self) -> None:
        """Shut the page when the dialog is closed or done."""
        if self._session is not None:
            async_close_session(self.hass, self._session)
        if self._saved is not None:
            self._saved.cancel()

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Microphone gain and motion detection."""
        if user_input is not None:
            return self.async_create_entry(
                data={**self.config_entry.options, **user_input}
            )
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )

    async def async_step_live(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the channel of live views, at home and away."""
        if user_input is not None:
            return self.async_create_entry(
                data={**self.config_entry.options, **user_input}
            )
        return self.async_show_form(
            step_id="live",
            data_schema=self.add_suggested_values_to_schema(
                LIVE_SCHEMA, self.config_entry.options
            ),
        )


def next_homekit_port(hass: HomeAssistant) -> int:
    """Return the lowest port from 21100 no HomeKit doorbell of ours uses yet."""
    used = {
        int(sub.data[CONF_HOMEKIT_PORT])
        for entry in hass.config_entries.async_entries(DOMAIN)
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_HOMEKIT
    }
    port = HOMEKIT_PORT_START
    while port in used:
        port += 1
    return port


def _free_call_targets(entry: ConfigEntry) -> dict[str, str]:
    """Return the names of the Call targets without a HomeKit doorbell, by id."""
    synced = {
        sub.data[CONF_CALL_TARGET]
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_HOMEKIT
    }
    return {
        target_id: known.name
        for target_id, known in entry.runtime_data.call_targets.items()
        if target_id not in synced
    }


def _call_target_selector(targets: dict[str, str]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=k, label=v)
                for k, v in sorted(targets.items(), key=lambda i: i[1])
            ]
        )
    )


# What a HomeKit doorbell shows of the Door, and whether by default.
_DOOR_OPTIONS: Final = {
    CONF_HOMEKIT_LOCK: True,
    CONF_HOMEKIT_HOLD: False,
    CONF_HOMEKIT_CONTACT: False,
}


def _door_schema(data: Mapping[str, Any]) -> dict[Any, Any]:
    """Ask for each of them, with what is chosen now."""
    return {
        probatio.Required(key, default=data.get(key, default)): bool
        for key, default in _DOOR_OPTIONS.items()
    }


class HomeKitDoorbellFlow(ConfigSubentryFlow):
    """Sync one Call target to Apple Home as a HomeKit doorbell."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick a Call target not synced yet; choose whether to add the lock."""
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        if not entry.data.get(CONF_RTSPS_URL):
            return self.async_abort(reason="no_camera")
        targets = _free_call_targets(entry)
        if not targets:
            return self.async_abort(reason="no_call_targets")
        if user_input is not None:
            target_id = user_input[CONF_CALL_TARGET]
            return self.async_create_entry(
                title=targets.get(target_id, target_id),
                data={
                    CONF_CALL_TARGET: target_id,
                    **{key: user_input[key] for key in _DOOR_OPTIONS},
                    CONF_HOMEKIT_PORT: next_homekit_port(self.hass),
                },
                unique_id=target_id,
            )
        schema = probatio.Schema(
            {
                probatio.Required(CONF_CALL_TARGET): _call_target_selector(targets),
                **_door_schema({}),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ring for another Call target, or add or drop the lock tile."""
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        subentry = self._get_reconfigure_subentry()
        current = subentry.data[CONF_CALL_TARGET]
        if user_input is not None:
            return self.async_update_and_abort(
                entry,
                subentry,
                unique_id=user_input[CONF_CALL_TARGET],
                data={**subentry.data, **user_input},
            )
        known = entry.runtime_data.call_targets.get(current)
        targets = {
            **_free_call_targets(entry),
            current: known.name if known else subentry.title,
        }
        schema = probatio.Schema(
            {
                # One that is gone is no default: the owner should pick another.
                probatio.Required(
                    CONF_CALL_TARGET, default=current if known else probatio.UNDEFINED
                ): _call_target_selector(targets),
                **_door_schema(subentry.data),
            }
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema)
