"""The HomeKit doorbell accessory: camera, doorbell, lock, HKSV, Talkback.

The accessory database must stay the same across restarts and releases:
when the hub sees a changed supported recording configuration it drops its
selection and recording stays off until the owner toggles it in the Home
app (#21, live test 4). So every service is added in a fixed order, and
the Speaker (Talkback) is always there, even before a Protect API key is
set. Only the locks, the door contact and the night vision setting follow
options. What later releases add
gets numbers of its own (``Numbers``), so nothing that a paired controller
knows changes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, override

from pyhap.accessory import get_topic
from pyhap.camera import (
    VIDEO_CODEC_PARAM_LEVEL_TYPES,
    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES,
    Camera,
)
from pyhap.const import CATEGORY_VIDEO_DOOR_BELL
from pyhap.delegates import CharacteristicDelegate
from pyhap.iid_manager import IIDManager
from pyhap.service import Service

from .camera_picture import CameraPicture, PictureError
from .encoder_slot import EncoderSlot
from .ffmpeg import Sources
from .live import TalkbackReceiver
from .live_view import LiveView
from .look import NEUTRAL, Look
from .overlay import Placed, VideoFacts, View
from .prebuffer import TsPrebuffer
from .quality import AS_ASKED, LiveQuality
from .recorder import REPLAY_S, IntercomRecorder
from .shared_video import LiveCounters, LiveShared
from .talkback import SessionOpener
from .timeline import RingTimeline

if TYPE_CHECKING:
    from uuid import UUID

    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.camera_talkback import TalkbackReceiverProtocol
    from pyhap.characteristic import Characteristic
    from pyhap.connection import HAPConnectionHandle
    from pyhap.context import CharReadContext, CharWriteContext

_LOGGER = logging.getLogger(__name__)

# Rings and Door events count as motion for this long (HKSV trigger).
EVENT_MOTION_S: Final = 30.0
# A Ring while no controller listens is sent again once one subscribes
# (hubs connect on demand; #21 lost a Ring right after a restart).
RING_REDELIVER_S: Final = 20.0
RING_REDELIVER_STEP: Final = 0.25
# Why a picture is asked for: a notification. Tiles have 0 or nothing.
REASON_EVENT: Final = 1
# Requested sizes counted for diagnostics.
SNAPSHOT_SIZES: Final = 20
# So many controllers can watch at the same time, as with Home Assistant's own
# cameras in HomeKit. How each of them gets its video: ``LiveView``.
STREAMS: Final = 3
# The first number of what a further stream has in the accessory database, times
# its index. All the rest together has about a hundred.
STREAM_IID: Final = 1000
# A controller starts a live view right after it was set up, or never.
UNSTARTED_S: Final = 60.0
# The numbers of the second lock and the door contact (``Numbers``), as if they
# were streams, and of single settings added to a service.
HOLD_ID: Final = 10
CONTACT_ID: Final = 11
NIGHT_VISION_IID: Final = 900
MUTE_IID: Final = 901
STATUS_LIGHT_IID: Final = 910
# A Door is released for some seconds only (10 at the first real one). That is
# no unlocked Door, and Apple Home would report each release twice.
LASTING_S: Final = 30.0
LOCK_SECURED: Final = 1
LOCK_UNSECURED: Final = 0
CONTACT_CLOSED: Final = 0
CONTACT_OPEN: Final = 1

# Width, height, fps. The first is the Intercom's own high channel (portrait);
# iOS asks for the landscape sizes and letterboxes the copied picture (#21).
RESOLUTIONS: Final = (
    (1200, 1600, 30),
    (1080, 1440, 30),
    (720, 960, 30),
    (1920, 1080, 30),
    (1280, 720, 30),
    (640, 360, 30),
    (480, 270, 30),
    (320, 240, 15),
)


@dataclass(frozen=True, slots=True)
class AccessoryInfo:
    """HomeKit accessory information."""

    manufacturer: str = "Ubiquiti"
    model: str | None = None
    serial_number: str | None = None
    firmware_revision: str | None = None


@dataclass(slots=True)
class DoorbellHooks:
    """What the doorbell needs from its host (the integration or the runner)."""

    # Unlock the Door; raise to refuse. None: no lock on this doorbell.
    unlock: Callable[[], Awaitable[None]] | None = None
    # Keep the Door unlocked (True) or end that; None: no such lock.
    hold: Callable[[bool], Awaitable[None]] | None = None
    hold_name: str = "Keep unlocked"
    # The name of the door contact; None: no such sensor.
    contact_name: str | None = None
    # Turn the night picture on or off in the camera's settings; None: no such
    # setting.
    night_vision: Callable[[bool], None] | None = None
    # Turn the Intercom's status light on or off, raise to refuse; None: no such
    # setting.
    status_light: Callable[[bool], Awaitable[None]] | None = None
    # Somebody looks at that setting: it may have been changed elsewhere.
    on_status_light_read: Callable[[], None] = lambda: None
    # Remember whether Apple Home silenced this doorbell.
    on_mute: Callable[[bool], None] = lambda _muted: None
    # Open a Protect talkback session; None until an API key is set.
    open_talkback: SessionOpener | None = None
    # Gain for the Intercom's microphone, live and recorded.
    gain_db: Callable[[], float] = lambda: 12.0
    # Recordings go back at least this long before the event.
    recording_lead_s: float = REPLAY_S
    # Info cards for a live view seen at a time (Unix), with what is known of
    # its video.
    cards: Callable[[View, float, VideoFacts | None], Sequence[Placed]] = (
        lambda _view, _time, _facts: ()
    )
    # Live views that are encoded here (night picture, info cards by day);
    # None while no option needs that.
    encoder: EncoderSlot | None = None
    # How the owner wants the video of those to look.
    look: Callable[[], Look] = lambda: NEUTRAL
    # The last seconds of the medium channel, which runs in the dark.
    night_buffer: TsPrebuffer | None = None
    # Which channel live views get.
    quality: LiveQuality = AS_ASKED
    # A Home hub or iPhone proved its pairing (diagnostics).
    on_controller: Callable[[str], None] | None = None
    # Something worth keeping for debugging happened (no personal data).
    note: Callable[[str], None] = lambda _text: None


@dataclass(slots=True)
class DoorbellStatus:
    """What diagnostics show about a doorbell."""

    last_controller_at: float | None = None
    last_controller_address: str | None = None
    live: LiveCounters = field(default_factory=LiveCounters)
    snapshots_failed: int = 0
    # Answered with an older picture because the new one took too long.
    snapshots_stale: int = 0
    # Sizes the Home app asked for, and how often.
    snapshot_sizes: Counter[str] = field(default_factory=Counter)
    rings: int = 0
    # Rings sent again because no controller listened at that moment, and
    # those that still found nobody.
    rings_redelivered: int = 0
    rings_undelivered: int = 0
    motion_sources: set[str] = field(default_factory=set)


class _LockTarget(CharacteristicDelegate):
    """Answer reads with the stored target; hand writes to the doorbell."""

    def __init__(self, on_set: Callable[[int], Awaitable[None]]) -> None:
        self._on_set = on_set

    async def on_get(self, context: CharReadContext) -> Any:  # noqa: ANN401
        """Return the stored value."""
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> None:  # noqa: ANN401, ARG002
        """Unlock, lock or refuse."""
        await self._on_set(int(value))


class _Setting(CharacteristicDelegate):
    """Answer reads with the stored value; hand writes to the host."""

    def __init__(self, on_set: Callable[[bool], None]) -> None:
        self._on_set = on_set

    async def on_get(self, context: CharReadContext) -> Any:  # noqa: ANN401
        """Return the stored value."""
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> None:  # noqa: ANN401, ARG002
        """Pass the new setting on."""
        self._on_set(bool(value))


class _StatusLight(CharacteristicDelegate):
    """Answer reads with the last known value; wait for UniFi on writes."""

    def __init__(
        self, on_read: Callable[[], None], on_set: Callable[[bool], Awaitable[None]]
    ) -> None:
        self._on_read = on_read
        self._on_set = on_set

    async def on_get(self, context: CharReadContext) -> Any:  # noqa: ANN401
        """Return the stored value; a newer one follows as an event."""
        self._on_read()
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> None:  # noqa: ANN401, ARG002
        """Switch the light or refuse."""
        await self._on_set(bool(value))


class Numbers(IIDManager):
    """Numbers the services for the controllers, which must never change.

    The first releases had one stream. So the others, and all that came later,
    do not count along: with their own numbers, those of all other services stay
    what they were, with and without the lock.
    """

    def __init__(self) -> None:
        """Start at 1, and at a thousand times its id for what has one."""
        super().__init__()
        self._own: Counter[int] = Counter()

    @override
    def get_iid_for_obj(self, obj: Service | Characteristic) -> int:
        """Return the number for a service or something in it."""
        if obj.display_name == "NightVision":
            return NIGHT_VISION_IID
        if obj.display_name == "CameraOperatingModeIndicator":
            return STATUS_LIGHT_IID
        service = obj if isinstance(obj, Service) else obj.service
        if (
            obj.display_name == "Mute"
            and service
            and service.display_name == "Doorbell"
        ):
            return MUTE_IID
        own = service.unique_id if service else None
        if isinstance(own, int) and own:
            number = own * STREAM_IID + self._own[own]
            self._own[own] += 1
            return number
        return super().get_iid_for_obj(obj)


def doorbell_options(address: str, recorder: IntercomRecorder) -> dict[str, Any]:
    """Camera options for HAP-python; fixed, see the module docstring."""
    return {
        "video": {
            "codec": {
                "profiles": [
                    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["BASELINE"],
                    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["MAIN"],
                    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["HIGH"],
                ],
                "levels": [
                    VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_1"],
                    VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_2"],
                    VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE4_0"],
                ],
            },
            "resolutions": [list(r) for r in RESOLUTIONS],
        },
        "audio": {
            "codecs": [
                {"type": "OPUS", "samplerate": 24},
                {"type": "OPUS", "samplerate": 16},
            ]
        },
        "srtp": True,
        "address": address,
        "stream_count": STREAMS,
        "talkback": True,
        "recording": {"delegate": recorder},
        "recording_audio": True,
    }


class IntercomDoorbell(Camera):
    """A standalone HomeKit video doorbell for one Call target."""

    category = CATEGORY_VIDEO_DOOR_BELL

    def __init__(  # noqa: PLR0913
        self,
        driver: AccessoryDriver,
        name: str,
        *,
        sources: Callable[[], Sources],
        address: str,
        hooks: DoorbellHooks,
        lock: bool,
        pictures: CameraPicture,
        ffmpeg: str = "ffmpeg",
        prebuffer: TsPrebuffer | None = None,
    ) -> None:
        """Build the services; ``lock`` adds a LockMechanism for the Door.

        ``sources`` is asked whenever a channel is picked: Protect may tell of
        more later. ``pictures`` and ``prebuffer`` are shared by the doorbells
        of one Intercom.
        """
        self._sources = sources
        self.hooks = hooks
        self.status = DoorbellStatus()
        self.timeline = RingTimeline()
        self._pictures = pictures
        self._live = LiveShared(
            sources=sources,
            gain_db=self._gain_db,
            cards=hooks.cards,
            look=hooks.look,
            quality=hooks.quality,
            note=hooks.note,
            ffmpeg=ffmpeg,
            counters=self.status.live,
            night_buffer=hooks.night_buffer,
        )
        if hooks.encoder is not None:
            self._live.encoder = hooks.encoder
        if hooks.open_talkback is not None:
            self._live.open_talkback = hooks.open_talkback
        self.recorder = IntercomRecorder(
            self.sources.high,
            gain_db=self._gain_db,
            lead_s=hooks.recording_lead_s,
            ffmpeg=ffmpeg,
            prebuffer=prebuffer,
            note=hooks.note,
            trace=self.timeline.add,
        )
        self._live.buffer = self.recorder.prebuffer
        super().__init__(
            doorbell_options(address, self.recorder),
            driver,
            name,
            iid_manager=Numbers(),
        )
        bell = self.add_preload_service("Doorbell")
        # Scrypted and native doorbells mark it as the primary service.
        bell.is_primary_service = True  # type: ignore[assignment]
        self._bell = bell.configure_char("ProgrammableSwitchEvent")
        self._lock_current = None
        self._lock_target = None
        if lock:
            service = self.add_preload_service("LockMechanism")
            self._lock_current = service.configure_char(
                "LockCurrentState", value=LOCK_SECURED
            )
            self._lock_target = service.configure_char(
                "LockTargetState",
                value=LOCK_SECURED,
                delegate=_LockTarget(self._set_lock),
            )
        self._lasting: asyncio.TimerHandle | None = None
        self._released_here = float("-inf")
        self._add_hold()
        self._add_contact()
        self._night_vision = self._add_night_vision()
        self._status_light = self._add_status_light()
        self._mute = self._add_char(bell, "Mute").configure_char(
            "Mute", value=False, delegate=_Setting(self.hooks.on_mute)
        )
        # In the order of their numbers, as they were before there were more.
        self.services.sort(key=lambda s: self.iid_manager.get_iid(s) or 0)
        self._motion_timers: dict[str, asyncio.TimerHandle] = {}
        self._redeliver: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    def _add_named(self, service: str, name: str, unique_id: int) -> Service:
        """Add a service that Apple Home shows under a name of its own."""
        added = self.add_preload_service(
            service, chars=["Name", "ConfiguredName"], unique_id=unique_id
        )
        added.configure_char("Name", value=name)
        added.configure_char("ConfiguredName", value=name)
        return added

    def _add_hold(self) -> None:
        """Add a lock that is open while a lock rule keeps the Door unlocked.

        A lock and not a switch: everything that switches all switches would
        leave the Door open, and Siri asks for the iPhone to unlock a lock.
        """
        self._hold_current = None
        self._hold_target = None
        if self.hooks.hold is None:
            return
        service = self._add_named("LockMechanism", self.hooks.hold_name, HOLD_ID)
        self._hold_current = service.configure_char(
            "LockCurrentState", value=LOCK_SECURED
        )
        self._hold_target = service.configure_char(
            "LockTargetState",
            value=LOCK_SECURED,
            delegate=_LockTarget(self._set_hold),
        )

    def _add_char(self, service: Service, name: str) -> Service:
        """Add something to a service that has its numbers already."""
        char = self.driver.loader.get_char(name)
        service.add_characteristic(char)
        char.broker = self
        self.iid_manager.assign(char)
        return service

    def _add_contact(self) -> None:
        self._contact = None
        if self.hooks.contact_name is not None:
            self._contact = self._add_named(
                "ContactSensor", self.hooks.contact_name, CONTACT_ID
            ).configure_char("ContactSensorState", value=CONTACT_CLOSED)

    def _add_night_vision(self) -> Characteristic | None:
        """Add the setting to what the camera has for its recordings."""
        service = self.get_service("CameraOperatingMode")
        if self.hooks.night_vision is None or service is None:
            return None
        return self._add_char(service, "NightVision").configure_char(
            "NightVision", value=True, delegate=_Setting(self.hooks.night_vision)
        )

    def _add_status_light(self) -> Characteristic | None:
        """Add the setting for the light that shows the camera is on."""
        service = self.get_service("CameraOperatingMode")
        if self.hooks.status_light is None or service is None:
            return None
        name = "CameraOperatingModeIndicator"
        return self._add_char(service, name).configure_char(
            name,
            value=True,
            delegate=_StatusLight(
                self.hooks.on_status_light_read, self._set_status_light
            ),
        )

    @property
    def sources(self) -> Sources:
        """The Intercom's channels known now."""
        return self._sources()

    def _gain_db(self) -> float:
        return self.hooks.gain_db()

    def _spawn[T](self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Run a task of this doorbell; it is cancelled when the doorbell stops."""
        task: asyncio.Task[T] = self.driver.loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ----------------------------------------------------------- events ---

    def ring(self) -> None:
        """Ring for this doorbell's Call target: notify and count as motion.

        If it is silenced in Apple Home, only the recording begins.
        """
        self.status.rings += 1
        # First, so that what follows from it comes after it.
        listeners = self._bell_listeners()
        who = "silenced" if self._mute.value else self._names(listeners)
        self.timeline.ring(f"Ring, sent to: {who}")
        self.pulse_motion("ring")
        if self._mute.value:
            return
        self._bell.set_value(0)
        if not listeners:
            if self._redeliver is not None:
                self._redeliver.cancel()
            self._redeliver = self._spawn(self._redeliver_ring())

    def _bell_listeners(self) -> set[HAPConnectionHandle]:
        aid, iid = self.aid, self.iid_manager.get_iid(self._bell)
        if aid is None or iid is None:
            return set()
        return set(self.driver.topics.get(get_topic(aid, iid)) or ())

    def _names(self, connections: set[HAPConnectionHandle]) -> str:
        """Name controllers for the timeline, without their addresses."""
        names = {
            self.timeline.controller(connection.client_addr[0])
            for connection in connections
            if connection.client_addr
        }
        return ", ".join(sorted(names)) or "nobody"

    async def _redeliver_ring(self) -> None:
        """Send the Ring again as soon as a controller subscribes to it."""
        _LOGGER.info("Ring while no Home hub listens; waiting for one")
        self.hooks.note("Ring while no Home hub listens")
        loop = self.driver.loop
        deadline = loop.time() + RING_REDELIVER_S
        while loop.time() < deadline:
            await asyncio.sleep(RING_REDELIVER_STEP)
            if listeners := self._bell_listeners():
                self._bell.set_value(0)
                self.timeline.add(f"Ring sent late to: {self._names(listeners)}")
                self.status.rings_redelivered += 1
                _LOGGER.info("Ring delivered late to a Home hub")
                self.hooks.note("Ring delivered late to a Home hub")
                return
        self.status.rings_undelivered += 1
        _LOGGER.warning("Ring reached no Home hub within %.0f s", RING_REDELIVER_S)
        self.hooks.note("Ring reached no Home hub")

    def pulse_motion(self, source: str, seconds: float = EVENT_MOTION_S) -> None:
        """Count an event as motion for a while (HKSV trigger)."""
        if (timer := self._motion_timers.pop(source, None)) is not None:
            timer.cancel()
        self.set_motion(source, True)  # noqa: FBT003
        self._motion_timers[source] = self.driver.loop.call_later(
            seconds,
            self.set_motion,
            source,
            False,  # noqa: FBT003
        )

    def set_motion(self, source: str, active: bool) -> None:  # noqa: FBT001
        """Motion from one source; the sensor shows whether any source has it.

        Never through the HKSV doorbell trigger: with it the hub does not
        arm recording (#21, live test 4).
        """
        before = bool(self.status.motion_sources)
        if active:
            self.status.motion_sources.add(source)
        else:
            self.status.motion_sources.discard(source)
            if (timer := self._motion_timers.pop(source, None)) is not None:
                timer.cancel()
        after = bool(self.status.motion_sources)
        if after is not before:
            self.timeline.add(f"Motion on ({source})" if after else "Motion off")
            self.set_motion_detected(after)

    def set_door_locked(
        self,
        locked: bool | None,  # noqa: FBT001
        *,
        held: bool = False,
    ) -> None:
        """Follow the Door's lock relay; unknown counts as locked.

        A release from elsewhere shows only once it lasts, or at once if a lock
        rule keeps the Door unlocked (``held``). One from Apple Home shows, as
        the person who asked for it waits for the answer.
        """
        if self._lock_current is None:
            return
        if locked is not False:
            self._show_lock(LOCK_SECURED)
        elif held or self.driver.loop.time() - self._released_here < LASTING_S:
            self._show_lock(LOCK_UNSECURED)
        elif self._lasting is None and self._lock_current.value == LOCK_SECURED:
            self._lasting = self.driver.loop.call_later(
                LASTING_S, self._show_lock, LOCK_UNSECURED
            )

    def _show_lock(self, state: int) -> None:
        if self._lasting is not None:
            self._lasting.cancel()
            self._lasting = None
        if self._lock_current is None or self._lock_target is None:
            return
        if state == LOCK_SECURED and self._lock_current.value == LOCK_UNSECURED:
            self._released_here = float("-inf")
        self._lock_current.set_value(state)
        self._lock_target.set_value(state)

    async def _set_lock(self, value: int) -> None:
        """Unlock on the Home app's request; a lock request just shows locked."""
        if value != LOCK_UNSECURED or self.hooks.unlock is None:
            # Access relocks by itself; a lock request just shows locked.
            self.driver.loop.call_soon(self._refresh_lock)
            return
        self._released_here = self.driver.loop.time()
        try:
            await self.hooks.unlock()
        except Exception:
            self._released_here = float("-inf")
            self.driver.loop.call_soon(self._refresh_lock)
            raise
        if self._lasting is not None:  # somebody else had just released it
            self._show_lock(LOCK_UNSECURED)

    def _refresh_lock(self) -> None:
        if self._lock_current is not None and self._lock_target is not None:
            self._lock_target.set_value(self._lock_current.value)

    def set_held(self, held: bool) -> None:  # noqa: FBT001
        """Show whether a lock rule keeps the Door unlocked."""
        if self._hold_current is None or self._hold_target is None:
            return
        state = LOCK_UNSECURED if held else LOCK_SECURED
        self._hold_current.set_value(state)
        self._hold_target.set_value(state)

    async def _set_hold(self, value: int) -> None:
        """Keep the Door unlocked, or end that; then show what is true."""
        assert self.hooks.hold is not None  # noqa: S101
        try:
            await self.hooks.hold(value == LOCK_UNSECURED)
        finally:
            self.driver.loop.call_soon(self._refresh_hold)

    def _refresh_hold(self) -> None:
        if self._hold_current is not None and self._hold_target is not None:
            self._hold_target.set_value(self._hold_current.value)

    def set_door_open(self, opened: bool | None) -> None:  # noqa: FBT001
        """Follow the Door's position; unknown changes nothing."""
        if self._contact is not None and opened is not None:
            self._contact.set_value(CONTACT_OPEN if opened else CONTACT_CLOSED)

    def set_muted(self, muted: bool) -> None:  # noqa: FBT001
        """Silence it, as it was before a restart."""
        self._mute.set_value(muted)

    def set_night_vision(self, on: bool) -> None:  # noqa: FBT001
        """Show whether the night picture is on."""
        if self._night_vision is not None:
            self._night_vision.set_value(on)

    def set_status_light(self, on: bool) -> None:  # noqa: FBT001
        """Show whether the Intercom's status light is on."""
        if self._status_light is not None:
            self._status_light.set_value(on)

    async def _set_status_light(self, on: bool) -> None:  # noqa: FBT001
        """Switch the status light; if that fails, show what it was."""
        assert self.hooks.status_light is not None  # noqa: S101
        assert self._status_light is not None  # noqa: S101
        before = bool(self._status_light.value)
        try:
            await self.hooks.status_light(on)
        except Exception:
            self.driver.loop.call_soon(self.set_status_light, before)
            raise

    # ------------------------------------------------------- controllers ---

    @override
    def setup_message(self) -> None:
        """Print nothing: the host shows the setup code."""
        _LOGGER.debug("%s is not paired yet", self.display_name)

    @override
    async def client_verified(
        self, client_addr: tuple[str, int] | None, client_uuid: UUID
    ) -> None:
        """Remember when a hub or iPhone last connected (diagnostics)."""
        self.status.last_controller_at = time.time()
        self.status.last_controller_address = client_addr[0] if client_addr else None
        if client_addr:
            name = self.timeline.controller(client_addr[0])
            self.timeline.add(f"Connected: {name}")
        if self.hooks.on_controller is not None and client_addr:
            self.hooks.on_controller(client_addr[0])

    # -------------------------------------------------------------- live ---

    @override
    async def start_stream(
        self, session_info: dict[str, Any], stream_config: dict[str, Any]
    ) -> bool:
        """Start a live view; it runs itself from here on."""
        if "live" in session_info:  # asked twice
            return await self.reconfigure_stream(session_info, stream_config)
        receiver = session_info.get("audio_backchannel")
        live = LiveView(
            self._live,
            stream_config,
            lambda: self._live_ended(session_info),
            receiver if isinstance(receiver, TalkbackReceiver) else None,
        )
        session_info["live"] = live
        if await live.start():
            return True
        await self.stop_stream(session_info)
        return False

    @override
    async def reconfigure_stream(
        self, session_info: dict[str, Any], stream_config: dict[str, Any]
    ) -> bool:
        """Resize the running live view.

        HAP-python's default starts a second ffmpeg on the same ports.
        """
        live: LiveView | None = session_info.get("live")
        if live is None:
            return await self.start_stream(session_info, stream_config)
        if await live.resize(stream_config):
            return True
        await self.stop_stream(session_info)
        return False

    @override
    async def stop_stream(self, session_info: dict[str, Any]) -> None:
        """Stop the live view of the session, if it ever started."""
        if (receiver := session_info.pop("audio_backchannel", None)) is not None:
            receiver.stop()
        live: LiveView | None = session_info.pop("live", None)
        if live is not None:
            await live.stop()

    def _live_ended(self, session_info: dict[str, Any]) -> None:
        """Let the controller open a new live view after one ended by itself."""
        session_id = session_info["id"]
        # The controller may have set up a new one with the same id meanwhile.
        if self.sessions.get(session_id) is session_info:
            del self.sessions[session_id]
        stream_idx = session_info["stream_idx"]
        if not any(
            "live" in session and session["stream_idx"] == stream_idx
            for session in self.sessions.values()
        ):
            self.set_streaming_available(stream_idx)

    @override
    def create_talkback_receiver(
        self,
        session_id: UUID,
        srtp_key_and_salt: bytes,
        is_ipv6: bool,
        controller_address: str,
    ) -> TalkbackReceiverProtocol:
        """Receive the controller's voice on the event loop, without a thread.

        This is where HAP-python sets up a live view. It keeps those that never
        start, each with an open port, so they are forgotten here.
        """
        now = self.driver.loop.time()
        for other_id, other in list(self.sessions.items()):
            receiver = other.get("audio_backchannel")
            if (
                "live" not in other
                and isinstance(receiver, TalkbackReceiver)
                and now - receiver.opened_at > UNSTARTED_S
            ):
                receiver.stop()
                del self.sessions[other_id]
        return TalkbackReceiver(
            self.driver.loop,
            srtp_key_and_salt,
            controller_address,
            lambda payload: self.talkback_audio_received(session_id, payload),
        )

    @override
    def talkback_audio_received(self, session_id: UUID, payload: bytes) -> None:
        """Forward return audio to the Intercom."""
        live: LiveView | None = self.sessions.get(session_id, {}).get("live")
        if live is not None:
            live.voice(payload)

    # ---------------------------------------------------------- snapshot ---

    async def async_get_snapshot(self, image_size: dict[str, Any]) -> bytes:
        """Return a JPEG for the tile or a notification in the Home app."""
        height = max(120, min(1600, int(image_size.get("image-height") or 480)))
        width = max(120, min(1600, int(image_size.get("image-width") or height)))
        size = f"{image_size.get('image-width')}x{image_size.get('image-height')}"
        if image_size.get("reason") == REASON_EVENT:
            size += " (event)"
        if size in self.status.snapshot_sizes or (
            len(self.status.snapshot_sizes) < SNAPSHOT_SIZES
        ):
            self.status.snapshot_sizes[size] += 1
        asked = self.driver.loop.time()
        self.timeline.add(f"Picture {size} asked for")
        try:
            image, stale = await self._pictures.preview(
                width, height, tile=image_size.get("reason") != REASON_EVENT
            )
        except PictureError as err:
            self.status.snapshots_failed += 1
            self.timeline.add(f"Picture {size} failed")
            _LOGGER.warning("No picture for the Home app: %s", err)
            self.hooks.note(f"No picture for the Home app: {err}")
            raise
        self.status.snapshots_stale += stale
        took = self.driver.loop.time() - asked
        kind = ", an older one" if stale else ""
        self.timeline.add(f"Picture {size} ready after {took:.1f} s{kind}")
        return image

    # --------------------------------------------------------------- stop ---

    @override
    async def stop(self) -> None:
        """Stop timers, live views and the recorder."""
        for timer in self._motion_timers.values():
            timer.cancel()
        self._motion_timers.clear()
        if self._lasting is not None:
            self._lasting.cancel()
            self._lasting = None
        # Ends the live views (``stop_stream``) and the recorder.
        await super().stop()
        await self.recorder.close()
        self.sessions.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
