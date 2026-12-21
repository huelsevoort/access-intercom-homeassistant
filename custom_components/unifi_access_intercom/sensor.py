"""When a Home hub last connected, and how much the night picture has learned.

Home hubs connect on demand, so a doorbell can look offline in Home while
HA is fine (seen during a HomePod update, #21). This tells the two apart.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from unifi_access_intercom import Topology

from .const import CONF_NIGHT_PICTURE, DOMAIN, MANUFACTURER
from .coordinator import UnifiAccessIntercomConfigEntry, UnifiAccessIntercomCoordinator
from .day_detail import DayDetail, Stage
from .entity import (
    UnifiAccessIntercomEntity,
    async_add_tracked_entities,
    site_intercom,
)
from .homekit import controller_signal, homekit_subentries, learning_signal

PARALLEL_UPDATES = 0


def homekit_device_info(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    subentry_id: str,
    title: str,
) -> DeviceInfo:
    """Describe the HA device of a HomeKit doorbell, under the Intercom."""
    intercom = site_intercom(entry.runtime_data)
    parent = (
        dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, intercom.id), entry.entry_id
        )
        if intercom
        else None
    )
    info = partial(
        DeviceInfo,
        identifiers={(DOMAIN, f"homekit_{subentry_id}")},
        manufacturer=MANUFACTURER,
        model="HomeKit doorbell",
        name=f"{title} HomeKit",
    )
    return info(via_device_id=parent.id) if parent else info()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: UnifiAccessIntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one sensor per HomeKit doorbell, on its own device.

    The night picture's sensor is on the Intercom, whose camera it learns.
    """
    if entry.options.get(CONF_NIGHT_PICTURE, False):
        coordinator = entry.runtime_data

        def build(_: Topology) -> list[NightPreviewSensor]:
            intercom = site_intercom(coordinator)
            return [NightPreviewSensor(coordinator, intercom.id)] if intercom else []

        async_add_tracked_entities(entry, async_add_entities, build)
    for subentry in homekit_subentries(entry):
        async_add_entities(
            [
                HomeKitControllerSensor(
                    entry,
                    subentry.subentry_id,
                    homekit_device_info(
                        hass, entry, subentry.subentry_id, subentry.title
                    ),
                )
            ],
            config_subentry_id=subentry.subentry_id,
        )


class HomeKitControllerSensor(SensorEntity):
    """Time a Home hub or iPhone last proved its pairing."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "homekit_last_connected"
    _attr_should_poll = False

    def __init__(
        self,
        entry: UnifiAccessIntercomConfigEntry,
        subentry_id: str,
        device_info: DeviceInfo,
    ) -> None:
        """Key the sensor on the subentry."""
        self._entry = entry
        self._subentry_id = subentry_id
        self._attr_unique_id = f"homekit_{subentry_id}_last_connected"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> datetime | None:
        """The last connection, from the running doorbell."""
        homekit = self._entry.runtime_data.homekit
        doorbell = homekit.doorbells.get(self._subentry_id) if homekit else None
        stamp = (
            doorbell.server.accessory.status.last_controller_at if doorbell else None
        )
        return datetime.fromtimestamp(stamp, UTC) if stamp else None

    async def async_added_to_hass(self) -> None:
        """Update when a controller connects."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, controller_signal(self._entry), self._handle_controller
            )
        )

    @callback
    def _handle_controller(self, subentry_id: str) -> None:
        if subentry_id == self._subentry_id:
            self.async_write_ha_state()


class NightPreviewSensor(UnifiAccessIntercomEntity, SensorEntity):
    """How far the night previews have learned the camera's view."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_options = [stage.value for stage in Stage]  # noqa: RUF012
    _attr_translation_key = "night_preview"
    key = "night_preview"

    def __init__(
        self, coordinator: UnifiAccessIntercomCoordinator, intercom_id: str
    ) -> None:
        """One per site."""
        super().__init__(coordinator, intercom_id)

    @property
    def _detail(self) -> DayDetail | None:
        homekit = self.coordinator.homekit
        return homekit.day_detail if homekit else None

    @property
    def native_value(self) -> str | None:
        """The stage; unknown until a HomeKit doorbell runs."""
        return self._detail.stage if self._detail else None

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """How many pictures are known."""
        if (detail := self._detail) is None:
            return None
        scene = detail.scene
        return {"day_pictures": scene.days, "night_pictures": scene.nights}

    async def async_added_to_hass(self) -> None:
        """Update when something was learned."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                learning_signal(self.coordinator.config_entry),
                self.async_write_ha_state,
            )
        )
