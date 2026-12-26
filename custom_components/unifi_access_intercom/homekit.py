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
from datetime import datetime, timedelta
from functools import partial
from http import HTTPStatus
from ipaddress import ip_interface
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pyqrcode
from aiohttp import web
from astral.sun import elevation
from homeassistant.components import network, persistent_notification, zeroconf
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import sun
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import STORAGE_DIR, Store
from homeassistant.util import dt as dt_util
from pyhap.loader import get_loader
from unifi_access_intercom import (
    AccessLogEntry,
    Device,
    Door,
    LockRuleType,
    UnifiAccessError,
)

from .call_targets import call_targets_signal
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
    CONF_RECORDING_LEAD,
    CONF_RTSPS_URL,
    DEFAULT_AUDIO_GAIN,
    DEFAULT_MOTION_HOLD,
    DEFAULT_MOTION_SENSITIVITY,
    DEFAULT_RECORDING_LEAD,
    DOMAIN,
    MANUFACTURER,
    SUBENTRY_HOMEKIT,
)
from .coordinator import UnifiAccessIntercomConfigEntry, access_signal
from .crop import entry_crop
from .day_detail import DayDetail, scene_file
from .entity import access_chain_doors, serial_number, site_intercom
from .hap.accessory import AccessoryInfo, DoorbellHooks
from .hap.camera_picture import CameraPicture
from .hap.chip import free_mb
from .hap.encoder_slot import EncoderSlot
from .hap.look import NEUTRAL, Look
from .hap.motion import MotionDetector
from .hap.prebuffer import TsPrebuffer
from .hap.pull import Pull
from .hap.quality import LiveQuality, Quality, is_outside
from .hap.recorder import keep_s
from .hap.server import DoorbellServer
from .hap.zones import Alert
from .motion_zones import entry_motion_setup
from .overlay import InfoCards
from .picture_look import PictureLook, entry_settings
from .protect import ProtectError
from .protect_camera import ProtectCamera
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
# In the dark so many seconds of the medium channel are kept: enough for a
# keyframe, which comes every 5 s or so. And how often to look whether it is dark.
NIGHT_KEEP_S: Final = 12.0
NIGHT_CHECK: Final = timedelta(minutes=1)
# After a Ring the yard is probably empty again, the floodlight still on.
EMPTY_AFTER_S: Final = 45.0
# A doorbell whose port is taken is started again, with growing pauses.
RETRY_MIN_S: Final = 30.0
RETRY_MAX_S: Final = 1800.0
# Motion rings no more often than this.
MOTION_RING_S: Final = 60.0
# Protect is asked at most this often for the status light Apple Home shows.
STATUS_LIGHT_S: Final = 30.0
# Names in Apple Home; there the owner can change them.
DOOR_NAMES: Final = {
    "en": ("Keep unlocked", "Door contact"),
    "de": ("Tür offen halten", "Türkontakt"),
}
_FIRMWARE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def motion_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when the own motion detection changes."""
    return f"{DOMAIN}_{entry.entry_id}_motion"


def alert_signal(entry: UnifiAccessIntercomConfigEntry) -> str:
    """Dispatcher signal sent when motion begins that shall fire an event."""
    return f"{DOMAIN}_{entry.entry_id}_motion_alert"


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


def settings_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Where it is kept what was set in the camera's settings in Apple Home."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.homekit.settings")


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
        # Every still picture; there as soon as the owner gave a stream URL.
        self.pictures: CameraPicture | None = None
        self.motion: MotionDetector | None = None
        self._motion_rang: float | None = None
        self.encoder: EncoderSlot | None = None
        self.day_detail: DayDetail | None = None
        self.look: PictureLook | None = None
        self.info_cards = InfoCards(hass, entry)
        self._unsubs: list[Callable[[], None]] = []
        self._door_open: bool | None = None
        self._settings = settings_store(hass, entry.entry_id)
        self._night_off = False
        self._muted: set[str] = set()
        self._status_light_at = float("-inf")
        self._prebuffer: TsPrebuffer | None = None
        self._night_buffer: TsPrebuffer | None = None
        self._note = coordinator.journal.note("homekit")
        self.protect = ProtectCamera(
            hass, entry, self._camera_mac, self._handle_channels, self._note
        )
        self._retries: dict[str, CALLBACK_TYPE] = {}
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
        if subentries:
            self._prebuffer = TsPrebuffer(
                url,
                keep_s(self._lead_s),
                note=self._note,
                on_outage=partial(self._handle_outage, "buffer"),
            )
            if self.entry.options.get(CONF_NIGHT_PICTURE, False):
                self._night_buffer = TsPrebuffer(
                    lambda: self.protect.sources.medium or url,
                    NIGHT_KEEP_S,
                    prompt=True,
                    name="Night video buffer",
                    note=self._note,
                )
                self._unsubs.append(
                    async_track_time_interval(
                        self.hass, self._async_follow_night, NIGHT_CHECK
                    )
                )
        stored = await self._settings.async_load() or {}
        self._night_off = bool(stored.get("night_off"))
        self._muted = set(stored.get("muted", ())) & {
            subentry.subentry_id for subentry in subentries
        }
        self.pictures = self._camera_picture()
        self.look = PictureLook(
            self.hass,
            entry_settings(self.entry),
            self._is_dark,
            self.pictures.to_learn_from,
            night_filter=bool(subentries)
            and bool(self.entry.options.get(CONF_NIGHT_PICTURE, False)),
            night_live=self._night_live,
            door=entry_crop(self.entry),
        )
        self._unsubs.append(
            async_dispatcher_connect(
                self.hass, ring_signal(self.entry), self._handle_ring
            )
        )
        await self.protect.async_start()
        if not subentries and not self._motion_wanted():
            return
        if subentries:
            self.look.async_start()
            await self._async_start_encoding(self.pictures)
            for subentry in subentries:
                await self._async_start_doorbell(subentry)
        self._unsubs += [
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
                hold_s=float(
                    self.entry.options.get(CONF_MOTION_HOLD, DEFAULT_MOTION_HOLD)
                ),
                setup=entry_motion_setup(self.entry),
                on_alert=self._handle_alert,
                note=self._note,
                on_outage=partial(self._handle_outage, "motion"),
            )
            self.motion.start()

    @property
    def _lead_s(self) -> float:
        return float(
            self.entry.options.get(CONF_RECORDING_LEAD, DEFAULT_RECORDING_LEAD)
        )

    def _camera_picture(self) -> CameraPicture:
        return CameraPicture(
            lambda: self.protect.sources,
            prebuffer=self._prebuffer,
            night_buffer=self._night_buffer,
            fetch=self.protect.snapshot if self.protect.configured else None,
            fetch_small=self.protect.small_snapshot
            if self.protect.configured
            else None,
            dark=self._night_now,
            night_live=self._night_live,
            scene=lambda: self.day_detail.scene if self.day_detail else None,
            crop=partial(entry_crop, self.entry),
            cards=self.info_cards.cards,
            look=self._look_now,
        )

    async def _async_live_quality(self) -> LiveQuality:
        options = self.entry.options
        networks = [
            ip_interface(f"{ip['address']}/{ip['network_prefix']}").network
            for adapter in await network.async_get_adapters(self.hass)
            for ip in (*adapter["ipv4"], *adapter["ipv6"])
        ]
        return LiveQuality(
            Quality(options.get(CONF_LIVE_QUALITY, Quality.AUTO)),
            Quality(options.get(CONF_LIVE_QUALITY_AWAY, Quality.AUTO)),
            others_away=bool(options.get(CONF_LIVE_OTHERS_AWAY, False)),
            is_other=partial(is_outside, networks),
        )

    def _look_now(self) -> Look:
        return self.look.now() if self.look else NEUTRAL

    async def _async_start_encoding(self, pictures: CameraPicture) -> None:
        """Get ready for the night picture and for info cards by day."""
        night = bool(self.entry.options.get(CONF_NIGHT_PICTURE, False))
        by_day = self.info_cards.layout.encodes_by_day
        look = self.look is not None and self.look.settings.wanted
        if night or by_day or look:
            self.encoder = EncoderSlot(
                self._is_dark, night=night, always=by_day, look=look
            )
            self.entry.async_create_background_task(
                self.hass, self.encoder.probe(), "homekit video encoder probe"
            )
        if night and self.encoder is not None:
            self.encoder.night_off = self._night_off
            self.day_detail = DayDetail(
                self.hass,
                self.entry.entry_id,
                self._sun_elevation,
                pictures.to_learn_from,
                partial(async_dispatcher_send, self.hass, learning_signal(self.entry)),
                night_live=self._night_live,
            )
            await self.day_detail.async_start()

    def _sun_elevation(self) -> float:
        """Degrees of the sun above the horizon at Home Assistant's location."""
        observer = sun.get_astral_observer(self.hass)
        return float(elevation(observer, dt_util.utcnow()))

    def _is_dark(self) -> bool:
        return self._sun_elevation() < DARK_SUN_ELEVATION

    def _night_now(self) -> bool:
        """Whether pictures get the night look now."""
        return self.encoder is not None and self.encoder.dark

    @callback
    def _set_night_vision(self, on: bool) -> None:  # noqa: FBT001
        """Follow the night vision setting of one doorbell, for all of them.

        A live view that runs stays as it is.
        """
        self._night_off = not on
        if self.encoder is not None:
            self.encoder.night_off = self._night_off
        self._save_settings()
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.set_night_vision(on)

    @callback
    def _set_muted(self, subentry_id: str, muted: bool) -> None:  # noqa: FBT001
        """Remember whether a doorbell is silenced; it obeys by itself."""
        if muted:
            self._muted.add(subentry_id)
        else:
            self._muted.discard(subentry_id)
        self._save_settings()

    async def _set_status_light(self, on: bool) -> None:  # noqa: FBT001
        """Switch the Intercom's status light for Apple Home."""
        try:
            await self.protect.set_status_light(on)
        except ProtectError as err:
            _LOGGER.warning("HomeKit could not switch the status light: %s", err)
            raise
        self._show_status_light()

    @callback
    def _show_status_light(self) -> None:
        if (on := self.protect.status_light) is not None:
            for doorbell in self.doorbells.values():
                doorbell.server.accessory.set_status_light(on)

    @callback
    def _status_light_read(self) -> None:
        """Look whether the setting was changed in UniFi, once in a while."""
        now = self.hass.loop.time()
        if now - self._status_light_at < STATUS_LIGHT_S:
            return
        self._status_light_at = now
        self.entry.async_create_background_task(
            self.hass, self._async_read_status_light(), "homekit status light"
        )

    async def _async_read_status_light(self) -> None:
        try:
            await self.protect.read_status_light()
        except ProtectError:
            return  # the last known value stays
        self._show_status_light()

    def _save_settings(self) -> None:
        self._settings.async_delay_save(
            lambda: {"night_off": self._night_off, "muted": sorted(self._muted)}, 1
        )

    def _night_live(self) -> bool:
        """Whether somebody watches the night picture, which takes most of the CPU."""
        return self.encoder is not None and self.encoder.active and self.encoder.dark

    async def _async_follow_night(self, _now: datetime | None = None) -> None:
        """Keep the last seconds of the medium channel ready while it is dark.

        The night picture is made of it, live and in previews. Only where the
        other video buffer runs too: that is, while the hub records.
        """
        buffer, day = self._night_buffer, self._prebuffer
        if buffer is None or day is None:
            return
        if day.running and self.protect.sources.medium and self._night_now():
            buffer.start()
        elif not buffer.pull.watched:  # a live view goes on until it ends
            await buffer.stop()

    def _motion_wanted(self) -> bool:
        return bool(self.entry.options.get(CONF_MOTION_DETECTION, False))

    def _motion_source(self) -> str:
        """Return the smallest channel known now."""
        sources = self.protect.sources
        return sources.low or sources.medium or sources.high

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

    def _camera_mac(self) -> str | None:
        """Return what Protect knows the Intercom by."""
        intercom = self.intercom
        return (serial_number(intercom) or intercom.id) if intercom else None

    async def _handle_channels(self) -> None:
        """Go on with the small channel; the doorbells ask by themselves."""
        if self.motion is not None:
            await self.motion.stop()
            self.motion.start()

    async def _async_start_doorbell(
        self, subentry: ConfigSubentry, failures: int = 0
    ) -> None:
        """Serve one doorbell; if its port is taken, try again later."""
        assert self.pictures is not None  # noqa: S101
        intercom = self.intercom
        subentry_id = subentry.subentry_id
        port = int(subentry.data[CONF_HOMEKIT_PORT])
        has_lock = bool(subentry.data.get(CONF_HOMEKIT_LOCK, True))
        hold_name, contact_name = DOOR_NAMES.get(
            self.hass.config.language, DOOR_NAMES["en"]
        )
        hooks = DoorbellHooks(
            unlock=self._unlock if has_lock else None,
            hold=self._hold if subentry.data.get(CONF_HOMEKIT_HOLD) else None,
            hold_name=hold_name,
            contact_name=contact_name
            if subentry.data.get(CONF_HOMEKIT_CONTACT)
            else None,
            night_vision=self._set_night_vision
            if self.entry.options.get(CONF_NIGHT_PICTURE, False)
            else None,
            status_light=self._set_status_light if self.protect.configured else None,
            on_status_light_read=self._status_light_read,
            open_talkback=self.protect.talkback if self.protect.configured else None,
            gain_db=self._gain,
            recording_lead_s=self._lead_s,
            cards=self.info_cards.cards,
            encoder=self.encoder,
            look=self._look_now,
            night_buffer=self._night_buffer,
            quality=await self._async_live_quality(),
            on_mute=partial(self._set_muted, subentry_id),
            on_controller=partial(self._handle_controller, subentry_id),
            note=self._note,
        )
        server = DoorbellServer(
            name=subentry.title,
            sources=lambda: self.protect.sources,
            address=await network.async_get_source_ip(self.hass),
            port=port,
            persist_file=persist_file(self.hass, self.entry.entry_id, subentry_id),
            hooks=hooks,
            lock=has_lock,
            pictures=self.pictures,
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
        server.accessory.set_night_vision(not self._night_off)
        server.accessory.set_muted(subentry_id in self._muted)
        if (light := self.protect.status_light) is not None:
            server.accessory.set_status_light(light)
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
        self.protect.async_stop()
        for unsub in (*self._unsubs, *self._retries.values()):
            unsub()
        self._unsubs.clear()
        self._retries.clear()
        self._clear_port_issues(*list(self._port_issues))
        self._clear_target_issues(*list(self._target_issues))
        if self.day_detail is not None:
            self.day_detail.async_stop()
        if self.look is not None:
            self.look.async_stop()
        if self.pictures is not None:
            await self.pictures.stop()
        if self.motion is not None:
            await self.motion.stop()
            self.motion = None
        if self._night_buffer is not None:
            await self._night_buffer.stop()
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
        intercom = self.intercom
        if self.pictures is not None and (
            intercom is None or event.intercom_id in {None, intercom.id}
        ):
            self.pictures.ring()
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
            acc = doorbell.server.accessory
            acc.set_door_locked(door.is_locked, held=self._held)
            acc.set_held(self._held)
            acc.set_door_open(door.is_open)
            if opened:
                acc.pulse_motion("door")

    @callback
    def _handle_motion(self, motion: bool) -> None:  # noqa: FBT001
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.set_motion("detector", motion)
        async_dispatcher_send(self.hass, motion_signal(self.entry), motion)
        if not motion:
            self._look_afterwards(0)

    @callback
    def _handle_alert(self, alert: Alert) -> None:
        """Motion began: fire an event and ring, where the owner wants it.

        A visitor's Ring is something else: only the HomeKit doorbells ring,
        all of them, and no doorbell event is fired.
        """
        if alert.event:
            async_dispatcher_send(self.hass, alert_signal(self.entry), alert)
        now = self.hass.loop.time()
        if not alert.ring or (
            self._motion_rang is not None and now - self._motion_rang < MOTION_RING_S
        ):
            return
        self._motion_rang = now
        self._note("Motion rings the HomeKit doorbells")
        if self.pictures is not None:
            self.pictures.ring()
        for doorbell in self.doorbells.values():
            doorbell.server.accessory.ring()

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

    @property
    def _held(self) -> bool:
        """Whether a lock rule keeps the Door unlocked."""
        door = self.door
        rule = self.coordinator.lock_rules.get(door.id) if door else None
        return rule is not None and rule.type in {
            LockRuleType.KEEP_UNLOCK,
            LockRuleType.CUSTOM,
        }

    async def _hold(self, on: bool) -> None:  # noqa: FBT001
        """Keep the Door unlocked, or return it to its schedule."""
        door = self.door
        if door is None:
            msg = "no Door at this Intercom"
            raise RuntimeError(msg)
        if on is self._held:  # nor end a rule that keeps it locked
            return
        rule = LockRuleType.KEEP_UNLOCK if on else LockRuleType.RESET
        try:
            await self.coordinator.client.set_lock_rule(door.id, rule, interval=None)
        except UnifiAccessError:
            _LOGGER.warning("HomeKit could not set the lock rule", exc_info=True)
            raise
        await self.coordinator.async_refresh_lock_rule(door.id)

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
        doorbells = []
        for subentry_id, doorbell in self.doorbells.items():
            acc = doorbell.server.accessory
            status = acc.status
            lives = (view.facts() for view in status.live.recent)
            doorbells.append(
                {
                    "paired": doorbell.server.paired,
                    "port": doorbell.subentry.data[CONF_HOMEKIT_PORT],
                    "lock": bool(doorbell.subentry.data.get(CONF_HOMEKIT_LOCK, True)),
                    "keep_unlocked": bool(
                        doorbell.subentry.data.get(CONF_HOMEKIT_HOLD)
                    ),
                    "door_contact": bool(
                        doorbell.subentry.data.get(CONF_HOMEKIT_CONTACT)
                    ),
                    "last_controller_seconds_ago": (
                        round(now - status.last_controller_at)
                        if status.last_controller_at
                        else None
                    ),
                    "silenced": subentry_id in self._muted,
                    "rings": status.rings,
                    "rings_redelivered": status.rings_redelivered,
                    "rings_undelivered": status.rings_undelivered,
                    "ring_timelines": acc.timeline.as_diagnostics(),
                    "live_sessions": status.live.sessions,
                    "live_failed": status.live.failed,
                    "live_abandoned": status.live.abandoned,
                    "last_live": next(lives, None),
                    "earlier_live": list(lives),
                    "snapshots_failed": status.snapshots_failed,
                    "snapshots_stale": status.snapshots_stale,
                    "snapshot_sizes": dict(status.snapshot_sizes),
                    "talkback_packets": status.live.talkback_packets,
                    "motion_sources": sorted(status.motion_sources),
                    "recording_armed": acc.recorder.armed,
                    "recordings": acc.recorder.recordings,
                    "last_recording": acc.recorder.last_recording,
                }
            )
        return {
            **self.protect.as_diagnostics(),
            "motion_detection": self.motion is not None,
            "night_picture": (
                {
                    "dark": self._is_dark(),
                    "off_in_apple_home": self._night_off,
                    "active": self.encoder.active,
                    # Tried only if cards by day or a look need it.
                    "video_chip": self.encoder.chip,
                    "video_chip_look": self.encoder.tones,
                    "video_chip_night": self.encoder.chip_night,
                    "of_high_channel": self.encoder.fine,
                    "video_chip_free_mb": free_mb(),
                    "views": self.encoder.views,
                    "failures": self.encoder.failures,
                    "day_detail": self._scene_state(),
                }
                if self.encoder
                else None
            ),
            "live_quality": {
                key: self.entry.options.get(key)
                for key in (
                    CONF_LIVE_QUALITY,
                    CONF_LIVE_QUALITY_AWAY,
                    CONF_LIVE_OTHERS_AWAY,
                )
            },
            "info_cards": self.info_cards.layout.as_dict(),
            "picture_look": self.look.as_diagnostics() if self.look else None,
            "camera_pictures": self.pictures.status.as_dict()
            if self.pictures
            else None,
            "motion_frames": self.motion.frames if self.motion else 0,
            "motion_times": self.motion.times() if self.motion else [],
            "motion_stream": _pull_state(self.motion.pull if self.motion else None),
            "video_buffer": {
                **_pull_state(self._prebuffer.pull if self._prebuffer else None),
                "bytes": self._prebuffer.size if self._prebuffer else 0,
            },
            "night_video_buffer": {
                **_pull_state(self._night_buffer.pull if self._night_buffer else None),
                "bytes": self._night_buffer.size if self._night_buffer else 0,
            },
            "doorbells": doorbells,
        }
