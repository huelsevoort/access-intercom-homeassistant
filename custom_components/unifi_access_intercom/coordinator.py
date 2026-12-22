"""Runtime object of a config entry: the client, live Topology and event stream."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey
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
# The controller refuses valid tokens while it starts or updates, so the
# owner is asked for a new one only after this many refusals in a row.
REJECTIONS_BEFORE_REAUTH: Final = 5
REJECTED_RETRY_S: Final = 15
# Once asked, the old token is still tried now and then: it may work again.
REJECTED_RETRY_SLOW_S: Final = 600
# A connection back within this time is not worth unavailable entities.
CONNECTION_GRACE_S: Final = 10
# Everything is read again this often, for changes nothing was pushed for.
MAINTENANCE_INTERVAL: Final = timedelta(hours=1)
# Setup waits this long for names and firmware from the system log.
BACKFILL_LIMIT_S: Final = 10
# How far back the system log is read for Call target names.
NAME_BACKFILL: Final = timedelta(days=30)
# How far back the system log is read for firmware upgrades.
FIRMWARE_BACKFILL: Final = timedelta(days=365)

# The log type of Door unlocks, which missed Rings are filed under as well.
MISSED_RING_LOG_TYPE: Final = "access.door.unlock"
# Refusals in a row by config entry; kept while setup is tried again.
_REJECTIONS: HassKey[dict[str, int]] = HassKey(f"{DOMAIN}_token_rejections")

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
    missed), when a pushed update hints at a structural change and once an
    hour; in between, the WebSocket pushes changes. A failed read is retried
    until it works.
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
        # The first refresh proves the controller is reachable. ``connected``
        # is what entities show; it follows the stream after a short grace.
        self.connected = True
        self._stream_up = True
        self._grace: CALLBACK_TYPE | None = None
        self.connection_losses = 0
        self._reauth_requested = False
        self._read_lock = asyncio.Lock()
        # Changes pushed while a Topology read is in flight.
        self._pushed_during_read: list[Callable[[Topology], Topology]] | None = None
        self._stream = EventStream(
            client, self._handle_event, on_connection=self._handle_connection
        )
        # Messages by name, to tell one that never came from one not understood.
        self._received: Counter[str] = Counter()
        # Call targets by id. Authoritative once an Intercom sent its
        # ``extensions[]``; until then (or if it never does) the system log
        # decides which exist.
        self.call_targets: dict[str, KnownCallTarget] = {}
        self.call_targets_authoritative = False
        self._call_target_names: dict[str, str] = {}
        # Names by id of the Call targets known before this start.
        self._remembered_call_targets: dict[str, str] = {}
        self._extensions: dict[str, tuple[CallTarget, ...]] = {}
        self.rings = RingTracker(hass, entry)
        self.lock_rules: dict[str, LockRule] = {}
        # What each Door last pushed about its lock rule.
        self._pushed_rules: dict[str, str] = {}
        self.emergency: EmergencyStatus | None = None
        self.access_methods: dict[str, AccessMethods] = {}
        self.webhook: RingWebhook | None = None
        self.fallback: RingFallback | None = None
        self.homekit: HomeKitDoorbells | None = None
        self.site_intercom_id: str | None = None
        # Firmware by device id, from the log at setup and then from events.
        self.firmware: dict[str, str] = {}

    async def _async_update_data(self) -> Topology:
        try:
            topology = await self._async_read()
        except UnifiAccessAuthenticationError as err:
            if self._token_rejected():
                # Home Assistant asks the owner for a new token.
                self._reauth_requested = True
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from err
            raise self._update_failed(err) from err
        except UnifiAccessError as err:
            raise self._update_failed(err) from err
        self.update_interval = None
        self._token_accepted()
        return topology

    def _update_failed(self, err: UnifiAccessError) -> UpdateFailed:
        self.update_interval = RESYNC_RETRY_INTERVAL
        if self.last_update_success:
            self.journal.add("connection", "could not read the controller's devices")
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        )

    async def _async_read(self) -> Topology:
        """Read Topology and Door settings, one read at a time."""
        async with self._read_lock:
            pushed = self._pushed_during_read = []
            try:
                topology = await self.client.get_topology()
                await self._async_read_door_settings(topology)
            finally:
                self._pushed_during_read = None
            # A push is newer than the snapshot that was read alongside it.
            for update in pushed:
                topology = update(topology)
            return topology

    @callback
    def _apply_push(self, update: Callable[[Topology], Topology]) -> None:
        """Take a pushed change into the Topology, also into one being read."""
        if self._pushed_during_read is not None:
            self._pushed_during_read.append(update)
        updated = update(self.data)
        if updated is not self.data:
            self.async_set_updated_data(updated)

    async def async_maintain(self, _now: datetime | None = None) -> None:
        """Read everything again and check the webhook; harmless if it fails.

        Not every change is pushed, and a push can get lost. Unlike a
        refresh, a failure here says nothing about the live connection.
        """
        if self.connected and self.last_update_success:
            try:
                self.async_set_updated_data(await self._async_read())
            except UnifiAccessError as err:
                _LOGGER.debug("Hourly read failed: %s", err)
                self.journal.add("connection", "the hourly read failed")
        if self.webhook is not None:
            await self.webhook.async_ensure()

    # ------------------------------------------------------- token checks ---

    @property
    def token_rejections(self) -> int:
        """How often in a row the controller refused the token."""
        return self.hass.data.get(_REJECTIONS, {}).get(self.config_entry.entry_id, 0)

    @callback
    def _token_rejected(self) -> bool:
        """Count a refusal; return whether it is time to believe it."""
        count = self.token_rejections + 1
        rejections = self.hass.data.setdefault(_REJECTIONS, {})
        rejections[self.config_entry.entry_id] = count
        self.journal.add("connection", f"token refused ({count} in a row)")
        if count < REJECTIONS_BEFORE_REAUTH:
            return False
        if self.config_entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
            # The next setup has another token, with a count of its own.
            del rejections[self.config_entry.entry_id]
        return True

    @callback
    def _token_accepted(self) -> None:
        """Forget refusals; a question for a new token answered itself."""
        self.hass.data.get(_REJECTIONS, {}).pop(self.config_entry.entry_id, None)
        if self._reauth_requested and self._stream_up:
            self._reauth_requested = False
            self.journal.add("connection", "token accepted again")
            for flow in list(
                self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})
            ):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])

    async def _async_read_door_settings(self, topology: Topology) -> None:
        """Read lock rules and emergency status; a failure keeps what was known.

        These are optional extras (a token may lack the permission), so a
        failure never fails the Topology read. What a push changed meanwhile
        is newer than the answer and stays.
        """
        doors = [d.id for d in topology.doors if topology.intercom_of(d)]
        intercoms = [i.id for i in topology.intercoms]

        async def read_emergency() -> None:
            before = self.emergency
            emergency = await self.client.get_emergency()
            if self.emergency is before:
                self.emergency = emergency

        async def read_lock_rule(door_id: str) -> None:
            before = self.lock_rules.get(door_id)
            rule = await self.client.get_lock_rule(door_id)
            if self.lock_rules.get(door_id) is before:
                self.lock_rules[door_id] = rule

        async def read_access_methods(intercom_id: str) -> None:
            before = self.access_methods.get(intercom_id)
            methods = await self.client.get_access_methods(intercom_id)
            if self.access_methods.get(intercom_id) is before:
                self.access_methods[intercom_id] = methods

        for result in await asyncio.gather(
            read_emergency(),
            *(read_lock_rule(door_id) for door_id in doors),
            *(read_access_methods(intercom_id) for intercom_id in intercoms),
            return_exceptions=True,
        ):
            if isinstance(result, Exception):
                _LOGGER.debug("Could not read a Door setting: %s", result)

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
        # Listeners include the device sync, which writes sw_version.
        self.async_update_listeners()

    async def async_backfill(self) -> None:
        """Read names and firmware from the log, without holding up setup long.

        What takes longer goes on in the background and arrives later.
        """
        tasks = [
            self.config_entry.async_create_background_task(
                self.hass, read, "unifi_access_intercom backfill"
            )
            for read in (
                self.async_backfill_firmware(),
                self.async_backfill_call_target_names(),
            )
        ]
        await asyncio.wait(tasks, timeout=BACKFILL_LIMIT_S)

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
    def async_remember_call_targets(self, names: dict[str, str]) -> None:
        """Go on with the Call targets of the last run.

        The controller lists them only with its next push about the Intercom,
        and the log names only those rung lately.
        """
        self._remembered_call_targets = dict(names)
        self._rebuild_call_targets()

    @callback
    def async_forget_call_target(self, target_id: str) -> bool:
        """Drop a Call target nothing but the last run knows of."""
        if self.call_targets_authoritative or target_id in self._call_target_names:
            return False
        if self._remembered_call_targets.pop(target_id, None) is None:
            return False
        self._rebuild_call_targets()
        return True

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
            for target_id in (*self._remembered_call_targets, *self._call_target_names):
                targets[target_id] = (CallTarget(id=target_id), intercom_id)
        known = {}
        for target_id, (target, intercom_id) in targets.items():
            name = self._call_target_names.get(target_id) or next(
                (viewers[v] for v in target.viewer_ids if v in viewers),
                self._remembered_call_targets.get(target_id)
                or f"Call target {target_id[-4:]}",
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
    def async_handle_ring_start(self, ring: DoorbellIncoming, at: datetime) -> None:
        """Fire a Ring from the webhook and learn the Call target's name.

        ``at`` is the controller's time of the delivery.
        """
        if ring.request_id is None:
            return
        if ring.call_target_id and ring.call_target_name:
            self.async_set_call_target_names(
                {ring.call_target_id: ring.call_target_name}
            )
        known = self.call_targets.get(ring.call_target_id or "")
        if self.rings.async_ring(
            RingEvent(
                type=RingEventType.RING,
                intercom_id=ring.device_id or (known.intercom_id if known else None),
                request_id=ring.request_id,
                call_target_id=ring.call_target_id,
                call_target_name=known.name if known else ring.call_target_name,
                capture_path=ring.capture_path,
            ),
            at,
        ):
            self.journal.add("ring", "rang (webhook)")

    @callback
    def async_handle_log_ring(
        self, ring: LogRing, *, max_age: timedelta | None = None
    ) -> bool:
        """Fire a Ring found in the log; return whether the webhook missed it.

        One older than ``max_age`` is only noted: the visitor is gone.
        """
        if ring.call_target_id and ring.call_target_name:
            self.async_set_call_target_names(
                {ring.call_target_id: ring.call_target_name}
            )
        known = self.call_targets.get(ring.call_target_id or "")
        event = RingEvent(
            type=RingEventType.RING,
            intercom_id=ring.intercom_id or (known.intercom_id if known else None),
            request_id=ring.log_id,
            call_target_id=ring.call_target_id,
            call_target_name=known.name if known else ring.call_target_name,
            capture_path=None,
        )
        now = dt_util.utcnow()
        at = ring.published or now
        if self.rings.is_known(event, at):
            return False
        age = f"{(now - at).total_seconds():.0f} s"
        if max_age is not None and now - at > max_age:
            self.journal.add("ring", f"found in the log after {age}, too late to ring")
            return True
        self.journal.add("ring", f"rang (log, after {age})")
        return self.rings.async_ring(event, at)

    def traffic(self) -> dict[str, Any]:
        """Return how requests and the event stream went, for diagnostics."""
        stream = self._stream
        return {
            "client": asdict(self.client.stats),
            "stream": {
                "connects": stream.connects,
                "frames": stream.frames,
                "unreadable": stream.unreadable,
                "last_frame_at": stream.last_frame_at,
                "events": dict(sorted(self._received.items())),
            },
        }

    async def async_run_event_stream(self) -> None:
        """Run the WebSocket until unload, whatever happens to it.

        A token that keeps being refused asks the owner for a new one; an
        unexpected error restarts the stream after a pause.
        """
        while True:
            try:
                await self._stream.run()
            except (UnifiAccessAuthenticationError, UnifiAccessPermissionError) as err:
                self._handle_connection(False)  # noqa: FBT003
                await asyncio.sleep(self._stream_rejected(err))
            except Exception:
                self._handle_connection(False)  # noqa: FBT003
                _LOGGER.exception("Event stream failed, restarting")
                self.journal.add("connection", "the event stream failed")
                await asyncio.sleep(STREAM_RESTART_DELAY)

    @callback
    def _stream_rejected(self, err: UnifiAccessError) -> float:
        """Handle a refused token on the stream; return how long to pause."""
        if not self._token_rejected():
            return REJECTED_RETRY_S
        if not self._reauth_requested:
            self._reauth_requested = True
            _LOGGER.error(
                "UniFi Access at %s rejected the API token on the event "
                "stream, live updates stopped: %s",
                self.config_entry.data[CONF_HOST],
                err,
            )
            self.config_entry.async_start_reauth(self.hass)
        return REJECTED_RETRY_SLOW_S

    @callback
    def _handle_event(self, event: AccessEvent) -> None:
        self._received[event.name] += 1
        if isinstance(event, DeviceUpdate):
            self._handle_device_update(event)
        elif isinstance(event, LocationUpdate):
            self._handle_location_update(event)
        elif isinstance(event, SettingUpdate):
            self._handle_setting_update(event)
        elif isinstance(event, LogAdded):
            if event.access is not None:
                async_dispatcher_send(
                    self.hass, access_signal(self.config_entry), event.access
                )
            elif event.log_type == MISSED_RING_LOG_TYPE and self.fallback is not None:
                # An unlock entry that is no access attempt: a missed Ring.
                self.fallback.async_ring_missed()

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
        self._check_pushed_rule(door.id, event)
        self._apply_push(
            lambda topology: topology.with_door_state(
                door.id, is_locked=event.is_locked, is_open=event.is_open
            )
        )

    @callback
    def _check_pushed_rule(self, door_id: str, event: LocationUpdate) -> None:
        """Read the lock rule again when the Door reports another one.

        A Door's ``state`` names the rule it is held by and leaves it out
        when there is none. The fields are undocumented, so a change in them
        is only taken as a hint to ask the documented API.
        """
        state = event.data.get("state")
        if not isinstance(state, dict) or "lock" not in state:
            return
        pushed = json.dumps(
            [state.get("remain_lock"), state.get("remain_unlock")], sort_keys=True
        )
        if self._pushed_rules.get(door_id) != pushed:
            self._pushed_rules[door_id] = pushed
            self.config_entry.async_create_background_task(
                self.hass,
                self.async_refresh_lock_rule(door_id),
                "unifi_access_intercom lock rule",
            )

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
        if (is_online := event.is_online) is not None:
            device_id = event.device_id
            self._apply_push(
                lambda topology: topology.with_online(device_id, is_online=is_online)
            )

    @callback
    def _request_resync(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), "unifi_access_intercom resync"
        )

    @callback
    def _handle_connection(self, connected: bool) -> None:  # noqa: FBT001
        """Follow the event stream; short interruptions stay invisible."""
        was_up, self._stream_up = self._stream_up, connected
        if connected:
            self._token_accepted()
        if connected is was_up:
            return
        if not connected:
            self.connection_losses += 1
            self.journal.add("connection", "event stream lost, reconnecting")
            self._grace = async_call_later(
                self.hass,
                CONNECTION_GRACE_S,
                HassJob(self._connection_lost, cancel_on_shutdown=True),
            )
            return
        self.journal.add("connection", "event stream is back")
        self.async_cancel_grace()
        if not self.connected:
            self.connected = True
            _LOGGER.info(
                "UniFi Access at %s: connection restored",
                self.config_entry.data[CONF_HOST],
            )
        # Read what was missed; entities come back once that is in. The
        # controller may have restarted, so check on the webhook as well.
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), "unifi_access_intercom resync"
        )
        if self.webhook is not None:
            self.config_entry.async_create_background_task(
                self.hass, self.webhook.async_ensure(), "unifi_access_intercom webhook"
            )

    @callback
    def async_cancel_grace(self) -> None:
        """Stop waiting for a quick reconnect."""
        if self._grace is not None:
            self._grace()
            self._grace = None

    @callback
    def _connection_lost(self, _now: datetime) -> None:
        self._grace = None
        self.connected = False
        _LOGGER.info(
            "UniFi Access at %s: connection lost, reconnecting",
            self.config_entry.data[CONF_HOST],
        )
        self.async_update_listeners()
