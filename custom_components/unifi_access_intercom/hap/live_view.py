"""A live view of a HomeKit doorbell, from its first packet to its end.

It runs itself: it picks the channel, copies the camera's video or encodes it
where an option needs that (``EncoderSlot``), draws the info cards, carries
the controller's voice to the Intercom, goes on after a failure of the
encoder, and ends once its controller is gone. The doorbell only starts,
resizes and stops it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from .chip import KEYFRAME_MESSAGE
from .encoder_slot import EARLY_FAILURE_S, EncoderSlot, Making
from .ffmpeg import (
    CHIP_FPS,
    DAY_FPS,
    HEIGHTS,
    NIGHT_FPS,
    NIGHT_HEIGHT,
    NIGHT_HIGH_HEIGHT,
    Sources,
    chip_command,
    encoded_video_args,
    live_args,
    read_errors,
    stop_process,
    tlv_int,
)
from .live import Reception, TalkbackReceiver, UdpListener
from .look import NEUTRAL, Look
from .overlay import ChipLayer, LiveLayer, Placed, VideoFacts, View
from .quality import AS_ASKED, Connection, LiveQuality, packet_ms
from .talkback import SessionOpener, TalkbackForwarder

_LOGGER = logging.getLogger(__name__)

# ffmpeg is restarted at most this often per live view: the RTP sequence
# numbers must not wrap (see ``live_args``).
MAX_RESTARTS: Final = 2
# A controller that was heard and is silent for this long is gone.
IDLE_S: Final = 30.0
# Some networks drop RTCP; such a live view ends at the latest after this.
UNHEARD_S: Final = 3600.0
CHECK_S: Final = 10.0
# Reports of ``chip.py`` that are kept, one every 5 s.
PACES: Final = 12
# A keyframe is large: not more of them than this, however often one is wanted.
REFRESH_S: Final = 0.5


@dataclass(slots=True)
class LiveCounters:
    """What diagnostics show about all live views of a doorbell."""

    sessions: int = 0
    # Those that ended by themselves: ffmpeg failed, controller gone.
    failed: int = 0
    abandoned: int = 0
    talkback_packets: int = 0
    # The newest one, open or not.
    newest: LiveView | None = None


async def _no_talkback() -> tuple[str, int]:
    msg = "no Protect API key"
    raise RuntimeError(msg)


@dataclass(slots=True)
class LiveShared:
    """What the live views of one doorbell have in common."""

    # Asked whenever a channel is picked.
    sources: Callable[[], Sources]
    # Shared with the other doorbells too; this one never encodes.
    encoder: EncoderSlot = field(default_factory=lambda: EncoderSlot(lambda: False))
    gain_db: Callable[[], float] = lambda: 12.0
    cards: Callable[[View, float, VideoFacts | None], Sequence[Placed]] = (
        lambda _view, _time, _facts: ()
    )
    # How the owner wants an encoded video to look; asked when one starts.
    look: Callable[[], Look] = lambda: NEUTRAL
    quality: LiveQuality = AS_ASKED
    open_talkback: SessionOpener = _no_talkback
    note: Callable[[str], None] = lambda _text: None
    ffmpeg: str = "ffmpeg"
    counters: LiveCounters = field(default_factory=LiveCounters)


class LiveView:
    """One live view for one controller."""

    def __init__(
        self,
        shared: LiveShared,
        config: dict[str, Any],
        on_end: Callable[[], None],
        receiver: TalkbackReceiver | None = None,
    ) -> None:
        """Do nothing until ``start``.

        ``config`` is what the controller chose: address, ports, keys, size.
        ``on_end`` is called once if the view ends by itself, after everything
        is stopped. ``receiver`` hears the controller's voice.
        """
        self._shared = shared
        self._config = dict(config)
        self._on_end = on_end
        self._receiver = receiver
        self._loop = asyncio.get_running_loop()
        self._forwarder = TalkbackForwarder(
            shared.open_talkback, tlv_int(config.get("a_packet_time"), 20)
        )
        self._connection = shared.quality.connection(self._config)
        self._making = Making.COPY
        self._source = ""
        self._channel = ""
        self._reception = Reception.of(self._config)
        self._pace: deque[object] = deque(maxlen=PACES)
        self._process: asyncio.subprocess.Process | None = None
        self._restarts = 0
        self._started = self._loop.time()
        self._heard_at: float | None = None
        # When the controller last got a keyframe it asked for, and how many.
        self._refreshed_at = -REFRESH_S
        self._refreshed = 0
        self._rtcp: UdpListener | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopped = False
        self._stopping = asyncio.Lock()

    # ------------------------------------------------- what the doorbell does ---

    async def start(self) -> bool:
        """Start sending; False if that failed, then nothing is left behind."""
        self._shared.counters.newest = self
        await self._shared.encoder.ready()
        if self._stopped:  # in the meantime
            return False
        if self._shared.encoder.dark or not self._stays_small():
            self._making = self._shared.encoder.claim(self)
        self._source = self._source_for(self._config)
        self._listen()
        if self._receiver is not None:
            self._receiver.on_heard = self._heard
        if not await self._start_ffmpeg():
            await self.stop()
            return False
        self._shared.counters.sessions += 1
        self._check_later()
        return True

    async def resize(self, config: dict[str, Any]) -> bool:
        """Keep the running stream unless a bigger channel is now needed.

        iOS upgrades the size ~10 s into a session. ffmpeg is only restarted
        when the channel grows, and the old one stops first: both use the same
        ports. ``config`` holds only what changes, so it goes on top of the
        first. False if there is no live view any more.
        """
        if self._stopped:  # it is just ending itself
            return False
        self._config.update(config)
        source = self._source_for(self._config)
        sources = self._shared.sources()
        if (
            sources.rank(source) <= sources.rank(self._source)
            or self._restarts >= MAX_RESTARTS
        ):
            return True
        self._source = source
        self._restarts += 1
        await self._stop_ffmpeg()
        if await self._start_ffmpeg():
            return True
        await self.stop()
        return False

    async def stop(self) -> None:
        """Stop everything and free the ports (idempotent).

        ``on_end`` is not called any more: who stops the view knows.
        """
        self._on_end = lambda: None
        await self._stop()

    def voice(self, payload: bytes) -> None:
        """Send what the controller says to the Intercom."""
        if not self._stopped:
            self._forwarder.send(payload)

    def facts(self) -> dict[str, object]:
        """For the diagnostics: no address and no key."""
        return {
            "asked_for": self._asked_for(),
            "asked_for_kbps": tlv_int(self._config.get("v_max_bitrate"), 0),
            "channel": self._channel,
            "connection": str(self._connection),
            "other_network": self._shared.quality.is_other(
                str(self._config.get("address", ""))
            ),
            "audio_packet_ms": packet_ms(self._config),
            "video": str(self._making),
            "restarts": self._restarts,
            "received": self._reception.facts() if self._reception else None,
            "keyframes_on_request": self._refreshed,
            "chip": list(self._pace),
        }

    def _asked_for(self) -> str:
        config = self._config
        return f"{config.get('width')}x{config.get('height')}@{config.get('fps')}"

    # -------------------------------------------------------------- channel ---

    def _source_for(self, config: dict[str, Any]) -> str:
        asked = int(config.get("height") or HEIGHTS[-1])
        height = self._shared.quality.height(self._connection, asked)
        if self._making in (Making.NIGHT, Making.CARDS):
            height = min(height, NIGHT_HEIGHT)
        elif self._making is Making.CHIP:
            # iOS asks for a small picture first and for a larger one after
            # 10 s. A new start then would stop the picture for seconds.
            height = max(height, HEIGHTS[1])
        return self._shared.sources().for_height(height)

    def _stays_small(self) -> bool:
        """Whether this view gets the Low channel, whatever it asks for.

        By day it is copied, without cards: there they could hardly be read,
        and the video chip is free for a bigger view.
        """
        low = self._shared.quality.low(self._connection)
        return low and self._shared.sources().low is not None

    def _copy_instead(self) -> None:
        """Go on with the camera's own video."""
        self._shared.encoder.release(self)
        self._making = Making.COPY
        self._source = self._source_for(self._config)

    # --------------------------------------------------------------- ffmpeg ---

    async def _command(self) -> tuple[list[str], LiveLayer | None]:
        """Program and arguments, and the info cards."""
        height, layer = 0, None
        shared = self._shared
        look = shared.look()
        if self._making is Making.CHIP and not shared.encoder.tones:
            look = NEUTRAL
        if self._making is not Making.COPY:
            height, layer = await self._cards()
            needed = self._making is Making.NIGHT or (
                self._making is Making.CHIP and look.tone_for_chip() is not None
            )
            if layer is None and not needed:
                # Without cards there is no reason to encode by day.
                self._copy_instead()
        gain_db = shared.gain_db()
        if self._making is Making.CHIP:
            command = chip_command(
                self._source,
                self._config,
                height=height,
                gain_db=gain_db,
                restarts=self._restarts,
                ffmpeg=shared.ffmpeg,
                look=look,
            )
            return command, layer
        video = None
        if self._making is not Making.COPY:
            video = encoded_video_args(
                self._config,
                height=height,
                # ffmpeg gives the chip only widths in steps of 32: not 360.
                hardware=shared.encoder.hardware
                and self._source != shared.sources().low,
                night=self._making is Making.NIGHT,
                bands=layer.bands if layer else (),
                look=look,
            )
        args = live_args(
            self._source,
            self._config,
            gain_db=gain_db,
            restarts=self._restarts,
            video=video,
        )
        return [shared.ffmpeg, *args], layer

    async def _cards(self) -> tuple[int, LiveLayer | None]:
        """Return the height of the encoded video, and its info cards if any."""
        sources = self._shared.sources()
        height = HEIGHTS[sources.rank(self._source)]
        fps = CHIP_FPS
        kind: type[LiveLayer] = ChipLayer
        if self._making is not Making.CHIP:
            fps = NIGHT_FPS if self._making is Making.NIGHT else DAY_FPS
            kind = LiveLayer
            if self._source == sources.high:
                height = NIGHT_HIGH_HEIGHT
        size = (height * 3 // 4, height)  # all channels are portrait 3:4
        facts = VideoFacts(fps, size, channel=self._channel_name())
        layer = kind(lambda at: self._shared.cards(View.LIVE, at, facts), size)
        try:
            return height, layer if await layer.async_prepare() else None
        except Exception:
            _LOGGER.exception("The live view goes without info cards")
            return height, None

    def _channel_name(self) -> str:
        sources = self._shared.sources()
        if self._source == sources.low:
            return "low"
        if self._source == sources.medium:
            return "medium"
        return "high"

    async def _start_ffmpeg(self) -> bool:
        try:
            command, layer = await self._command()
            # The chip is also asked for keyframes there.
            talks = layer is not None or self._making is Making.CHIP
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=(
                    asyncio.subprocess.PIPE if talks else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError) as err:
            _LOGGER.warning("Live view could not start: %s", err)
            self._shared.note("Live view could not start")
            return False
        self._process = process
        if self._stopped:  # in the meantime
            await self._stop_ffmpeg()
            return False
        if layer is not None and process.stdin is not None:
            self._spawn(layer.async_feed(process.stdin))
        self._spawn(self._watch(process))
        self._tell(cards=layer is not None)
        return True

    def _tell(self, *, cards: bool) -> None:
        """Note what is sent from which channel."""
        size = self._asked_for()
        if self._connection is not Connection.HOME:
            size += f" ({self._connection})"
        channel = self._channel = self._channel_name()
        how = " (info cards)" if cards else ""
        if self._making is Making.NIGHT:
            how += " (night picture)"
        elif self._making is Making.CHIP:
            how += " (video chip)"
        _LOGGER.debug("Live view %s from the %s channel", size, channel + how)
        self._shared.note(f"Live view {size} from the {channel}{how} channel")

    async def _stop_ffmpeg(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            await stop_process(process, grace=2)

    async def _watch(self, process: asyncio.subprocess.Process) -> None:
        """End the view when ffmpeg ends by itself, and say why it did.

        An encoded video that fails right away is replaced by the copied one.
        """
        started = self._loop.time()
        assert process.stderr is not None  # noqa: S101 - PIPE above
        reason = await read_errors(process.stderr, self._take_pace)
        code = await process.wait()
        if self._process is not process:
            return  # stopped by us
        self._shared.counters.failed += 1
        _LOGGER.warning("Live view ffmpeg ended (%s): %s", code, reason or "no reason")
        self._shared.note(f"Live view ffmpeg ended ({code}): {reason}")
        early = self._loop.time() - started < EARLY_FAILURE_S
        if (
            self._making is not Making.COPY
            and self._restarts < MAX_RESTARTS
            # The chip's program tells its own failures from the camera's.
            and (code != 0 if self._making is Making.CHIP else early)
        ):
            self._shared.encoder.failed(self)
            self._shared.note("Encoding failed, going on with the normal picture")
            self._copy_instead()
            self._restarts += 1
            if await self._start_ffmpeg():
                return
        await self._end()

    def _take_pace(self, report: str) -> None:
        """Keep a report of ``chip.py``."""
        with contextlib.suppress(ValueError):
            self._pace.append(json.loads(report))

    # ----------------------------------------------------------- controller ---

    def _listen(self) -> None:
        """Listen where the controller sends its reports about the video."""
        try:
            self._rtcp = UdpListener(
                self._loop,
                str(self._config["address"]),
                self._reported,
                int(self._config["v_port"]),
            )
        except OSError as err:
            _LOGGER.debug("Live view: cannot listen for reports: %s", err)
            return
        self._rtcp.start()

    def _reported(self, data: bytes) -> None:
        self._heard()
        if self._reception is not None and self._reception.packet(data):
            self._refresh()

    def _refresh(self) -> None:
        """Send a keyframe now; without one, a lost packet stops the picture."""
        now = self._loop.time()
        if self._making is not Making.CHIP or now - self._refreshed_at < REFRESH_S:
            return
        if self._process is None or (pipe := self._process.stdin) is None:
            return
        if not pipe.is_closing():
            self._refreshed_at = now
            self._refreshed += 1
            pipe.write(KEYFRAME_MESSAGE)

    def _heard(self) -> None:
        self._heard_at = self._loop.time()

    def _check_later(self) -> None:
        self._timer = self._loop.call_later(CHECK_S, self._check)

    def _check(self) -> None:
        """End the view if its controller is gone."""
        reason = self._gone()
        if reason is None:
            self._check_later()
            return
        self._timer = None
        self._shared.counters.abandoned += 1
        _LOGGER.info("Live view ended, the controller is gone: %s", reason)
        self._shared.note(f"Live view ended, the controller is gone: {reason}")
        self._spawn(self._end())

    def _gone(self) -> str | None:
        """Why nobody watches any more, None while someone does."""
        now = self._loop.time()
        if self._heard_at is not None:
            silent = now - self._heard_at
            return f"no sign of it for {silent:.0f} s" if silent >= IDLE_S else None
        if now - self._started >= UNHEARD_S:
            return "it never reported back"
        return None

    # ------------------------------------------------------------------ end ---

    async def _end(self) -> None:
        """End from our side, so the controller can open a new view."""
        if self._stopped:
            return
        await self._stop()
        self._on_end()

    async def _stop(self) -> None:
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._rtcp is not None:
            self._rtcp.close()
            self._rtcp = None
        if self._receiver is not None:
            self._receiver.stop()
        self._shared.counters.talkback_packets += self._forwarder.packets
        self._forwarder.packets = 0
        self._forwarder.close()
        self._shared.encoder.release(self)
        # The doorbell may stop a view that is just ending itself; never cancel
        # that one before its ffmpeg is gone.
        async with self._stopping:
            await self._stop_ffmpeg()
            tasks = self._tasks - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run a task of this view; it is cancelled when the view stops."""
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
