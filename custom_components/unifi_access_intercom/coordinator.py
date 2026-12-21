"""Runtime object of a config entry: the client, live Topology and event stream."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from unifi_access_intercom import (
    AccessEvent,
    AccessMethods,
    CallTarget,
    DeviceKind,
    DeviceUpdate,
    DoorbellIncoming,
    EmergencyStatus,
    EventStream,
    LocationUpdate,
    LockRule,
    LogAdded,
    LogRing,
    SettingUpdate,
    Topology,
    UnifiAccessAuthenticationError,
    UnifiAccessClient,
    UnifiAccessError,
    UnifiAccessPermissionError,
)

from .const import DOMAIN
from .firmware import (
    UPDATES_TOPIC,
    firmware_from_device,
    firmware_from_upgrade_logs,
)
from .journal import async_get_journal
from .rings import RingEvent, RingEventType, RingTracker

if TYPE_CHECKING:
    from .fallback import RingFallback
    from .homekit import HomeKitDoorbells
    from .webhook import RingWebhook

_LOGGER = logging.getLogger(__package__)

# Only while a Topology read fails; a good read turns polling off again.
RESYNC_RETRY_INTERVAL: Final = timedelta(seconds=30)
# Pause before restarting the event stream after an unexpected error.
STREAM_RESTART_DELAY: Final = 60
# How far back the system log is read for Call target names.
NAME_BACKFILL: Final = timedelta(days=30)
# How far back the system log is read for firmware upgrades.
FIRMWARE_BACKFILL: Final = timedelta(days=365)

type UnifiAccessIntercomConfigEntry = ConfigEntry[UnifiAccessIntercomCoordinator]


def access_signal(entry: ConfigEntry) -> str:
    """Dispatcher signal carrying each Door ``AccessLogEntry``."""
    return f"{DOMAIN}_{entry.entry_id}_access"


def call_targets_signal(entry: ConfigEntry) -> str:
    """Dispatcher signal sent when the Call target directory changes."""
    return f"{DOMAIN}_{entry.entry_id}_call_targets"


@dataclass(frozen=True, slots=True)
class KnownCallTarget:
    """A Call target with the Intercom it belongs to and its display name."""

    target: CallTarget
    intercom_id: str
    name: str

    @property
    def id(self) -> str:
        """The directory entry id."""
        return self.target.id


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
        self.journal = async_get_journal(hass, entry.entry_id)
        # The first refresh proves the controller is reachable.
        self.connected = True
        # Online changes pushed while a Topology read is in flight.
        self._pushed_during_read: dict[str, bool] | None = None
        self._stream = EventStream(
            client, self._handle_event, on_connection=self._handle_connection
        )
        # Call targets by id. Authoritative once an Intercom sent its
        # ``extensions[]``; until then (or if it never does) the system log
        # decides which exist.
        self.call_targets: dict[str, KnownCallTarget] = {}
        self.call_targets_authoritative = False
        self._call_target_names: dict[str, str] = {}
        self._extensions: dict[str, tuple[CallTarget, ...]] = {}
        self.rings = RingTracker(hass, entry)
        self.lock_rules: dict[str, LockRule] = {}
        self.emergency: EmergencyStatus | None = None
        self.access_methods: dict[str, AccessMethods] = {}
        self.webhook: RingWebhook | None = None
        self.fallback: RingFallback | None = None
        self.homekit: HomeKitDoorbells | None = None
        self.site_intercom_id: str | None = None
        # Firmware by device id, from the log at setup and then from events.
        self.firmware: dict[str, str] = {}

    async def _async_update_data(self) -> Topology:
        self._pushed_during_read = {}
        try:
            topology = await self.client.get_topology()
        except UnifiAccessAuthenticationError as err:
            raise ConfigEntryAuthFailed(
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
        await self._async_read_door_settings(topology)
        return topology

    async def _async_read_door_settings(self, topology: Topology) -> None:
        """Read lock rules and emergency status; a failure keeps what was known.

        These are optional extras (a token may lack the permission), so a
        failure never fails the Topology read.
        """
        doors = [d.id for d in topology.doors if topology.intercom_of(d)]
        intercoms = [i.id for i in topology.intercoms]
        results = await asyncio.gather(
            self.client.get_emergency(),
            *(self.client.get_lock_rule(door_id) for door_id in doors),
            *(self.client.get_access_methods(i) for i in intercoms),
            return_exceptions=True,
        )
        emergency = results[0]
        rules = results[1 : 1 + len(doors)]
        methods = results[1 + len(doors) :]
        for intercom_id, method in zip(intercoms, methods, strict=True):
            if isinstance(method, AccessMethods):
                self.access_methods[intercom_id] = method
            elif isinstance(method, Exception):
                _LOGGER.debug("Could not read access methods: %s", method)
        if isinstance(emergency, EmergencyStatus):
            self.emergency = emergency
        elif isinstance(emergency, Exception):
            _LOGGER.debug("Could not read the emergency status: %s", emergency)
        for door_id, rule in zip(doors, rules, strict=True):
            if isinstance(rule, LockRule):
                self.lock_rules[door_id] = rule
            elif isinstance(rule, Exception):
                _LOGGER.debug("Could not read the lock rule of %s: %s", door_id, rule)

    async def async_refresh_lock_rule(self, door_id: str) -> None:
        """Read one Door's lock rule again after changing it."""
        try:
            self.lock_rules[door_id] = await self.client.get_lock_rule(door_id)
        except UnifiAccessError as err:
            _LOGGER.debug("Could not read the lock rule of %s: %s", door_id, err)
        self.async_update_listeners()

    @callback
    def async_set_emergency(self, status: EmergencyStatus) -> None:
        """Adopt a known emergency status and tell the entities."""
        if status != self.emergency:
            self.emergency = status
            self.async_update_listeners()

    async def async_backfill_call_target_names(self) -> None:
        """Name the Call targets rung in the last 30 days, from the system log.

        A failure only costs names; setup goes on.
        """
        try:
            names = await self.client.get_call_target_names(
                since=dt_util.utcnow() - NAME_BACKFILL
            )
        except UnifiAccessError as err:
            _LOGGER.warning("Could not read Call target names from the log: %s", err)
            return
        self.async_set_call_target_names(names)

    async def async_backfill_firmware(self) -> None:
        """Read the firmware the devices last upgraded to, from the system log.

        Events correct it later; a failure only leaves the version empty.
        """
        try:
            hits = await self.client.get_system_logs(
                topic=UPDATES_TOPIC, since=dt_util.utcnow() - FIRMWARE_BACKFILL
            )
        except UnifiAccessError as err:
            _LOGGER.debug("Could not read firmware upgrades from the log: %s", err)
            return
        for device_id, firmware in firmware_from_upgrade_logs(hits).items():
            self.firmware.setdefault(device_id, firmware)

    @callback
    def async_set_firmware_from(self, device: object) -> None:
        """Take the firmware of a device object from an event or delivery."""
        if (found := firmware_from_device(device)) is None:
            return
        device_id, firmware = found
        if self.firmware.get(device_id) != firmware:
            self.firmware[device_id] = firmware
            # Listeners include the device sync, which writes sw_version.
            self.async_update_listeners()

    @callback
    def async_set_call_target_names(self, names: dict[str, str]) -> None:
        """Learn Call target names (from the log or a Ring)."""
        self._call_target_names.update(names)
        self._rebuild_call_targets()

    @callback
    def _rebuild_call_targets(self) -> None:
        topology = self.data
        if not topology.intercoms:
            return
        viewers = {v.id: v.display_name for v in topology.viewers}
        targets: dict[str, tuple[CallTarget, str]] = {}
        if self._extensions:
            for intercom_id, listed in self._extensions.items():
                for target in listed:
                    targets.setdefault(target.id, (target, intercom_id))
        else:
            # Log-only discovery: no receivers known, first Intercom.
            intercom_id = topology.intercoms[0].id
            for target_id in self._call_target_names:
                targets[target_id] = (CallTarget(id=target_id), intercom_id)
        known = {}
        for target_id, (target, intercom_id) in targets.items():
            name = self._call_target_names.get(target_id) or next(
                (viewers[v] for v in target.viewer_ids if v in viewers),
                f"Call target {target_id[-4:]}",
            )
            known[target_id] = KnownCallTarget(target, intercom_id, name)
        authoritative = bool(self._extensions)
        if (
            known == self.call_targets
            and authoritative is self.call_targets_authoritative
        ):
            return
        self.call_targets = known
        self.call_targets_authoritative = authoritative
        async_dispatcher_send(self.hass, call_targets_signal(self.config_entry))

    @callback
    def async_handle_ring_start(self, ring: DoorbellIncoming) -> None:
        """Fire a Ring and learn the Call target's name from it."""
        if ring.request_id is None:
            return
        if ring.call_target_id and ring.call_target_name:
            self.async_set_call_target_names(
                {ring.call_target_id: ring.call_target_name}
            )
        known = self.call_targets.get(ring.call_target_id or "")
        self.rings.async_ring(
            RingEvent(
                type=RingEventType.RING,
                intercom_id=ring.device_id or (known.intercom_id if known else None),
                request_id=ring.request_id,
                call_target_id=ring.call_target_id,
                call_target_name=known.name if known else ring.call_target_name,
                capture_path=ring.capture_path,
            )
        )

    @callback
    def async_handle_log_ring(self, ring: LogRing) -> bool:
        """Fire a Ring found in the system log; return whether it fired."""
        if ring.call_target_id and ring.call_target_name:
            self.async_set_call_target_names(
                {ring.call_target_id: ring.call_target_name}
            )
        known = self.call_targets.get(ring.call_target_id or "")
        return self.rings.async_ring(
            RingEvent(
                type=RingEventType.RING,
                intercom_id=ring.intercom_id or (known.intercom_id if known else None),
                request_id=ring.log_id,
                call_target_id=ring.call_target_id,
                call_target_name=known.name if known else ring.call_target_name,
                capture_path=None,
            ),
            from_log=True,
        )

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
                self.config_entry.async_start_reauth(self.hass)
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
        elif isinstance(event, SettingUpdate):
            self._handle_setting_update(event)
        elif isinstance(event, LogAdded) and event.access is not None:
            async_dispatcher_send(
                self.hass, access_signal(self.config_entry), event.access
            )

    @callback
    def _handle_setting_update(self, event: SettingUpdate) -> None:
        if self.emergency is None or (
            event.evacuation is None and event.lockdown is None
        ):
            return
        self.async_set_emergency(
            EmergencyStatus(
                evacuation=self.emergency.evacuation
                if event.evacuation is None
                else event.evacuation,
                lockdown=self.emergency.lockdown
                if event.lockdown is None
                else event.lockdown,
            )
        )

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
        self.async_set_firmware_from(event.data)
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
        if (
            device is not None
            and device.kind is DeviceKind.INTERCOM
            and event.call_targets is not None
            and self._extensions.get(device.id) != event.call_targets
        ):
            self._extensions[device.id] = event.call_targets
            self._rebuild_call_targets()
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
        if device is not None and event.access_methods is not None:
            known = self.access_methods.get(device.id, AccessMethods())
            merged = AccessMethods({**known.enabled, **event.access_methods.enabled})
            if merged != known:
                self.access_methods[device.id] = merged
                self.async_update_listeners()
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
