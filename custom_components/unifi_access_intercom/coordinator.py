"""Runtime object of a config entry: the client, live Topology and event stream."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from unifi_access_intercom import (
    AccessEvent,
    DeviceUpdate,
    EventStream,
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessClient,
    UnifiAccessError,
    UnifiAccessPermissionError,
)

from .const import DOMAIN

_LOGGER = logging.getLogger(__package__)

type UnifiAccessIntercomConfigEntry = ConfigEntry[UnifiAccessIntercomCoordinator]


class UnifiAccessIntercomCoordinator(DataUpdateCoordinator[Topology]):
    """Own the client and keep the Access chain Topology current.

    The Topology is read once at setup and again after every reconnect, to
    catch changes missed while away; in between, the WebSocket pushes
    changes. There is no polling.
    """

    config_entry: UnifiAccessIntercomConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiAccessIntercomConfigEntry,
        client: UnifiAccessClient,
    ) -> None:
        """Set up the coordinator; the first refresh happens in setup."""
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None
        )
        self.client = client
        # The first refresh proves the controller is reachable.
        self.connected = True
        self._stream = EventStream(
            client, self._handle_event, on_connection=self._handle_connection
        )

    async def _async_update_data(self) -> Topology:
        try:
            return await self.client.get_topology()
        except UnifiAccessAuthenticationError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except UnifiAccessError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_run_event_stream(self) -> None:
        """Run the WebSocket until unload; a rejected token reloads the entry.

        The reload then fails setup with the same error the REST call gives.
        """
        try:
            await self._stream.run()
        except (UnifiAccessAuthenticationError, UnifiAccessPermissionError) as err:
            _LOGGER.error(  # noqa: TRY400 - the reason is all the user needs
                "UniFi Access at %s rejected the API token on the event stream: %s",
                self.config_entry.data[CONF_HOST],
                err,
            )
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    @callback
    def _handle_event(self, event: AccessEvent) -> None:
        if (
            isinstance(event, DeviceUpdate)
            and event.device_id is not None
            and event.is_online is not None
        ):
            topology = self.data.with_online(event.device_id, is_online=event.is_online)
            if topology is not self.data:
                self.async_set_updated_data(topology)

    @callback
    def _handle_connection(self, connected: bool) -> None:  # noqa: FBT001
        if connected is self.connected:
            return
        host = self.config_entry.data[CONF_HOST]
        self.connected = connected
        if connected:
            _LOGGER.info("UniFi Access at %s: connection restored", host)
            # Entities come back once the fresh Topology is in.
            self.config_entry.async_create_background_task(
                self.hass, self.async_refresh(), "unifi_access_intercom resync"
            )
        else:
            _LOGGER.info("UniFi Access at %s: connection lost, reconnecting", host)
            self.async_update_listeners()
