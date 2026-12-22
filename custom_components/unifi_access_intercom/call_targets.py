"""The Call targets: which exist, what they are called, whose they are.

Everything that names a Call target comes in here: the Intercoms' directories,
the system log, Rings and the Viewers' names. Out come the finished list, one
device per Call target and a signal when the list changes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, TypedDict, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from unifi_access_intercom import CallTarget, Topology

from .const import CALL_TARGET_MODEL, DOMAIN, MANUFACTURER, STALE_AFTER

STORAGE_VERSION: Final = 1
SAVE_DELAY_S: Final = 5


class _Stored(TypedDict):
    """What survives a restart, besides the devices themselves."""

    # Directory names by id; the controller tells them only with a Ring.
    names: dict[str, str]
    # Removed Call targets the system log may still name.
    removed: list[str]


def call_targets_signal(entry: ConfigEntry) -> str:
    """Dispatcher signal sent when the Call targets change."""
    return f"{DOMAIN}_{entry.entry_id}_call_targets"


def _store(hass: HomeAssistant, entry_id: str) -> Store[_Stored]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.call_targets")


async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
    """Delete what is stored for a config entry."""
    await _store(hass, entry_id).async_remove()


def _placeholder(target_id: str) -> str:
    return f"Call target {target_id[-4:]}"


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


class CallTargets(Mapping[str, KnownCallTarget]):
    """The known Call targets by id, and their devices.

    An Intercom's directory has the last word on which exist. One that no
    directory lists goes after ``STALE_AFTER``, and only while every Intercom
    has sent its directory; until then the system log and the last run count
    as well.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, is_live: Callable[[], bool]
    ) -> None:
        """Know nothing yet; nothing is removed unless ``is_live``."""
        self._hass = hass
        self._entry = entry
        self._is_live = is_live
        self._store = _store(hass, entry.entry_id)
        self._stored: _Stored = {"names": {}, "removed": []}
        self._save_pending = False
        self._topology: Topology | None = None
        self._known: dict[str, KnownCallTarget] = {}
        # Directories by Intercom, and since when an Intercom is missing.
        self._directories: dict[str, tuple[CallTarget, ...]] = {}
        self._missing_since: dict[str, datetime] = {}
        # Every Call target there is, with the Intercom it last belonged to.
        self._intercom_of: dict[str, str | None] = {}
        self._unlisted_since: dict[str, datetime] = {}
        self._removed: set[str] = set()
        # Ids the log or a Ring named since the start.
        self._logged: set[str] = set()
        self._names: dict[str, str] = {}
        # What the devices were called, for when nothing better is known.
        self._last_names: dict[str, str] = {}
        self._timer: CALLBACK_TYPE | None = None

    @override
    def __getitem__(self, target_id: str) -> KnownCallTarget:
        return self._known[target_id]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._known)

    @override
    def __len__(self) -> int:
        return len(self._known)

    @property
    def complete(self) -> bool:
        """Whether every Intercom has sent its directory."""
        return (
            self._topology is not None
            and bool(self._topology.intercoms)
            and all(i.id in self._directories for i in self._topology.intercoms)
        )

    def is_listed(self, target_id: str) -> bool:
        """Return whether an Intercom's directory has it."""
        return any(t.id == target_id for d in self._directories.values() for t in d)

    # --------------------------------------------------------------- news ---

    async def async_load(self, topology: Topology) -> None:
        """Go on with the Call targets of the last run."""
        stored = await self._store.async_load()
        registry = dr.async_get(self._hass)
        for device in self._devices(registry):
            via = registry.async_get(device.via_device_id or "")
            intercom_id = next(iter(self._ids(via)), None) if via else None
            for target_id in self._ids(device):
                self._intercom_of[target_id] = intercom_id
                self._last_names[target_id] = device.name or ""
        if stored is not None:
            self._stored = stored
            self._names = dict(stored["names"])
            self._removed = set(stored["removed"])
        else:
            # Before names were stored: all but the made-up ones are real.
            viewers = {v.display_name for v in topology.viewers}
            self._names = {
                target_id: name
                for target_id, name in self._last_names.items()
                if name and name not in viewers and name != _placeholder(target_id)
            }
        self.async_follow(topology)

    @callback
    def async_follow(self, topology: Topology) -> None:
        """Take the Intercoms and the Viewers' names from a Topology."""
        self._topology = topology
        self._update()

    @callback
    def async_set_directory(
        self, intercom_id: str, listed: tuple[CallTarget, ...]
    ) -> None:
        """Take the directory an Intercom pushed."""
        if self._directories.get(intercom_id) != listed:
            self._directories[intercom_id] = listed
            self._update()

    @callback
    def async_learn_from_log(self, names: Mapping[str, str]) -> None:
        """Take the names of the Call targets rung lately."""
        self._logged |= names.keys()
        # The others cannot come back through the log any more.
        self._removed &= names.keys()
        self._learn(
            {i: name for i, name in names.items() if i not in self._removed},
        )

    @callback
    def async_learn_from_ring(self, target_id: str, name: str) -> None:
        """Take the name a Ring brought; it proves that the Call target exists."""
        self._logged.add(target_id)
        self._learn({target_id: name})

    def _learn(self, names: Mapping[str, str]) -> None:
        self._names.update(names)
        if not self.complete:
            for target_id in names:
                self._intercom_of.setdefault(target_id, None)
                self._removed.discard(target_id)
        self._update()

    @callback
    def async_forget(self, target_id: str) -> bool:
        """Drop a Call target no directory and no log entry names."""
        if (
            target_id not in self._intercom_of
            or target_id in self._logged
            or self.is_listed(target_id)
        ):
            return False
        self._drop(target_id)
        self._update()
        return True

    async def async_stop(self) -> None:
        """Stop waiting and save what is not saved yet."""
        self._cancel_timer()
        if self._save_pending:
            await self._store.async_save(self._take_data())

    # -------------------------------------------------------------- rules ---

    @callback
    def _update(self, _now: datetime | None = None) -> None:
        """Apply the rules to all that is known and publish the result."""
        self._cancel_timer()
        topology = self._topology
        if topology is None or not topology.intercoms:
            # No Intercom at all is a hiccup, not news.
            return
        now = dt_util.utcnow()
        self._drop_stale_directories({i.id for i in topology.intercoms}, now)
        listed: dict[str, tuple[CallTarget, str]] = {}
        # In two directories: the lowest Intercom id, whichever came first.
        for intercom_id in sorted(self._directories):
            for target in self._directories[intercom_id]:
                listed.setdefault(target.id, (target, intercom_id))
        for target_id, (_, intercom_id) in listed.items():
            self._intercom_of[target_id] = intercom_id
            self._removed.discard(target_id)
        self._drop_stale_targets(listed.keys(), now)
        self._publish(self._build(topology, listed))
        self._start_timer(now)

    def _drop_stale_directories(self, present: set[str], now: datetime) -> None:
        self._missing_since = {
            i: self._missing_since.get(i, now)
            for i in self._directories
            if i not in present
        }
        for intercom_id in self._expired(self._missing_since, now):
            del self._missing_since[intercom_id]
            del self._directories[intercom_id]

    def _drop_stale_targets(self, listed: Iterable[str], now: datetime) -> None:
        self._unlisted_since = (
            {
                i: self._unlisted_since.get(i, now)
                for i in self._intercom_of
                if i not in listed
            }
            if self.complete
            else {}
        )
        for target_id in self._expired(self._unlisted_since, now):
            self._drop(target_id)

    def _expired(self, since: Mapping[str, datetime], now: datetime) -> list[str]:
        if not self._is_live():
            return []
        return [i for i, start in since.items() if now - start >= STALE_AFTER]

    def _drop(self, target_id: str) -> None:
        del self._intercom_of[target_id]
        self._unlisted_since.pop(target_id, None)
        self._last_names.pop(target_id, None)
        self._removed.add(target_id)

    def _build(
        self, topology: Topology, listed: Mapping[str, tuple[CallTarget, str]]
    ) -> dict[str, KnownCallTarget]:
        viewers = {v.id: v.display_name for v in topology.viewers}
        intercoms = {i.id for i in topology.intercoms}
        known: dict[str, KnownCallTarget] = {}
        for target_id, last_intercom in self._intercom_of.items():
            target = (
                listed[target_id][0] if target_id in listed else CallTarget(target_id)
            )
            intercom_id = (
                last_intercom
                if last_intercom in intercoms or last_intercom in self._missing_since
                else None
            )
            name = (
                self._names.get(target_id)
                or next((viewers[v] for v in target.viewer_ids if v in viewers), None)
                or self._last_names.get(target_id)
                or _placeholder(target_id)
            )
            self._last_names[target_id] = name
            known[target_id] = KnownCallTarget(
                target, intercom_id or min(intercoms), name
            )
        return known

    def _start_timer(self, now: datetime) -> None:
        """Look again when the next one is due; an overdue one waits for news."""
        waits = [
            (since + STALE_AFTER - now).total_seconds()
            for since in (*self._missing_since.values(), *self._unlisted_since.values())
        ]
        if due := [wait for wait in waits if wait > 0]:
            self._timer = async_call_later(
                self._hass, min(due), HassJob(self._update, cancel_on_shutdown=True)
            )

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

    # ------------------------------------------------------------- result ---

    def _publish(self, known: dict[str, KnownCallTarget]) -> None:
        changed = known != self._known
        self._known = known
        if self._data() != self._stored:
            self._save_pending = True
            self._store.async_delay_save(self._take_data, SAVE_DELAY_S)
        if changed:
            self._sync_devices()
            async_dispatcher_send(self._hass, call_targets_signal(self._entry))

    def _take_data(self) -> _Stored:
        self._save_pending = False
        self._stored = self._data()
        return self._stored

    def _data(self) -> _Stored:
        return {
            "names": {i: n for i, n in self._names.items() if i in self._intercom_of},
            "removed": sorted(self._removed),
        }

    def _sync_devices(self) -> None:
        """Have one device per Call target, linked to its Intercom."""
        registry = dr.async_get(self._hass)
        for known in self._known.values():
            intercom = registry.async_get_device_by_identifier(
                (DOMAIN, known.intercom_id), self._entry.entry_id
            )
            registry.async_get_or_create(
                config_entry_id=self._entry.entry_id,
                identifiers={(DOMAIN, known.id)},
                manufacturer=MANUFACTURER,
                model=CALL_TARGET_MODEL,
                name=known.name,
                via_device_id=intercom.id if intercom else None,
            )
        for device in self._devices(registry):
            if not self._ids(device) & self._known.keys():
                registry.async_remove_device(device.id)

    def _devices(self, registry: dr.DeviceRegistry) -> list[dr.DeviceEntry]:
        return [
            device
            for device in dr.async_entries_for_config_entry(
                registry, self._entry.entry_id
            )
            if device.model == CALL_TARGET_MODEL
        ]

    @staticmethod
    def _ids(device: dr.DeviceEntry | dr.ChildDeviceEntry) -> set[str]:
        return {i for domain, i in device.identifiers if domain == DOMAIN}
