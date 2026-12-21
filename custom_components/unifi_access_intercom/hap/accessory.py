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
from collections.abc import Awaitable, Callable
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

from .ffmpeg import Sources, input_args, live_args, snapshot_args, stop_process, tlv_int
from .recorder import IntercomRecorder
from .talkback import SessionOpener, TalkbackForwarder

if TYPE_CHECKING:
    from uuid import UUID

    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.context import CharReadContext, CharWriteContext

_LOGGER = logging.getLogger(__name__)

# Rings and Door events count as motion for this long (HKSV trigger).
EVENT_MOTION_S: Final = 30.0
# A Ring while no controller listens is sent again once one subscribes
# (hubs connect on demand; #21 lost a Ring right after a restart).
RING_REDELIVER_S: Final = 20.0
RING_REDELIVER_STEP: Final = 0.25
SNAPSHOT_TIMEOUT: Final = 15.0
LIVE_CHECK_DELAY: Final = 5.0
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
    # A Home hub or iPhone proved its pairing (diagnostics).
    on_controller: Callable[[str], None] | None = None


@dataclass(slots=True)
class DoorbellStatus:
    """What diagnostics show about a doorbell."""

    last_controller_at: float | None = None
    last_controller_address: str | None = None
    live_sessions: int = 0
    talkback_packets: int = 0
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
        sources: Sources,
        address: str,
        hooks: DoorbellHooks,
        lock: bool,
        ffmpeg: str = "ffmpeg",
    ) -> None:
        """Build the services; ``lock`` adds a LockMechanism for the Door."""
        self.sources = sources
        self.hooks = hooks
        self.status = DoorbellStatus()
        self._ffmpeg = ffmpeg
        self.recorder = IntercomRecorder(
            sources.high, gain_db=self._gain_db, ffmpeg=ffmpeg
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

    def _gain_db(self) -> float:
        return self.hooks.gain_db()

    # ----------------------------------------------------------- events ---

    def ring(self) -> None:
        """Ring for this doorbell's Call target: notify and count as motion."""
        self.status.rings += 1
        self._bell.set_value(0)
        self.pulse_motion("ring")
        if not self._bell_listeners():
            if self._redeliver is not None:
                self._redeliver.cancel()
            self._redeliver = self.driver.loop.create_task(self._redeliver_ring())

    def _bell_listeners(self) -> bool:
        aid, iid = self.aid, self.iid_manager.get_iid(self._bell)
        if aid is None or iid is None:
            return False
        return bool(self.driver.topics.get(get_topic(aid, iid)))

    async def _redeliver_ring(self) -> None:
        """Send the Ring again as soon as a controller subscribes to it."""
        _LOGGER.info("Ring while no Home hub listens; waiting for one")
        loop = self.driver.loop
        deadline = loop.time() + RING_REDELIVER_S
        while loop.time() < deadline:
            await asyncio.sleep(RING_REDELIVER_STEP)
            if self._bell_listeners():
                self._bell.set_value(0)
                self.status.rings_redelivered += 1
                _LOGGER.info("Ring delivered late to a Home hub")
                return
        self.status.rings_undelivered += 1
        _LOGGER.warning("Ring reached no Home hub within %.0f s", RING_REDELIVER_S)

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
        """Copy the channel that fits the requested size; Opus audio."""
        source = self.sources.for_height(int(stream_config.get("height") or 1600))
        session_info["source"] = source
        _LOGGER.debug(
            "Live view %sx%s@%s from %s channel",
            stream_config.get("width"),
            stream_config.get("height"),
            stream_config.get("fps"),
            self._channel_name(source),
        )
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg,
            *live_args(source, stream_config, gain_db=self.hooks.gain_db()),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        session_info["process"] = proc
        self.status.live_sessions += 1
        self.driver.loop.create_task(self._watch_live(proc))
        packet_ms = tlv_int(stream_config.get("a_packet_time"), 20)
        self._talkback[session_info["id"]] = TalkbackForwarder(
            self._open_talkback, packet_ms
        )
        return True

    async def _watch_live(self, proc: asyncio.subprocess.Process) -> None:
        """Log ffmpeg's reason when a live view fails (stderr is read here)."""
        assert proc.stderr is not None  # noqa: S101 - PIPE above
        err = await proc.stderr.read()
        code = await proc.wait()
        if code not in (0, -15, 255) and err:
            _LOGGER.warning(
                "Live view ffmpeg ended (%s): %s",
                code,
                err.decode(errors="replace")[-500:],
            )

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
        old one is stopped first here, and only when the channel changes.
        """
        source = self.sources.for_height(int(stream_config.get("height") or 1600))
        if source == session_info.get("source"):
            return True
        if (proc := session_info.pop("process", None)) is not None:
            await stop_process(proc, grace=2)
        forwarder = self._talkback.pop(session_info["id"], None)
        if forwarder is not None:
            forwarder.close()
        return await self.start_stream(session_info, stream_config)

    @override
    async def stop_stream(self, session_info: dict[str, Any]) -> None:
        """Stop ffmpeg and Talkback of the session."""
        forwarder = self._talkback.pop(session_info["id"], None)
        if forwarder is not None:
            self.status.talkback_packets += forwarder.packets
            forwarder.close()
        if (proc := session_info.pop("process", None)) is not None:
            await stop_process(proc, grace=2)

    @override
    def talkback_audio_received(self, session_id: UUID, payload: bytes) -> None:
        """Forward return audio to the Intercom."""
        forwarder = self._talkback.get(session_id)
        if forwarder is not None:
            forwarder.send(payload)

    # ---------------------------------------------------------- snapshot ---

    async def async_get_snapshot(self, image_size: dict[str, Any]) -> bytes:
        """Return a JPEG from the prebuffer's newest keyframe, else from the stream."""
        height = int(image_size.get("image-height") or 480)
        cached = self.recorder.prebuffer.last_keyframe()
        if cached is not None:
            args = snapshot_args(["-f", "mpegts", "-i", "pipe:0"], height)
            stdin = asyncio.subprocess.PIPE
        else:
            args = snapshot_args(input_args(self.sources.for_height(height)), height)
            stdin = asyncio.subprocess.DEVNULL
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg,
            *args,
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                image, _ = await proc.communicate(cached)
        except TimeoutError:
            await stop_process(proc, grace=1)
            raise
        return image

    # --------------------------------------------------------------- stop ---

    @override
    async def stop(self) -> None:
        """Stop timers, live views and the recorder."""
        for timer in self._motion_timers.values():
            timer.cancel()
        self._motion_timers.clear()
        if self._redeliver is not None:
            self._redeliver.cancel()
        for forwarder in self._talkback.values():
            forwarder.close()
        self._talkback.clear()
        await self.recorder.close()
        await super().stop()
