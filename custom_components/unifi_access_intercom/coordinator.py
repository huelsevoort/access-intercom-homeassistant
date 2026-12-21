"""Runtime object of a config entry: the client and the latest Topology."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from unifi_access_intercom import (
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessClient,
    UnifiAccessError,
)

from .const import DOMAIN, UPDATE_INTERVAL

_LOGGER = logging.getLogger(__name__)

type UnifiAccessIntercomConfigEntry = ConfigEntry[UnifiAccessIntercomCoordinator]


class UnifiAccessIntercomCoordinator(DataUpdateCoordinator[Topology]):
    """Own the client and keep the Access chain Topology current."""

    config_entry: UnifiAccessIntercomConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiAccessIntercomConfigEntry,
        client: UnifiAccessClient,
    ) -> None:
        """Set up the coordinator; the first refresh happens in setup."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client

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
