"""HomeKit doorbells: one HAP accessory server per synced Call target.

Each ``homekit_doorbell`` subentry gets its own server (ADR 0004, 0005).
This module wires the HA-free ``hap`` package to the integration: Rings of
the Call target ring it, Door events and the own motion detector count as
motion for HKSV, the lock unlocks the Door through Access, Talkback goes to
Protect when an API key is set, and a notification shows the setup code
until a Home is paired.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pyqrcode
from aiohttp import web
from astral.sun import elevation
from homeassistant.components import network, persistent_notification, zeroconf
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import sun
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.util import dt as dt_util
from pyhap.loader import get_loader
from unifi_access_intercom import AccessLogEntry, Device, Door, UnifiAccessError

from .call_targets import call_targets_signal
from .config_flow import InvalidStreamError, normalize_stream_url
from .const import (
    CONF_AUDIO_GAIN,
    CONF_CALL_TARGET,
    CONF_HOMEKIT_LOCK,
    CONF_HOMEKIT_PORT,
    CONF_MOTION_DETECTION,
    CONF_MOTION_SENSITIVITY,
    CONF_NIGHT_PICTURE,
    CONF_PROTECT_API_KEY,
    CONF_RTSPS_URL,
    CONF_VERIFY_SSL,
    DEFAULT_AUDIO_GAIN,
    DEFAULT_MOTION_SENSITIVITY,
    DOMAIN,
    MANUFACTURER,
    SUBENTRY_HOMEKIT,
)
from .coordinator import UnifiAccessIntercomConfigEntry, access_signal
from .crop import entry_crop
from .day_detail import DayDetail, scene_file
from .entity import access_chain_doors, serial_number, site_intercom
from .hap.accessory import AccessoryInfo, DoorbellHooks, SnapshotError
from .hap.ffmpeg import Sources
from .hap.motion import MotionDetector
from .hap.night import NightView
from .hap.prebuffer import TsPrebuffer
from .hap.pull import Pull
from .hap.recorder import KEEP_S
from .hap.server import DoorbellServer
from .overlay import InfoCards
from .protect import ProtectAuthError, ProtectClient, ProtectError
from .rings import RingEvent, RingEventType, ring_signal

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomCoordinator

_LOGGER = logging.getLogger(__name__)

# Shown as who unlocked the Door in the Access system log.
ACTOR_ID: Final = "home_assistant_homekit"
ACTOR_NAME: Final = "HomeKit"
QR_URL: Final = "/api/unifi_access_intercom/homekit_qr/{subentry_id}"
# Dark enough for the night picture once the sun is this low (degrees): the
# end of civil twilight. Brightening a dusk picture would wash it out.
DARK_SUN_ELEVATION: Final = -6.0
# After a Ring the yard is probably empty again, the floodlight still on.
EMPTY_AFTER_S: Final = 45.0
# Protect may be down when Home Assistant starts (console update, power cut):
# do not hold up the start for long, ask again later with growing pauses.
PROTECT_START_S: Final = 8.0
RETRY_MIN_S: Final = 30.0
RETRY_MAX_S: Final = 1800.0
# Only tell the owner about a rejected API key after this many tries: the
# console answers 401 for a while when it updates.
AUTH_ATTEMPTS: Final = 3
_FIRMWARE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def motion_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when the own motion detection changes."""
    return f"{DOMAIN}_{entry.entry_id}_motion"


def controller_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when a Home hub or iPhone connects to a doorbell."""
    return f"{DOMAIN}_{entry.entry_id}_homekit_controller"


def learning_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when the night picture may have learned something."""
    return f"{DOMAIN}_{entry.entry_id}_learning"


def persist_file(hass: HomeAssistant, entry_id: str, subentry_id: str) -> str:
    """Path of a doorbell's HAP state (keys and pairings) in ``.storage``."""
    return hass.config.path(
        STORAGE_DIR, f"{DOMAIN}.{entry_id}.homekit.{subentry_id}.state"
    )


