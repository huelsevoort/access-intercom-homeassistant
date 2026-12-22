"""The HomeKit doorbell accessory: camera, doorbell, lock, HKSV, Talkback.

The accessory database must stay the same across restarts and releases:
when the hub sees a changed supported recording configuration it drops its
selection and recording stays off until the owner toggles it in the Home
app (#21, live test 4). So every service is added in a fixed order, and
the Speaker (Talkback) is always there, even before a Protect API key is
set. Only the lock follows an option of the doorbell.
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

from .crop import Crop, crop_jpeg
from .ffmpeg import (
    CHIP_FPS,
    DAY_FPS,
    HEIGHTS,
    JPEG_INPUT,
    NIGHT_FPS,
    NIGHT_HEIGHT,
    NIGHT_HIGH_HEIGHT,
    TS_INPUT,
    Sources,
    chip_command,
    encoded_video_args,
    input_args,
    live_args,
    night_snapshot_args,
    read_errors,
    snapshot_args,
    stop_process,
    tlv_int,
)
from .live import CHECK_S, LiveView, Reception, TalkbackReceiver, UdpListener
from .night import EARLY_FAILURE_S, Making, NightView
from .overlay import ChipLayer, LiveLayer, Placed, VideoFacts, View, draw_on_jpeg
from .prebuffer import TsPrebuffer
from .recorder import IntercomRecorder
from .scene import Scene
from .talkback import SessionOpener, TalkbackForwarder

if TYPE_CHECKING:
    from uuid import UUID

    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.camera_talkback import TalkbackReceiverProtocol
    from pyhap.context import CharReadContext, CharWriteContext

_LOGGER = logging.getLogger(__name__)

# Rings and Door events count as motion for this long (HKSV trigger).
EVENT_MOTION_S: Final = 30.0
# A Ring while no controller listens is sent again once one subscribes
# (hubs connect on demand; #21 lost a Ring right after a restart).
RING_REDELIVER_S: Final = 20.0
RING_REDELIVER_STEP: Final = 0.25
# The Home app gives up on a picture after 5 s; answer before that, with the
# last one if need be. The new one may take longer and is there next time.
SNAPSHOT_ANSWER_S: Final = 4.5
SNAPSHOT_TIMEOUT: Final = 15.0
SNAPSHOT_FRESH_S: Final = 2.0
SNAPSHOT_STALE_S: Final = 90.0
# Picture sizes remembered (the Home app asks for two or three).
SNAPSHOT_HEIGHTS: Final = 4
# The Home app asks for 640x360 but shows it on tiles twice as wide, and takes
# bigger pictures: by day they get this many times the size asked for.
SNAPSHOT_SHARP: Final = 2
# Width to height of the Intercom's portrait picture.
CAMERA_ASPECT: Final = 3 / 4
CAMERA_HEIGHT: Final = 1600
# Requested sizes counted for diagnostics.
SNAPSHOT_SIZES: Final = 20
# A night snapshot averages at least this much of the prebuffer.
NIGHT_SNAPSHOT_S: Final = 2.0
# ffmpeg is restarted for a bigger channel at most this often per live view:
# the RTP sequence numbers must not wrap (see ``live_args``).
MAX_LIVE_RESTARTS: Final = 2
# Never inside JPEG data, where 0xff is escaped.
JPEG_START: Final = b"\xff\xd8"
LOCK_SECURED: Final = 1
LOCK_UNSECURED: Final = 0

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
    # Open a Protect talkback session; None until an API key is set.
    open_talkback: SessionOpener | None = None
    # Gain for the Intercom's microphone, live and recorded.
    gain_db: Callable[[], float] = lambda: 12.0
    # A current JPEG of the Intercom from Protect; faster than the stream.
    fetch_image: Callable[[], Awaitable[bytes]] | None = None
    # The part of the picture that previews show; None for all of it.
    crop: Callable[[], Crop | None] = lambda: None
    # Info cards for a picture seen at a time (Unix), with what is known of
    # its video.
    cards: Callable[[View, float, VideoFacts | None], Sequence[Placed]] = (
        lambda _view, _time, _facts: ()
    )
    # Live views that are encoded here (night picture, info cards by day);
    # None while no option needs that.
    night: NightView | None = None
    # What the camera sees by day, to sharpen night previews with.
    scene: Callable[[], Scene | None] = lambda: None
    # A Home hub or iPhone proved its pairing (diagnostics).
    on_controller: Callable[[str], None] | None = None
    # Something worth keeping for debugging happened (no personal data).
    note: Callable[[str], None] = lambda _text: None


@dataclass(slots=True)
class DoorbellStatus:
    """What diagnostics show about a doorbell."""

    last_controller_at: float | None = None
    last_controller_address: str | None = None
    live_sessions: int = 0
    # Live views that ended by themselves: ffmpeg failed, controller gone.
    live_failed: int = 0
    live_abandoned: int = 0
    talkback_packets: int = 0
    # The newest live view, open or not.
    last_live: LiveView | None = None
    snapshots: int = 0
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


class SnapshotError(Exception):
    """No picture could be made."""


class _LockTarget(CharacteristicDelegate):
    """Answer reads with the stored target; hand writes to the doorbell."""

    def __init__(self, on_set: Callable[[int], Awaitable[None]]) -> None:
        self._on_set = on_set

    async def on_get(self, context: CharReadContext) -> Any:  # noqa: ANN401
        """Return the stored value."""
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> None:  # noqa: ANN401, ARG002
        """Unlock (or refuse)."""
        await self._on_set(int(value))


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
        ffmpeg: str = "ffmpeg",
        prebuffer: TsPrebuffer | None = None,
    ) -> None:
        """Build the services; ``lock`` adds a LockMechanism for the Door.

        ``sources`` is asked whenever a channel is picked: Protect may tell of
        more later. ``prebuffer`` is shared by the doorbells of one Intercom.
        """
        self._sources = sources
        self.hooks = hooks
        self.status = DoorbellStatus()
        self._ffmpeg = ffmpeg
        self.recorder = IntercomRecorder(
            self.sources.high,
            gain_db=self._gain_db,
            ffmpeg=ffmpeg,
            prebuffer=prebuffer,
            note=hooks.note,
        )
        super().__init__(doorbell_options(address, self.recorder), driver, name)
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
        self._motion_timers: dict[str, asyncio.TimerHandle] = {}
        self._talkback: dict[Any, TalkbackForwarder] = {}
        self._redeliver: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._images: dict[tuple[int, int], tuple[float, bytes]] = {}
        self._imaging: dict[tuple[int, int], asyncio.Task[bytes]] = {}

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
        """Ring for this doorbell's Call target: notify and count as motion."""
        self.status.rings += 1
        self._bell.set_value(0)
        self.pulse_motion("ring")
        if self._images:
            # The notification asks for a picture right away.
            self._start_image(next(reversed(self._images)))
        if not self._bell_listeners():
            if self._redeliver is not None:
                self._redeliver.cancel()
            self._redeliver = self._spawn(self._redeliver_ring())

    def _bell_listeners(self) -> bool:
        aid, iid = self.aid, self.iid_manager.get_iid(self._bell)
        if aid is None or iid is None:
            return False
        return bool(self.driver.topics.get(get_topic(aid, iid)))

    async def _redeliver_ring(self) -> None:
        """Send the Ring again as soon as a controller subscribes to it."""
        _LOGGER.info("Ring while no Home hub listens; waiting for one")
        self.hooks.note("Ring while no Home hub listens")
        loop = self.driver.loop
        deadline = loop.time() + RING_REDELIVER_S
        while loop.time() < deadline:
            await asyncio.sleep(RING_REDELIVER_STEP)
            if self._bell_listeners():
                self._bell.set_value(0)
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
        if bool(self.status.motion_sources) is not before:
            self.set_motion_detected(bool(self.status.motion_sources))

    def set_door_locked(self, locked: bool | None) -> None:  # noqa: FBT001
        """Follow the Door's lock relay; unknown counts as locked."""
        if self._lock_current is None or self._lock_target is None:
            return
        state = LOCK_UNSECURED if locked is False else LOCK_SECURED
        self._lock_current.set_value(state)
        self._lock_target.set_value(state)

    async def _set_lock(self, value: int) -> None:
        """Unlock on the Home app's request; a lock request just shows locked."""
        if value != LOCK_UNSECURED or self.hooks.unlock is None:
            # Access relocks by itself; a lock request just shows locked.
            self.driver.loop.call_soon(self._refresh_lock)
            return
        try:
            await self.hooks.unlock()
        except Exception:
            self.driver.loop.call_soon(self._refresh_lock)
            raise

    def _refresh_lock(self) -> None:
        if self._lock_current is not None and self._lock_target is not None:
            self._lock_target.set_value(self._lock_current.value)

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
        if self.hooks.on_controller is not None and client_addr:
            self.hooks.on_controller(client_addr[0])

    # -------------------------------------------------------------- live ---

    @override
    async def start_stream(
        self, session_info: dict[str, Any], stream_config: dict[str, Any]
    ) -> bool:
        """Send the channel that fits the requested size; Opus audio.

        The video is copied, or encoded here if an option needs it
        (``NightView``).
        """
        session_id = session_info["id"]
        now = self.driver.loop.time()
        night = self.hooks.night
        making = night.claim(session_id) if night else Making.COPY
        source = self._source_for(stream_config, making)
        live = LiveView(source, dict(stream_config), now, making=making)
        session_info["live"] = live
        live.reception = Reception.of(live.config)
        live.rtcp = self._listen_rtcp(live)
        self.status.last_live = live
        receiver = session_info.get("audio_backchannel")
        if isinstance(receiver, TalkbackReceiver):
            receiver.on_heard = lambda: self._heard(live)
        if not await self._start_ffmpeg(session_id, live):
            await self.stop_stream(session_info)
            return False
        self.status.live_sessions += 1
        packet_ms = tlv_int(stream_config.get("a_packet_time"), 20)
        self._talkback[session_id] = TalkbackForwarder(self._open_talkback, packet_ms)
        self._check_live_later(session_id, live)
        return True

    def _source_for(self, stream_config: dict[str, Any], making: Making) -> str:
        height = int(stream_config.get("height") or 1600)
        if making in (Making.NIGHT, Making.CARDS):
            height = min(height, NIGHT_HEIGHT)
        elif making is Making.CHIP:
            # iOS asks for a small picture first and for a larger one after
            # 10 s. A new start then would stop the picture for seconds.
            height = max(height, HEIGHTS[1])
        return self.sources.for_height(height)

    async def _live_command(
        self, session_id: UUID, live: LiveView
    ) -> tuple[list[str], LiveLayer | None]:
        """Program and arguments of a live view, and its info cards."""
        layer = None
        if live.making is not Making.COPY:
            height, layer = await self._live_layer(live)
            if layer is None and live.making is not Making.NIGHT:
                # Without cards there is no reason to encode by day.
                self._copy_instead(session_id, live)
        gain_db, restarts = self.hooks.gain_db(), live.restarts
        if live.making is Making.CHIP:
            command = chip_command(
                live.source,
                live.config,
                height=height,
                gain_db=gain_db,
                restarts=restarts,
                ffmpeg=self._ffmpeg,
            )
            return command, layer
        video = None
        if live.making is not Making.COPY:
            assert self.hooks.night is not None  # noqa: S101 - it was claimed
            video = encoded_video_args(
                live.config,
                height=height,
                # ffmpeg gives the chip only widths in steps of 32: not 360.
                hardware=self.hooks.night.hardware and live.source != self.sources.low,
                night=live.making is Making.NIGHT,
                bands=layer.bands if layer else (),
            )
        args = live_args(
            live.source, live.config, gain_db=gain_db, restarts=restarts, video=video
        )
        return [self._ffmpeg, *args], layer

    async def _live_layer(self, live: LiveView) -> tuple[int, LiveLayer | None]:
        """Return the height of an encoded live view, and its info cards if any."""
        height = HEIGHTS[self.sources.rank(live.source)]
        fps = CHIP_FPS
        kind: type[LiveLayer] = ChipLayer
        if live.making is not Making.CHIP:
            fps = NIGHT_FPS if live.making is Making.NIGHT else DAY_FPS
            kind = LiveLayer
            if live.source == self.sources.high:
                height = NIGHT_HIGH_HEIGHT
        size = (height * 3 // 4, height)  # all channels are portrait 3:4
        facts = VideoFacts(fps, size)
        layer = kind(lambda at: self.hooks.cards(View.LIVE, at, facts), size)
        try:
            return height, layer if await layer.async_prepare() else None
        except Exception:
            _LOGGER.exception("The live view goes without info cards")
            return height, None

    def _copy_instead(self, session_id: UUID, live: LiveView) -> None:
        """Go on with the camera's own video."""
        if self.hooks.night is not None:
            self.hooks.night.release(session_id)
        live.making = Making.COPY
        live.source = self._source_for(live.config, live.making)

    async def _start_ffmpeg(self, session_id: UUID, live: LiveView) -> bool:
        """Start sending; the controller chose address, ports and keys."""
        config = live.config
        size = f"{config.get('width')}x{config.get('height')}@{config.get('fps')}"
        try:
            command, layer = await self._live_command(session_id, live)
            live.process = await asyncio.create_subprocess_exec(
                *command,
                stdin=(
                    asyncio.subprocess.PIPE if layer else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError) as err:
            _LOGGER.warning("Live view could not start: %s", err)
            self.hooks.note("Live view could not start")
            return False
        channel = live.channel = self._channel_name(live.source)
        if layer is not None and live.process.stdin is not None:
            self._spawn(layer.async_feed(live.process.stdin))
            channel += " (info cards)"
        if live.making is Making.NIGHT:
            channel += " (night picture)"
        elif live.making is Making.CHIP:
            channel += " (video chip)"
        _LOGGER.debug("Live view %s from the %s channel", size, channel)
        self.hooks.note(f"Live view {size} from the {channel} channel")
        self._spawn(self._watch_live(session_id, live, live.process))
        return True

    def _listen_rtcp(self, live: LiveView) -> UdpListener | None:
        """Listen where the controller sends its reports about the video."""
        try:
            listener = UdpListener(
                self.driver.loop,
                str(live.config["address"]),
                lambda data: self._reported(live, data),
                int(live.config["v_port"]),
            )
        except OSError as err:
            _LOGGER.debug("Live view: cannot listen for reports: %s", err)
            return None
        listener.start()
        return listener

    def _reported(self, live: LiveView, data: bytes) -> None:
        self._heard(live)
        if live.reception is not None:
            live.reception.packet(data)

    def _heard(self, live: LiveView) -> None:
        live.heard = self.driver.loop.time()

    def _check_live_later(self, session_id: UUID, live: LiveView) -> None:
        live.timer = self.driver.loop.call_later(
            CHECK_S, self._check_live, session_id, live
        )

    def _check_live(self, session_id: UUID, live: LiveView) -> None:
        """End the live view if its controller is gone."""
        reason = live.silent_since(self.driver.loop.time())
        if reason is None:
            self._check_live_later(session_id, live)
            return
        live.timer = None
        self.status.live_abandoned += 1
        _LOGGER.info("Live view ended, the controller is gone: %s", reason)
        self.hooks.note(f"Live view ended, the controller is gone: {reason}")
        self._spawn(self._end_live(session_id))

    async def _watch_live(
        self, session_id: UUID, live: LiveView, proc: asyncio.subprocess.Process
    ) -> None:
        """Free the live view when ffmpeg ends by itself, and say why it did.

        An encoded video that fails right away is replaced by the copied one.
        """
        started = self.driver.loop.time()
        assert proc.stderr is not None  # noqa: S101 - PIPE above
        reason = await read_errors(proc.stderr, live.take_pace)
        code = await proc.wait()
        if live.process is not proc:
            return  # stopped by us
        self.status.live_failed += 1
        _LOGGER.warning("Live view ffmpeg ended (%s): %s", code, reason or "no reason")
        self.hooks.note(f"Live view ffmpeg ended ({code}): {reason}")
        early = self.driver.loop.time() - started < EARLY_FAILURE_S
        if (
            live.making is not Making.COPY
            and self.hooks.night is not None
            and live.restarts < MAX_LIVE_RESTARTS
            # The chip's program tells its own failures from the camera's.
            and (code != 0 if live.making is Making.CHIP else early)
        ):
            self.hooks.night.failed(session_id)
            self.hooks.note("Encoding failed, going on with the normal picture")
            self._copy_instead(session_id, live)
            live.restarts += 1
            if await self._start_ffmpeg(session_id, live):
                return
        await self._end_live(session_id)

    async def _end_live(self, session_id: UUID) -> None:
        """End a live view from our side, so the controller can open a new one."""
        session_info = self.sessions.pop(session_id, None)
        if session_info is None:
            return
        await self.stop_stream(session_info)
        self.set_streaming_available(session_info["stream_idx"])

    async def _open_talkback(self) -> tuple[str, int]:
        if self.hooks.open_talkback is None:
            msg = "no Protect API key"
            raise RuntimeError(msg)
        return await self.hooks.open_talkback()

    def _channel_name(self, source: str) -> str:
        if source == self.sources.low:
            return "low"
        if source == self.sources.medium:
            return "medium"
        return "high"

    @override
    async def reconfigure_stream(
        self, session_info: dict[str, Any], stream_config: dict[str, Any]
    ) -> bool:
        """Keep the running stream unless a bigger channel is now needed.

        iOS upgrades the size ~10 s into a session. HAP-python's default
        starts a second ffmpeg on the same ports (``Address in use``); the
        old one is stopped first here, and only when the channel grows. The
        new request holds only what changes, so it goes on top of the first.
        """
        live: LiveView | None = session_info.get("live")
        if live is None:
            return await self.start_stream(session_info, stream_config)
        live.config.update(stream_config)
        source = self._source_for(live.config, live.making)
        if (
            self.sources.rank(source) <= self.sources.rank(live.source)
            or live.restarts >= MAX_LIVE_RESTARTS
        ):
            return True
        live.source = source
        live.restarts += 1
        proc, live.process = live.process, None
        if proc is not None:
            await stop_process(proc, grace=2)
        if await self._start_ffmpeg(session_info["id"], live):
            return True
        await self.stop_stream(session_info)
        return False

    @override
    async def stop_stream(self, session_info: dict[str, Any]) -> None:
        """Stop ffmpeg and Talkback of the session."""
        forwarder = self._talkback.pop(session_info["id"], None)
        if forwarder is not None:
            self.status.talkback_packets += forwarder.packets
            forwarder.close()
        if (receiver := session_info.pop("audio_backchannel", None)) is not None:
            receiver.stop()
        if self.hooks.night is not None:
            self.hooks.night.release(session_info["id"])
        live: LiveView | None = session_info.pop("live", None)
        if live is None:
            return
        live.close()
        proc, live.process = live.process, None
        if proc is not None:
            await stop_process(proc, grace=2)

    @override
    def create_talkback_receiver(
        self,
        session_id: UUID,
        srtp_key_and_salt: bytes,
        is_ipv6: bool,
        controller_address: str,
    ) -> TalkbackReceiverProtocol:
        """Receive the controller's voice on the event loop, without a thread."""
        return TalkbackReceiver(
            self.driver.loop,
            srtp_key_and_salt,
            controller_address,
            lambda payload: self.talkback_audio_received(session_id, payload),
        )

    @override
    def talkback_audio_received(self, session_id: UUID, payload: bytes) -> None:
        """Forward return audio to the Intercom."""
        forwarder = self._talkback.get(session_id)
        if forwarder is not None:
            forwarder.send(payload)

    # ---------------------------------------------------------- snapshot ---

    async def async_get_snapshot(self, image_size: dict[str, Any]) -> bytes:
        """Return a JPEG of now, or the last one if that takes too long.

        Several controllers ask at once after a Ring: they share one picture.
        """
        height = max(120, min(1600, int(image_size.get("image-height") or 480)))
        width = max(120, min(1600, int(image_size.get("image-width") or height)))
        asked = (width, height)
        size = f"{image_size.get('image-width')}x{image_size.get('image-height')}"
        if size in self.status.snapshot_sizes or (
            len(self.status.snapshot_sizes) < SNAPSHOT_SIZES
        ):
            self.status.snapshot_sizes[size] += 1
        now = self.driver.loop.time()
        taken, image = self._images.get(asked, (0.0, b""))
        if image and now - taken < SNAPSHOT_FRESH_S:
            return image
        task = self._start_image(asked)
        await asyncio.wait({task}, timeout=SNAPSHOT_ANSWER_S)
        if not task.done():
            reason = f"it takes over {SNAPSHOT_ANSWER_S:g} s"
        elif task.cancelled():
            reason = "the doorbell stopped"
        elif (error := task.exception()) is not None:
            reason = str(error)
        else:
            return task.result()
        if image and now - taken < SNAPSHOT_STALE_S:
            self.status.snapshots_stale += 1
            _LOGGER.debug("The Home app gets an older picture: %s", reason)
            return image
        self.status.snapshots_failed += 1
        _LOGGER.warning("No picture for the Home app: %s", reason)
        self.hooks.note(f"No picture for the Home app: {reason}")
        raise SnapshotError(reason)

    def _start_image(self, asked: tuple[int, int]) -> asyncio.Task[bytes]:
        """Make a picture, or join the one that is being made."""
        if (task := self._imaging.get(asked)) is None:
            task = self._spawn(self._make_image(asked))
            self._imaging[asked] = task
            task.add_done_callback(lambda done: self._image_done(asked, done))
        return task

    def _image_done(self, asked: tuple[int, int], task: asyncio.Task[bytes]) -> None:
        self._imaging.pop(asked, None)
        if task.cancelled() or task.exception() is not None:
            return
        self.status.snapshots += 1
        self._images.pop(asked, None)
        self._images[asked] = (self.driver.loop.time(), task.result())
        while len(self._images) > SNAPSHOT_HEIGHTS:
            del self._images[next(iter(self._images))]

    async def _make_image(self, asked: tuple[int, int]) -> bytes:
        """Take the chosen part and draw the info cards into it.

        At night the day's detail is added before that, once it is known.
        """
        crop = self.hooks.crop()
        width, height = asked
        # Home fills the tile, so the narrower side of the picture decides.
        aspect = CAMERA_ASPECT * (crop.width / crop.height if crop else 1)
        sharp = SNAPSHOT_SHARP * max(height, round(width / aspect))
        image, filtered = await self.async_take_picture(height, crop, sharp=sharp)
        if filtered:
            image = await self._finish_night_image(image, crop)
        rate = self.recorder.prebuffer.rate()
        facts = VideoFacts(rate[0], kbps=rate[1]) if rate else None
        try:
            if cards := self.hooks.cards(View.PREVIEW, time.time(), facts):
                loop = asyncio.get_running_loop()
                image = await loop.run_in_executor(None, draw_on_jpeg, image, cards)
        except Exception:
            _LOGGER.exception("The preview goes without info cards")
        return image

    async def _finish_night_image(self, image: bytes, crop: Crop | None) -> bytes:
        loop = asyncio.get_running_loop()
        scene = self.hooks.scene()
        if scene is not None and scene.ready:
            try:
                image = await loop.run_in_executor(None, scene.enhance, image)
            except Exception:
                _LOGGER.exception("The night preview goes without the day's detail")
        if crop is not None:
            image = await loop.run_in_executor(None, crop_jpeg, image, crop)
        return image

    async def async_take_picture(
        self, height: int, crop: Crop | None = None, *, sharp: int = 0
    ) -> tuple[bytes, bool]:
        """Return a JPEG and whether it is a filtered night picture.

        From the prebuffer's newest keyframe, else from Protect, else live.

        The stream alone needs up to 5 s until its next keyframe. In the dark
        the night picture comes first, made from seconds instead of a keyframe.

        With ``crop`` that part fills the height. Only a filtered picture is
        still whole then, just bigger: the day's detail needs all of it.

        Up to ``sharp`` lines are used if the camera has them. Not for a
        filtered picture: the filter would take longer than the Home app waits.
        """
        needed = min(1600, round(height / crop.height)) if crop else height
        night = self.hooks.night
        dark = night is not None and night.dark
        if dark and (data := self.recorder.prebuffer.recent(NIGHT_SNAPSHOT_S)):
            args = night_snapshot_args(list(TS_INPUT), needed, frames=True)
            try:
                return await self._run_image(args, data), True
            except SnapshotError as err:
                _LOGGER.debug("No night picture from the video buffer: %s", err)
        data = self.recorder.prebuffer.last_keyframe()
        input_ = TS_INPUT
        if data is None and self.hooks.fetch_image is not None:
            try:
                data = await self.hooks.fetch_image()
                input_ = JPEG_INPUT
            except Exception as err:  # noqa: BLE001 - the stream has one too
                _LOGGER.debug("No picture from Protect: %s", err)
        filtered = data is not None and dark
        if filtered:
            args = night_snapshot_args(list(input_), needed, frames=False)
        elif data is not None:
            args = snapshot_args(list(input_), height, crop, sharp=sharp)
        else:
            lines = max(height, sharp) / (crop.height if crop else 1)
            source = self.sources.for_height(min(CAMERA_HEIGHT, round(lines)))
            args = snapshot_args(input_args(source), height, crop, sharp=sharp)
        return await self._run_image(args, data), filtered

    async def _run_image(self, args: list[str], data: bytes | None) -> bytes:
        """Run ffmpeg for a picture; of several JPEGs the last one counts."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self._ffmpeg,
                *args,
                stdin=asyncio.subprocess.PIPE if data else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            msg = f"ffmpeg did not start: {err}"
            raise SnapshotError(msg) from err
        try:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                image, _ = await proc.communicate(data)
        except TimeoutError as err:
            msg = f"ffmpeg took over {SNAPSHOT_TIMEOUT:g} s"
            raise SnapshotError(msg) from err
        finally:
            await stop_process(proc, grace=1)
        if not image:
            msg = f"ffmpeg made none ({proc.returncode})"
            raise SnapshotError(msg)
        return image[image.rfind(JPEG_START) :]

    # --------------------------------------------------------------- stop ---

    @override
    async def stop(self) -> None:
        """Stop timers, live views and the recorder."""
        for timer in self._motion_timers.values():
            timer.cancel()
        self._motion_timers.clear()
        # Ends the live views (``stop_stream``) and the recorder.
        await super().stop()
        await self.recorder.close()
        self.sessions.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
