"""HomeKit doorbells: one HAP accessory server per synced Call target.

Each ``homekit_doorbell`` subentry gets its own server (ADR 0004, 0005).
This module wires the HA-free ``hap`` package to the integration: Rings of
the Call target ring it, Door events and the own motion detector count as
motion for HKSV, the lock unlocks the Door through Access, Talkback goes to
Protect when an API key is set, and a notification shows the setup code
until a Home is paired.
"""

from __future__ import annotations

import io
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pyqrcode
from aiohttp import web
from homeassistant.components import network, persistent_notification, zeroconf
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import sun
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.util import dt as dt_util
from unifi_access_intercom import AccessLogEntry, Device, Door, UnifiAccessError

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
from .entity import access_chain_doors, serial_number, site_intercom
from .hap.accessory import AccessoryInfo, DoorbellHooks
from .hap.ffmpeg import Sources
from .hap.motion import MotionDetector
from .hap.night import NightView
from .hap.server import DoorbellServer
from .protect import ProtectClient, ProtectError
from .rings import RingEvent, RingEventType, ring_signal

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomCoordinator

_LOGGER = logging.getLogger(__name__)

# Shown as who unlocked the Door in the Access system log.
ACTOR_ID: Final = "home_assistant_homekit"
ACTOR_NAME: Final = "HomeKit"
QR_URL: Final = "/api/unifi_access_intercom/homekit_qr/{subentry_id}"
# Mean grey level below which the picture itself counts as dark. The door at
# night measured about 10; daylight is far above.
DARK_BRIGHTNESS: Final = 45.0
_FIRMWARE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def motion_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when the own motion detection changes."""
    return f"{DOMAIN}_{entry.entry_id}_motion"


def controller_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when a Home hub or iPhone connects to a doorbell."""
    return f"{DOMAIN}_{entry.entry_id}_homekit_controller"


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
            request.query_string, code.secret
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
        self.camera_id: str | None = None
        self.protect_error: str | None = None
        self._protect: ProtectClient | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._door_open: bool | None = None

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
        await self._async_read_protect(url)
        if not subentries and not self._motion_wanted():
            return
        assert self.sources is not None  # noqa: S101 - set above
        if subentries:
            if self.entry.options.get(CONF_NIGHT_PICTURE, False):
                self.night = NightView(self._is_dark)
                self.entry.async_create_background_task(
                    self.hass, self.night.probe(), "homekit night picture probe"
                )
            address = await network.async_get_source_ip(self.hass)
            async_zc = await zeroconf.async_get_async_instance(self.hass)
            for subentry in subentries:
                await self._async_start_doorbell(subentry, address, async_zc)
        self._unsubs += [
            async_dispatcher_connect(
                self.hass, ring_signal(self.entry), self._handle_ring
            ),
            async_dispatcher_connect(
                self.hass, access_signal(self.entry), self._handle_access
            ),
            self.coordinator.async_add_listener(self._handle_topology),
        ]
        self._handle_topology()
        if self._motion_wanted():
            self.motion = MotionDetector(
                self.sources.low or self.sources.medium or self.sources.high,
                self._handle_motion,
                sensitivity=int(
                    self.entry.options.get(
                        CONF_MOTION_SENSITIVITY, DEFAULT_MOTION_SENSITIVITY
                    )
                ),
            )
            self.motion.start()

    def _is_dark(self) -> bool:
        """Whether the picture is dark; without own motion detection, the sun."""
        brightness = self.motion.brightness if self.motion else None
        if brightness is not None:
            return brightness < DARK_BRIGHTNESS
        return not sun.is_up(self.hass)

    def _motion_wanted(self) -> bool:
        return bool(self.entry.options.get(CONF_MOTION_DETECTION, False))

    async def _async_read_protect(self, url: str) -> None:
        """Find the Intercom in Protect: camera id and its other channels."""
        self.sources = Sources(high=url)
        key: str | None = self.entry.data.get(CONF_PROTECT_API_KEY)
        intercom = self.intercom
        if not key or intercom is None:
            return
        self._protect = ProtectClient(
            async_get_clientsession(
                self.hass, verify_ssl=self.entry.data[CONF_VERIFY_SSL]
            ),
            self.entry.data[CONF_HOST],
            key,
        )
        try:
            self.camera_id = await self._protect.find_camera(
                serial_number(intercom) or intercom.id
            )
            if self.camera_id is None:
                self.protect_error = "intercom_not_found"
                return
            streams = await self._protect.rtsps_streams(self.camera_id)
        except ProtectError as err:
            self.protect_error = type(err).__name__
            _LOGGER.warning("Protect API: %s", err)
            return
        channels: dict[str, str] = {}
        for channel, raw in streams.items():
            try:
                channels[channel] = normalize_stream_url(raw)
            except InvalidStreamError:
                continue
        self.sources = Sources(
            high=url, medium=channels.get("medium"), low=channels.get("low")
        )

    async def _async_start_doorbell(
        self,
        subentry: ConfigSubentry,
        address: str,
        async_zc: zeroconf.HaAsyncZeroconf,
    ) -> None:
        assert self.sources is not None  # noqa: S101
        intercom = self.intercom
        subentry_id = subentry.subentry_id
        has_lock = bool(subentry.data.get(CONF_HOMEKIT_LOCK, True))
        hooks = DoorbellHooks(
            unlock=self._unlock if has_lock else None,
            open_talkback=self._talkback if self.camera_id else None,
            gain_db=self._gain,
            night=self.night,
            on_controller=partial(self._handle_controller, subentry_id),
        )
        server = DoorbellServer(
            name=subentry.title,
            sources=self.sources,
            address=address,
            port=int(subentry.data[CONF_HOMEKIT_PORT]),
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
            async_zeroconf_instance=async_zc,
            zeroconf_server=f"{DOMAIN}-{subentry_id}-hap.local.",
        )
        await self.hass.async_add_executor_job(server.setup)
        try:
            await server.async_start()
        except OSError as err:
            _LOGGER.error(  # noqa: TRY400 - the reason is enough
                "HomeKit doorbell %s could not listen on port %s: %s",
                subentry.title,
                subentry.data[CONF_HOMEKIT_PORT],
                err,
            )
            return
        self.doorbells[subentry_id] = Doorbell(subentry, server)
        self._handle_pairing(subentry_id, paired=server.paired)

    async def async_stop(self) -> None:
        """Stop everything; state files stay."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self.motion is not None:
            await self.motion.stop()
            self.motion = None
        for doorbell in self.doorbells.values():
            await doorbell.server.async_stop()
        self.doorbells.clear()

    def _remove_orphan_state(self) -> None:
        """Delete state files of doorbells that were removed (in an executor)."""
        Path(self.hass.config.path(STORAGE_DIR)).mkdir(parents=True, exist_ok=True)
        keep = {s.subentry_id for s in homekit_subentries(self.entry)}
        prefix = f"{DOMAIN}.{self.entry.entry_id}.homekit."
        for path in Path(self.hass.config.path(STORAGE_DIR)).glob(f"{prefix}*.state"):
            if path.name.removeprefix(prefix).removesuffix(".state") not in keep:
                path.unlink(missing_ok=True)

    # ------------------------------------------------------------ events ---

    @callback
    def _handle_ring(self, event: RingEvent) -> None:
        if event.type is not RingEventType.RING:
            return
        for doorbell in self.doorbells.values():
            if doorbell.call_target_id == event.call_target_id:
                doorbell.server.accessory.ring()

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
        assert self._protect is not None  # noqa: S101 - hook set only with it
        assert self.camera_id is not None  # noqa: S101
        return await self._protect.talkback(self.camera_id)

    # ------------------------------------------------------- diagnostics ---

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
                    "live_sessions": status.live_sessions,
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
                    "views": self.night.views,
                    "failures": self.night.failures,
                }
                if self.night
                else None
            ),
            "motion_frames": self.motion.frames if self.motion else 0,
            "doorbells": doorbells,
        }