def homekit_firmware(raw: str | None) -> str | None:
    """HomeKit wants ``x.y.z``; Access reports e.g. ``v1.2.3.45``."""
    if not raw or not (match := _FIRMWARE.search(raw)):
        return None
    return ".".join(part or "0" for part in match.groups())


def homekit_subentries(
    entry: UnifiAccessIntercomConfigEntry,
) -> list[ConfigSubentry]:
    """Return the entry's HomeKit doorbells."""
    return [s for s in entry.subentries.values() if s.subentry_type == SUBENTRY_HOMEKIT]


def _pull_state(pull: Pull | None) -> dict[str, object]:
    """Diagnostics of a stream that is read all the time."""
    if pull is None:
        return {"running": False}
    return {
        "running": pull.running,
        "flowing": pull.flowing,
        "restarts": pull.restarts,
        "last_error": pull.last_error,
    }


@dataclass(slots=True)
class PairingQr:
    """The QR code of a doorbell's setup, served once per secret."""

    svg: bytes
    secret: str


class HomeKitQrView(HomeAssistantView):
    """Serve a doorbell's setup QR code to the pairing notification."""

    url = QR_URL
    name = "api:unifi_access_intercom:homekit_qr"
    requires_auth = False  # an <img> in a notification carries no token

    async def get(self, request: web.Request, subentry_id: str) -> web.Response:
        """Return the SVG if the secret matches."""
        hass = request.app[KEY_HASS]
        codes: dict[str, PairingQr] = hass.data.setdefault(f"{DOMAIN}_qr", {})
        code = codes.get(subentry_id)
        if code is None or not secrets.compare_digest(
            request.query_string.encode(), code.secret.encode()
        ):
            return web.Response(status=HTTPStatus.FORBIDDEN)
        return web.Response(body=code.svg, content_type="image/svg+xml")


@callback
def async_register_qr_view(hass: HomeAssistant) -> None:
    """Register the QR view once."""
    if not hass.data.get(f"{DOMAIN}_qr_view"):
        hass.data[f"{DOMAIN}_qr_view"] = True
        hass.http.register_view(HomeKitQrView())


@dataclass(slots=True)
class Doorbell:
    """A running HomeKit doorbell."""

    subentry: ConfigSubentry
    server: DoorbellServer
    last_controller: str | None = None

    @property
    def call_target_id(self) -> str:
        """The Call target whose Rings ring it."""
        return str(self.subentry.data[CONF_CALL_TARGET])


