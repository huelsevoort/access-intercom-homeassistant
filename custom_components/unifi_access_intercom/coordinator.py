"""Runtime object of a config entry: the client, live Topology and event stream."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from unifi_access_intercom import (
    AccessEvent,
    DeviceUpdate,
    EventStream,
    LocationUpdate,
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessClient,
    UnifiAccessError,
    UnifiAccessPermissionError,
)

from .const import DOMAIN

_LOGGER = logging.getLogger(__package__)

# Only while a Topology read fails; a good read turns polling off again.
RESYNC_RETRY_INTERVAL: Final = timedelta(seconds=30)
# Pause before restarting the event stream after an unexpected error.
STREAM_RESTART_DELAY: Final = 60

type UnifiAccessIntercomConfigEntry = ConfigEntry[UnifiAccessIntercomCoordinator]


class UnifiAccessIntercomCoordinator(DataUpdateCoordinator[Topology]):
    """Own the client and keep the Access chain Topology current.

    The Topology is read at setup, after every reconnect (to catch what was
    missed) and when a pushed update hints at a structural change; in
    between, the WebSocket pushes online changes. There is no polling,
    except a retry while a Topology read fails.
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
        # Online changes pushed while a Topology read is in flight.
        self._pushed_during_read: dict[str, bool] | None = None
        self._stream = EventStream(
            client, self._handle_event, on_connection=self._handle_connection
        )

    async def _async_update_data(self) -> Topology:
        self._pushed_during_read = {}
        try:
            topology = await self.client.get_topology()
        except UnifiAccessAuthenticationError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except UnifiAccessError as err:
            self.update_interval = RESYNC_RETRY_INTERVAL
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            pushed, self._pushed_during_read = self._pushed_during_read, None
        self.update_interval = None
        # A push is newer than the snapshot that was read alongside it.
        for device_id, is_online in pushed.items():
            topology = topology.with_online(device_id, is_online=is_online)
        return topology

    async def async_run_event_stream(self) -> None:
        """Run the WebSocket until unload.

        A rejected token stops it, leaving the entities unavailable; an
        unexpected error restarts it after a pause.
        """
        while True:
            try:
                await self._stream.run()
            except (UnifiAccessAuthenticationError, UnifiAccessPermissionError) as err:
                self._handle_connection(False)  # noqa: FBT003
                _LOGGER.error(  # noqa: TRY400 - the reason is all the user needs
                    "UniFi Access at %s rejected the API token on the event "
                    "stream, live updates stopped: %s",
                    self.config_entry.data[CONF_HOST],
                    err,
                )
                return
            except Exception:
                self._handle_connection(False)  # noqa: FBT003
                _LOGGER.exception("Event stream failed, restarting")
                await asyncio.sleep(STREAM_RESTART_DELAY)

    @callback
    def _handle_event(self, event: AccessEvent) -> None:
        if isinstance(event, DeviceUpdate):
            self._handle_device_update(event)
        elif isinstance(event, LocationUpdate):
            self._handle_location_update(event)

    @callback
    def _handle_location_update(self, event: LocationUpdate) -> None:
        door = next((d for d in self.data.doors if d.id == event.location_id), None)
        if door is None:
            return
        # A rename, or a new Door thumbnail (read back with its timestamp).
        if event.location_name not in {
            None,
            door.name,
        } or event.thumbnail_path not in {None, door.thumbnail_path}:
            self._request_resync()
        updated = self.data.with_door_state(
            door.id, is_locked=event.is_locked, is_open=event.is_open
        )
        if updated is not self.data:
            self.async_set_updated_data(updated)

    @callback
    def _handle_device_update(self, event: DeviceUpdate) -> None:
        if event.device_id is None:
            return
        topology = self.data
        device = next(
            (
                d
                for d in (
                    *topology.intercoms,
                    *topology.viewers,
                    *topology.hubs,
                    *topology.unknown_devices,
                )
                if d.id == event.device_id
            ),
            None,
        )
        if device is None or any(
            pushed is not None and pushed != known
            for pushed, known in (
                (event.device_name, device.name),
                (event.alias, device.alias),
                (event.location_id, device.location_id),
            )
        ):
            # A new device, a rename or a move: read the whole Topology.
            self._request_resync()
        if event.is_online is None:
            return
        if self._pushed_during_read is not None:
            self._pushed_during_read[event.device_id] = event.is_online
        updated = topology.with_online(event.device_id, is_online=event.is_online)
        if updated is not topology:
            self.async_set_updated_data(updated)

    @callback
    def _request_resync(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), "unifi_access_intercom resync"
        )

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