class HomeKitDoorbells:
    """Start, feed and stop the entry's HomeKit doorbells."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiAccessIntercomConfigEntry,
        coordinator: UnifiAccessIntercomCoordinator,
    ) -> None:
        """Nothing runs until ``async_start``."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.doorbells: dict[str, Doorbell] = {}
        self.sources: Sources | None = None
        self.motion: MotionDetector | None = None
        self.night: NightView | None = None
        self.day_detail: DayDetail | None = None
        self.info_cards = InfoCards(hass, entry)
        self.camera_id: str | None = None
        self.protect_error: str | None = None
        self._protect: ProtectClient | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._door_open: bool | None = None
        self._prebuffer: TsPrebuffer | None = None
        self._note = coordinator.journal.note("homekit")
        self._retries: dict[str, CALLBACK_TYPE] = {}
        self._protect_failures = 0
        self._stopped = False
        self._outages: set[str] = set()
        self._port_issues: set[str] = set()
        self._target_issues: set[str] = set()

    @property
    def intercom(self) -> Device | None:
        """The Intercom whose camera the doorbells show (one URL per entry)."""
        return site_intercom(self.coordinator)

    @property
    def door(self) -> Door | None:
        """The Door that Intercom releases."""
        intercom = self.intercom
        topology = self.coordinator.data
        return next(
            (
                d
                for d in access_chain_doors(topology)
                if intercom and topology.intercom_of(d) == intercom
            ),
            None,
        )

    def _gain(self) -> float:
        return float(self.entry.options.get(CONF_AUDIO_GAIN, DEFAULT_AUDIO_GAIN))

    async def async_start(self) -> None:
        """Start a server per subentry and subscribe to Rings and Door events."""
        await self.hass.async_add_executor_job(self._remove_orphan_state)
        subentries = homekit_subentries(self.entry)
        url: str | None = self.entry.data.get(CONF_RTSPS_URL)
        ir.async_delete_issue(
            self.hass, DOMAIN, f"homekit_no_camera_{self.entry.entry_id}"
        )
        if not url:
            if subentries:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    f"homekit_no_camera_{self.entry.entry_id}",
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="homekit_no_camera",
                )
            return
        self.sources = Sources(high=url)
        if self.entry.data.get(CONF_PROTECT_API_KEY):
            try:
                async with asyncio.timeout(PROTECT_START_S):
                    await self._async_read_protect(url)
            except TimeoutError:
                self._protect_failed(ProtectError("timeout"))
        else:
            self._delete_issue("protect_key")
        if not subentries and not self._motion_wanted():
            return
        if subentries:
            await self._async_start_encoding()
            self._prebuffer = TsPrebuffer(
                url,
                KEEP_S,
                note=self._note,
                on_outage=partial(self._handle_outage, "buffer"),
            )
            for subentry in subentries:
                await self._async_start_doorbell(subentry)
        self._unsubs += [
            async_dispatcher_connect(
                self.hass, ring_signal(self.entry), self._handle_ring
            ),
            async_dispatcher_connect(
                self.hass, access_signal(self.entry), self._handle_access
            ),
            async_dispatcher_connect(
                self.hass, call_targets_signal(self.entry), self._handle_call_targets
            ),
            self.coordinator.async_add_listener(self._handle_topology),
        ]
        self._handle_topology()
        self._handle_call_targets()
        if self._motion_wanted():
            self.motion = MotionDetector(
                self._motion_source,
                self._handle_motion,
                sensitivity=int(
                    self.entry.options.get(
                        CONF_MOTION_SENSITIVITY, DEFAULT_MOTION_SENSITIVITY
                    )
                ),
                note=self._note,
                on_outage=partial(self._handle_outage, "motion"),
            )
            self.motion.start()

    async def _async_start_encoding(self) -> None:
        """Get ready for the night picture and for info cards by day."""
        night = bool(self.entry.options.get(CONF_NIGHT_PICTURE, False))
        by_day = self.info_cards.layout.encodes_by_day
        if night or by_day:
            self.night = NightView(self._is_dark, night=night, always=by_day)
            self.entry.async_create_background_task(
                self.hass, self.night.probe(), "homekit video encoder probe"
            )
        if night:
            self.day_detail = DayDetail(
                self.hass,
                self.entry.entry_id,
                self._sun_elevation,
                self._take_picture,
                partial(async_dispatcher_send, self.hass, learning_signal(self.entry)),
            )
            await self.day_detail.async_start()

    def _sun_elevation(self) -> float:
        """Degrees of the sun above the horizon at Home Assistant's location."""
        observer = sun.get_astral_observer(self.hass)
        return float(elevation(observer, dt_util.utcnow()))

    def _is_dark(self) -> bool:
        return self._sun_elevation() < DARK_SUN_ELEVATION

    async def _take_picture(self, height: int) -> tuple[bytes, bool]:
        """Take a preview for the scene; all doorbells show the same camera."""
        doorbell = next(iter(self.doorbells.values()), None)
        if doorbell is None:
            msg = "no doorbell is running"
            raise SnapshotError(msg)
        return await doorbell.server.accessory.async_take_picture(height)

    def _motion_wanted(self) -> bool:
        return bool(self.entry.options.get(CONF_MOTION_DETECTION, False))

    def _motion_source(self) -> str:
        """Return the smallest channel known now."""
        assert self.sources is not None  # noqa: S101 - set before motion starts
        return self.sources.low or self.sources.medium or self.sources.high

    # ----------------------------------------------------- self-recovery ---

    def _retry(self, what: str, failures: int, action: Callable[[], object]) -> None:
        """Call ``action`` (a coroutine function) later, longer each time."""
        if self._stopped:
            return
        delay = min(RETRY_MIN_S * 2 ** min(failures, 10), RETRY_MAX_S)

        async def run(_now: datetime) -> None:
            self._retries.pop(what, None)
            await action()  # type: ignore[misc]

        if (cancel := self._retries.pop(what, None)) is not None:
            cancel()
        self._retries[what] = async_call_later(self.hass, delay, run)

    def _issue_id(self, key: str) -> str:
        return f"{key}_{self.entry.entry_id}"

    def _create_issue(self, key: str, **placeholders: str) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(key),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders=placeholders or None,
        )

    def _delete_issue(self, key: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(key))

    @callback
    def _handle_outage(self, what: str, reason: str | None) -> None:
        """Tell the owner when the camera stream stays away, or is back."""
        if reason is None:
            self._outages.discard(what)
            if not self._outages:
                self._delete_issue("stream_lost")
            return
        self._outages.add(what)
        self._create_issue("stream_lost", reason=reason)

    async def _async_read_protect(self, url: str) -> None:
        """Find the Intercom in Protect: camera id and its other channels."""
        intercom = self.intercom
        if intercom is None:
            return
        protect = ProtectClient(
            async_get_clientsession(
                self.hass, verify_ssl=self.entry.data[CONF_VERIFY_SSL]
            ),
            self.entry.data[CONF_HOST],
            self.entry.data[CONF_PROTECT_API_KEY],
        )
        try:
            camera_id = await protect.find_camera(
                serial_number(intercom) or intercom.id
            )
            streams = await protect.rtsps_streams(camera_id) if camera_id else {}
        except ProtectError as err:
            self._protect_failed(err)
            return
        self._protect_failures = 0
        self._delete_issue("protect_key")
        if camera_id is None:
            self.protect_error = "intercom_not_found"
            self._note("Protect does not list the Intercom")
            return
        self.protect_error = None
        self._protect = protect
        self.camera_id = camera_id
        channels: dict[str, str] = {}
        for channel, raw in streams.items():
            try:
                channels[channel] = normalize_stream_url(raw)
            except InvalidStreamError:
                continue
        before = self.sources
        self.sources = Sources(
            high=url, medium=channels.get("medium"), low=channels.get("low")
        )
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.sources = self.sources
        self._note(f"Protect lists the Intercom, channels: {', '.join(channels)}")
        if self.motion is not None and self.sources != before:
            # Go on with the small channel.
            await self.motion.stop()
            self.motion.start()

    def _protect_failed(self, err: ProtectError) -> None:
        """Go on without Protect for now and ask again later."""
        if self._protect_failures == 0:
            _LOGGER.warning(
                "Protect API: %s; Talkback and the small channels are off until it "
                "answers",
                err,
            )
        self._note(f"Protect API failed: {err.kind}")
        self.protect_error = type(err).__name__
        self._protect_failures += 1
        if (
            isinstance(err, ProtectAuthError)
            and self._protect_failures >= AUTH_ATTEMPTS
        ):
            self._create_issue("protect_key")
        self._retry(
            "protect",
            self._protect_failures - 1,
            partial(self._async_read_protect, self.entry.data[CONF_RTSPS_URL]),
        )

    async def _async_start_doorbell(
        self, subentry: ConfigSubentry, failures: int = 0
    ) -> None:
        """Serve one doorbell; if its port is taken, try again later."""
        assert self.sources is not None  # noqa: S101
        intercom = self.intercom
        subentry_id = subentry.subentry_id
        port = int(subentry.data[CONF_HOMEKIT_PORT])
        has_lock = bool(subentry.data.get(CONF_HOMEKIT_LOCK, True))
        has_protect = bool(self.entry.data.get(CONF_PROTECT_API_KEY))
        hooks = DoorbellHooks(
            unlock=self._unlock if has_lock else None,
            open_talkback=self._talkback if has_protect else None,
            fetch_image=self.async_fetch_image if has_protect else None,
            gain_db=self._gain,
            crop=partial(entry_crop, self.entry),
            cards=self.info_cards.cards,
            night=self.night,
            scene=lambda: self.day_detail.scene if self.day_detail else None,
            on_controller=partial(self._handle_controller, subentry_id),
            note=self._note,
        )
        server = DoorbellServer(
            name=subentry.title,
            sources=self.sources,
            address=await network.async_get_source_ip(self.hass),
            port=port,
            persist_file=persist_file(self.hass, self.entry.entry_id, subentry_id),
            hooks=hooks,
            lock=has_lock,
            info=AccessoryInfo(
                manufacturer=MANUFACTURER,
                model=intercom.model if intercom else None,
                serial_number=serial_number(intercom) if intercom else None,
                firmware_revision=homekit_firmware(
                    self.coordinator.firmware.get(intercom.id) if intercom else None
                ),
            ),
            loop=self.hass.loop,
            on_pairing_changed=partial(self._handle_pairing_changed, subentry_id),
            async_zeroconf_instance=await zeroconf.async_get_async_instance(self.hass),
            zeroconf_server=f"{DOMAIN}-{subentry_id}-hap.local.",
            prebuffer=self._prebuffer,
            loader=await self.hass.async_add_executor_job(get_loader),
        )
        await self.hass.async_add_executor_job(server.setup)
        try:
            await server.async_start()
        except OSError as err:
            if failures == 0:
                _LOGGER.error(  # noqa: TRY400 - the reason is enough
                    "HomeKit doorbell %s could not listen on port %s: %s",
                    subentry.title,
                    port,
                    err,
                )
            self._note(f"HomeKit port {port} is in use")
            self._port_issues.add(subentry_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"homekit_port_{subentry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="homekit_port",
                translation_placeholders={"name": subentry.title, "port": str(port)},
            )
            self._retry(
                subentry_id,
                failures,
                partial(self._async_start_doorbell, subentry, failures + 1),
            )
            return
        self._clear_port_issues(subentry_id)
        self.doorbells[subentry_id] = Doorbell(subentry, server)
        # Hubs reconnect while the start still waits for mDNS.
        if address := server.accessory.status.last_controller_address:
            self._handle_controller(subentry_id, address)
        self._handle_pairing(subentry_id, paired=server.paired)
        if failures:
            self._note("HomeKit doorbell started late")
            self._handle_topology()

    def _clear_port_issues(self, *subentry_ids: str) -> None:
        for subentry_id in subentry_ids:
            self._port_issues.discard(subentry_id)
            ir.async_delete_issue(self.hass, DOMAIN, f"homekit_port_{subentry_id}")

    def _clear_target_issues(self, *subentry_ids: str) -> None:
        for subentry_id in subentry_ids:
            self._target_issues.discard(subentry_id)
            ir.async_delete_issue(self.hass, DOMAIN, f"homekit_target_{subentry_id}")

    async def async_stop(self) -> None:
        """Stop everything; state files stay (idempotent)."""
        self._stopped = True
        for unsub in (*self._unsubs, *self._retries.values()):
            unsub()
        self._unsubs.clear()
        self._retries.clear()
        self._clear_port_issues(*list(self._port_issues))
        self._clear_target_issues(*list(self._target_issues))
        if self.day_detail is not None:
            self.day_detail.async_stop()
        if self.motion is not None:
            await self.motion.stop()
            self.motion = None
        doorbells = list(self.doorbells.values())
        self.doorbells.clear()
        results = await asyncio.gather(
            *(doorbell.server.async_stop() for doorbell in doorbells),
            return_exceptions=True,
        )
        for error in results:
            if isinstance(error, BaseException):
                _LOGGER.warning("HomeKit doorbell did not stop cleanly: %r", error)

    def _remove_orphan_state(self) -> None:
        """Delete state files of doorbells that were removed (in an executor)."""
        Path(self.hass.config.path(STORAGE_DIR)).mkdir(parents=True, exist_ok=True)
        keep = {s.subentry_id for s in homekit_subentries(self.entry)}
        prefix = f"{DOMAIN}.{self.entry.entry_id}.homekit."
        for path in Path(self.hass.config.path(STORAGE_DIR)).glob(f"{prefix}*.state"):
            if path.name.removeprefix(prefix).removesuffix(".state") not in keep:
                path.unlink(missing_ok=True)
        if not self.entry.options.get(CONF_NIGHT_PICTURE, False):
            scene_file(self.hass, self.entry.entry_id).unlink(missing_ok=True)

    # ------------------------------------------------------------ events ---

    @callback
    def _handle_ring(self, event: RingEvent) -> None:
        if event.type is not RingEventType.RING:
            return
        self._look_afterwards(EMPTY_AFTER_S)
        for doorbell in self.doorbells.values():
            if doorbell.call_target_id == event.call_target_id:
                doorbell.server.accessory.ring()

    @callback
    def _handle_call_targets(self) -> None:
        """Tell the owner about doorbells whose Call target is gone.

        They keep running, so the pairing and the recordings stay.
        """
        if not self.coordinator.data.intercoms:
            return
        for subentry in homekit_subentries(self.entry):
            subentry_id = subentry.subentry_id
            if subentry.data[CONF_CALL_TARGET] in self.coordinator.call_targets:
                self._clear_target_issues(subentry_id)
                continue
            self._target_issues.add(subentry_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"homekit_target_{subentry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="homekit_target",
                translation_placeholders={"name": subentry.title},
            )

    @callback
    def _handle_access(self, entry: AccessLogEntry) -> None:
        """Someone used the Door: count it as motion at the door."""
        door = self.door
        if door is None or entry.door_id != door.id:
            return
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.pulse_motion("door")

    @callback
    def _handle_topology(self) -> None:
        """Follow the Door: lock state on the tile, opening as motion."""
        door = self.door
        if door is None:
            return
        opened = door.is_open is True and self._door_open is False
        self._door_open = door.is_open
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.set_door_locked(door.is_locked)
            if opened:
                doorbell.server.accessory.pulse_motion("door")

    @callback
    def _handle_motion(self, motion: bool) -> None:  # noqa: FBT001
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.set_motion("detector", motion)
        async_dispatcher_send(self.hass, motion_signal(self.entry), motion)
        if not motion:
            self._look_afterwards(0)

    @callback
    def _look_afterwards(self, delay: float) -> None:
        if self.day_detail is not None:
            self.day_detail.async_look_afterwards(delay)

    @callback
    def _handle_controller(self, subentry_id: str, address: str) -> None:
        if (doorbell := self.doorbells.get(subentry_id)) is not None:
            doorbell.last_controller = address
        async_dispatcher_send(self.hass, controller_signal(self.entry), subentry_id)

    @callback
    def _handle_pairing_changed(self, subentry_id: str, paired: bool) -> None:  # noqa: FBT001
        self._handle_pairing(subentry_id, paired=paired)

    @callback
    def _handle_pairing(self, subentry_id: str, *, paired: bool) -> None:
        """Show the setup code until paired; dismiss it once paired."""
        notification_id = f"{DOMAIN}_homekit_{subentry_id}"
        codes: dict[str, PairingQr] = self.hass.data.setdefault(f"{DOMAIN}_qr", {})
        doorbell = self.doorbells.get(subentry_id)
        if paired or doorbell is None:
            codes.pop(subentry_id, None)
            persistent_notification.async_dismiss(self.hass, notification_id)
            return
        server = doorbell.server
        buffer = io.BytesIO()
        code = pyqrcode.create(server.setup_uri)  # type: ignore[no-untyped-call]
        code.svg(buffer, scale=5, module_color="#000", background="#FFF")
        secret = secrets.token_hex(32)
        codes[subentry_id] = PairingQr(buffer.getvalue(), secret)
        url = QR_URL.format(subentry_id=subentry_id)
        persistent_notification.async_create(
            self.hass,
            (
                f"Add **{doorbell.subentry.title}** in the Home app: scan the "
                "QR code or enter this code.\n"
                f"### {server.pincode}\n"
                f"![QR code]({url}?{secret})"
            ),
            "HomeKit doorbell",
            notification_id,
        )

    # ------------------------------------------------------------- hooks ---

    async def _unlock(self) -> None:
        door = self.door
        if door is None:
            msg = "no Door at this Intercom"
            raise RuntimeError(msg)
        try:
            await self.coordinator.client.unlock_door(
                door.id, actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        except UnifiAccessError:
            _LOGGER.warning("HomeKit could not unlock the Door", exc_info=True)
            raise

    async def _talkback(self) -> tuple[str, int]:
        if self._protect is None or self.camera_id is None:
            msg = "Protect has not answered yet"
            raise ProtectError(msg)
        target = await self._protect.talkback(self.camera_id)
        self._note("Talkback session opened")
        return target

    async def async_fetch_image(self) -> bytes:
        """Return the whole current picture from Protect."""
        if self._protect is None or self.camera_id is None:
            msg = "Protect has not answered yet"
            raise ProtectError(msg)
        return await self._protect.snapshot(self.camera_id)

    # ------------------------------------------------------- diagnostics ---

    def _scene_state(self) -> dict[str, object] | None:
        """How much is known about the camera's view, never what."""
        if self.day_detail is None:
            return None
        scene = self.day_detail.scene
        return {
            "days": scene.days,
            "nights": scene.nights,
            "lights": scene.lights,
            "ready": scene.ready,
            "stage": self.day_detail.stage,
            "pictures": scene.pictures,
        }

    def as_diagnostics(self) -> dict[str, object]:
        """State of the doorbells, without codes, keys or addresses."""
        now = dt_util.utcnow().timestamp()
        sources = self.sources
        doorbells = []
        for doorbell in self.doorbells.values():
            acc = doorbell.server.accessory
            status = acc.status
            doorbells.append(
                {
                    "paired": doorbell.server.paired,
                    "port": doorbell.subentry.data[CONF_HOMEKIT_PORT],
                    "lock": bool(doorbell.subentry.data.get(CONF_HOMEKIT_LOCK, True)),
                    "last_controller_seconds_ago": (
                        round(now - status.last_controller_at)
                        if status.last_controller_at
                        else None
                    ),
                    "rings": status.rings,
                    "rings_redelivered": status.rings_redelivered,
                    "rings_undelivered": status.rings_undelivered,
                    "live_sessions": status.live_sessions,
                    "live_failed": status.live_failed,
                    "live_abandoned": status.live_abandoned,
                    "last_live": (
                        status.last_live.facts() if status.last_live else None
                    ),
                    "snapshots": status.snapshots,
                    "snapshots_failed": status.snapshots_failed,
                    "snapshots_stale": status.snapshots_stale,
                    "snapshot_sizes": dict(status.snapshot_sizes),
                    "talkback_packets": status.talkback_packets,
                    "motion_sources": sorted(status.motion_sources),
                    "recording_armed": acc.recorder.armed,
                    "recordings": acc.recorder.recordings,
                    "last_recording": acc.recorder.last_recording,
                }
            )
        return {
            "channels": {
                "high": bool(sources and sources.high),
                "medium": bool(sources and sources.medium),
                "low": bool(sources and sources.low),
            },
            "protect_api_key": bool(self.entry.data.get(CONF_PROTECT_API_KEY)),
            "protect_camera_found": self.camera_id is not None,
            "protect_error": self.protect_error,
            "motion_detection": self.motion is not None,
            "night_picture": (
                {
                    "dark": self._is_dark(),
                    "active": self.night.active,
                    "hardware_encoder": self.night.hardware,
                    # Tried only if info cards are wanted by day.
                    "video_chip": self.night.chip,
                    "views": self.night.views,
                    "failures": self.night.failures,
                    "day_detail": self._scene_state(),
                }
                if self.night
                else None
            ),
            "info_cards": self.info_cards.layout.as_dict(),
            "motion_frames": self.motion.frames if self.motion else 0,
            "motion_stream": _pull_state(self.motion.pull if self.motion else None),
            "video_buffer": {
                **_pull_state(self._prebuffer.pull if self._prebuffer else None),
                "bytes": self._prebuffer.size if self._prebuffer else 0,
            },
            "doorbells": doorbells,
        }
