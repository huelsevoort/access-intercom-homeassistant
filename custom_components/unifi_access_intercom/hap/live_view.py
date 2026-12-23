"""A live view of a HomeKit doorbell, from its first packet to its end.

It runs itself: it picks the size, watches what the video chip makes in it
(``SharedVideo``) or sends the camera's own video, which ffmpeg encodes where
an option needs that and there is no chip (``EncoderSlot``), carries the
controller's voice to the Intercom, goes on after a failure of the encoder,
and ends once its controller is gone. The doorbell only starts, resizes and
stops it.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Coroutine
from typing import Any, Final

from .bandwidth import Bandwidth
from .encoder_slot import EARLY_FAILURE_S, Making
from .ffmpeg import (
    CHIP_FIRST_KBPS,
    CHIP_FIRST_KBPS_AWAY,
    DAY_FPS,
    HEIGHTS,
    NIGHT_FPS,
    NIGHT_HEIGHT,
    NIGHT_HIGH_HEIGHT,
    chip_viewer,
    encoded_video_args,
    live_args,
    read_errors,
    stop_process,
    tlv_int,
)
from .live import Reception, TalkbackReceiver, UdpListener
from .overlay import LiveLayer, VideoFacts
from .quality import Connection, packet_ms
from .shared_video import CHANNELS, Level, LiveShared, SharedVideo, Watching
from .talkback import TalkbackForwarder

_LOGGER = logging.getLogger(__name__)

# ffmpeg is restarted at most this often per live view: the RTP sequence
# numbers must not wrap (see ``live_args``).
MAX_RESTARTS: Final = 2
# A controller that was heard and is silent for this long is gone.
IDLE_S: Final = 30.0
# Some networks drop RTCP; such a live view ends at the latest after this.
UNHEARD_S: Final = 3600.0
CHECK_S: Final = 10.0
# How often the bitrate follows how the video arrives.
ADAPT_S: Final = 1.0
# Changes of the size that diagnostics show.
CHANGES: Final = 8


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
        # Which of the channels is shown.
        self._rank = 0
        # What the chip makes, and by which number this view is known there.
        self._level: Level | None = None
        self._number: int | None = None
        # Or the ffmpeg of this view alone, and its claim to encode.
        self._process: asyncio.subprocess.Process | None = None
        self._place: object = None
        self._cards = False
        self._reception = Reception.of(self._config)
        self._bandwidth: Bandwidth | None = None
        # When the first picture was sent and when the video was the one of now,
        # in seconds since the controller asked for it.
        self._moments: dict[str, float] = {}
        # Which channel it got when, for as long as the picture may change.
        self._channels: deque[tuple[float, str]] = deque(maxlen=CHANGES)
        self._restarts = 0
        self._started = self._loop.time()
        self._heard_at: float | None = None
        # How many keyframes were made because the controller asked.
        self._refreshed = 0
        self._rtcp: UdpListener | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._adapting: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopped = False
        self._stopping = asyncio.Lock()

    # ------------------------------------------------- what the doorbell does ---

    async def start(self) -> bool:
        """Start sending; False if that failed, then nothing is left behind."""
        self._shared.counters.recent.appendleft(self)
        await self._shared.encoder.ready()
        if self._stopped:  # in the meantime
            return False
        self._listen()
        if self._receiver is not None:
            self._receiver.on_heard = self._heard
        if not await self._begin():
            await self.stop()
            return False
        self._shared.counters.sessions += 1
        self._check_later()
        return True

    async def resize(self, config: dict[str, Any]) -> bool:
        """Keep the running stream unless a bigger picture is now needed.

        iOS upgrades the size ~10 s into a session. The chip can change it on the
        way. Any other stream has to start anew, and the old one stops first: both
        use the same ports. ``config`` holds only what changes, so it goes on top
        of the first. False if there is no live view any more.
        """
        if self._stopped:  # it is just ending itself
            return False
        before = self._wanted()
        self._config.update(config)
        wanted = self._wanted()
        if self._level and self._making.on_chip:
            if self._rank < before:  # the connection carries no more
                return True
            level = self._level.video.level_for(self._height())
            if wanted > self._rank and self._change(level):
                return True
        if wanted <= self._rank or self._restarts >= MAX_RESTARTS:
            return True
        self._restarts += 1
        await self._stop_sending()
        if await self._begin():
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
        # Of the camera's own video nobody knows how it flows.
        level = self._level if self._making.on_chip else None
        return {
            "asked_for": self._asked_for(),
            "asked_for_kbps": tlv_int(self._config.get("v_max_bitrate"), 0),
            "open": not self._stopped,
            "channel": CHANNELS[self._rank],
            # When it got which one, in seconds since it was opened.
            "channels": list(self._channels),
            "connection": str(self._connection),
            "other_network": self._shared.quality.is_other(
                str(self._config.get("address", ""))
            ),
            "audio_packet_ms": packet_ms(self._config),
            "video": str(self._making),
            "viewers": level.most if level else 1,
            "restarts": self._restarts,
            "received": self._reception.facts() if self._reception else None,
            "keyframes_on_request": self._refreshed,
            "from_buffer": level is not None and level.video.from_buffer,
            "seconds_until": self._moments,
            "kbps": level.kbps if level else None,
            # What this connection alone would get.
            "carries_kbps": self._bandwidth.kbps if self._bandwidth else None,
            "fps": level.fps if level else None,
            "pictures_missed": level.facts().missing if level else None,
            "chip": list(level.pace) if level else [],
        }

    def _asked_for(self) -> str:
        config = self._config
        return f"{config.get('width')}x{config.get('height')}@{config.get('fps')}"

    # -------------------------------------------------------------- channel ---

    def _height(self) -> int:
        """Return how high the picture should be."""
        quality, making = self._shared.quality, self._making
        asked = int(self._config.get("height") or HEIGHTS[-1])
        height = quality.height(self._connection, asked)
        if making.on_chip and not quality.low(self._connection):
            # iOS asks for a small picture first and for a larger one after
            # 10 s. A new start then would stop the picture for seconds.
            height = max(height, HEIGHTS[1])
        if making not in (Making.COPY, Making.CHIP):
            height = min(height, NIGHT_HEIGHT)
        return height

    def _source_for(self) -> str:
        return self._shared.sources().for_height(self._height())

    def _wanted(self) -> int:
        """Return the rank of the channel that was asked for."""
        if self._level and self._making.on_chip:
            return self._level.video.level_for(self._height()).rank
        return self._shared.sources().rank(self._source_for())

    async def _begin(self) -> bool:
        """Start sending the right size, made by whoever can."""
        try:
            if not await self._join():
                await self._start_ffmpeg()
        except (OSError, ValueError) as err:
            _LOGGER.warning("Live view could not start: %s", err)
            self._shared.note("Live view could not start")
            return False
        if self._stopped:  # in the meantime
            await self._stop_sending()
            return False
        self._tell()
        return True

    # ----------------------------------------------------- the chip's video ---

    async def _join(self) -> bool:
        """Watch what the chip makes; False if it makes nothing."""
        shared = self._shared
        while (video := shared.video) and video.closing:
            # The chip is not free before that.
            await video.closed.wait()
        if video is None:
            video = SharedVideo(shared, night=shared.encoder.dark)
            self._making = shared.encoder.claim(video)
            if not self._making.on_chip:
                self._place = video
                return False
            shared.video = video
        # Who comes after dusk sees what the others see.
        self._making = Making.CHIP_NIGHT if video.night else Making.CHIP
        self._level = level = video.level_for(self._height())
        self._rank = level.rank
        self._limit_bitrate(level)
        senders = chip_viewer(
            self._config, restarts=self._restarts, ffmpeg=shared.ffmpeg
        )
        self._number = level.join(self, senders)
        if await level.opened():
            self._cards = level.cards
            return True
        # Without cards there is no reason to encode by day.
        await self._stop_sending()
        self._making = Making.COPY
        return False

    def _limit_bitrate(self, level: Level) -> None:
        """Send no more than the video is worth, and little at first."""
        if self._bandwidth is None:
            first = CHIP_FIRST_KBPS_AWAY
            if self._connection is not Connection.AWAY:
                # At home there is no need to make it worse for the others.
                first = max(CHIP_FIRST_KBPS, level.kbps)
            self._bandwidth = Bandwidth(first, level.full_kbps)
        self._bandwidth.most = level.full_kbps

    def watching(self) -> Watching:
        """Say what is known about the controller."""
        assert self._bandwidth is not None  # noqa: S101 - set before it joins
        asked = self._facts()
        return Watching(
            *(self._bandwidth.kbps, asked.lost, asked.asked),
            *(str(asked.connection), str(asked.quality)),
        )

    def told(self, news: str) -> None:
        """Note when the ``first`` picture was sent, and one that is ``live``."""
        seconds = round(self._loop.time() - self._started, 2)
        self._moments.setdefault(news, seconds)
        if news == "first" and self._adapting is None and not self._stopped:
            self._adapting = self._loop.call_later(ADAPT_S, self._adapt)

    def _fit(self, bandwidth: Bandwidth, level: Level) -> None:
        """Change to a size that suits what the connection carries."""
        smaller, larger = level.video.beside(level)
        if smaller and bandwidth.too_little(smaller.full_kbps):
            self._change(smaller)
        elif larger and larger.rank <= self._wanted() and bandwidth.plenty():
            self._change(larger)

    def _change(self, level: Level) -> bool:
        """Show another size from its next keyframe on; False if there is none."""
        old, number, bandwidth = self._level, self._number, self._bandwidth
        if old is None or number is None or bandwidth is None:
            return False
        if "first" not in self._moments or old.find(number) is not self:
            return False  # it just starts, or ends
        bandwidth.resize(level.full_kbps, level.kbps if level.viewers else 0)
        self._level, self._rank = level, level.rank
        level.take(number, old)
        self._tell()
        return True

    def video_ended(self, *, again: bool) -> None:
        """Go on with another video if that may help."""
        if not self._stopped:
            self._spawn(self._go_on(again=again))

    async def _go_on(self, *, again: bool) -> None:
        await self._stop_sending()
        if again and self._restarts < MAX_RESTARTS:
            self._restarts += 1
            if await self._begin():
                return
        await self._end()

    # --------------------------------------------------------------- ffmpeg ---

    async def _start_ffmpeg(self) -> None:
        """Send the camera's video from here, encoded or as it is."""
        shared = self._shared
        self._pick()
        layer, video = None, None
        if self._making is not Making.COPY:
            layer, video = await self._encoded()
        args = live_args(
            self._source,
            self._config,
            gain_db=shared.gain_db(),
            restarts=self._restarts,
            video=video,
        )
        self._cards = layer is not None
        self._process = process = await asyncio.create_subprocess_exec(
            *(shared.ffmpeg, *args),
            stdin=asyncio.subprocess.PIPE if layer else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        if self._stopped:  # in the meantime
            return
        if layer is not None and process.stdin is not None:
            self._spawn(layer.async_feed(process.stdin))
        self._spawn(self._watch(process))

    def _pick(self) -> None:
        """Pick the channel to send."""
        self._source = self._source_for()
        self._rank = self._shared.sources().rank(self._source)

    async def _encoded(self) -> tuple[LiveLayer | None, list[str] | None]:
        """Return the cards and how ffmpeg encodes the video, if it is to."""
        shared = self._shared
        night = self._making is Making.NIGHT
        sources = shared.sources()
        height = HEIGHTS[self._rank]
        if self._source == sources.high:
            height = NIGHT_HIGH_HEIGHT
        fps = NIGHT_FPS if night else DAY_FPS
        size = (height * 3 // 4, height)  # all channels are portrait 3:4
        layer = await shared.draw(lambda: self._facts(fps, size), size)
        if layer is None and not night:
            # Without cards there is no reason to encode by day.
            shared.encoder.release(self._place)
            self._making = Making.COPY
            self._pick()
            return None, None
        return layer, encoded_video_args(
            self._config,
            height=height,
            night=night,
            bands=layer.bands if layer else (),
            sheet=layer.sheet if layer else None,
            look=shared.look(),
        )

    def _facts(self, fps: int = 0, size: tuple[int, int] | None = None) -> VideoFacts:
        """Return what the cards can say about the video of this view."""
        config = self._config
        asked = int(config.get("width") or 0), int(config.get("height") or 0)
        reception = self._reception
        return VideoFacts(
            *(fps, size),
            channel=CHANNELS[self._rank],
            asked=asked if all(asked) else None,
            connection=str(self._connection),
            quality=str(self._shared.quality.chosen(self._connection)),
            lost=max(0, reception.lost) if reception and reception.reports else None,
        )

    def _tell(self) -> None:
        """Note what is sent from which channel."""
        size = self._asked_for()
        if self._connection is not Connection.HOME:
            size += f" ({self._connection})"
        channel = CHANNELS[self._rank]
        seconds = round(self._loop.time() - self._started, 1)
        self._channels.append((seconds, channel))
        how = " (info cards)" if self._cards else ""
        if self._making in (Making.NIGHT, Making.CHIP_NIGHT):
            how += " (night picture)"
        if self._making.on_chip and self._level:
            how += " (video chip)"
            if (viewers := self._level.viewers) > 1:
                how += f" ({viewers} viewers)"
        _LOGGER.debug("Live view %s from the %s channel", size, channel + how)
        self._shared.note(f"Live view {size} from the {channel}{how} channel")

    async def _stop_sending(self) -> None:
        number, self._number = self._number, None
        if self._level is not None and number is not None:
            await self._level.leave(number)
        process, self._process = self._process, None
        if process is not None:
            await stop_process(process, grace=2)
        self._shared.encoder.release(self._place)

    async def _watch(self, process: asyncio.subprocess.Process) -> None:
        """End the view when ffmpeg ends by itself, and say why it did.

        An encoded video that fails right away is replaced by the copied one.
        """
        started = self._loop.time()
        assert process.stderr is not None  # noqa: S101 - PIPE above
        reason = await read_errors(process.stderr)
        code = await process.wait()
        if self._process is not process:
            return  # stopped by us
        shared = self._shared
        shared.counters.failed += 1
        _LOGGER.warning("Live view ffmpeg ended (%s): %s", code, reason or "no reason")
        shared.note(f"Live view ffmpeg ended ({code}): {reason}")
        early = self._loop.time() - started < EARLY_FAILURE_S
        again = early and self._making is not Making.COPY
        if again:
            shared.encoder.failed(self._place)
            shared.note("Encoding failed, going on with the normal picture")
        await self._go_on(again=again)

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
        """Have a keyframe sent now, unless one is on its way."""
        round_trip = self._reception.round_trip_ms if self._reception else None
        wait = round_trip[0] / 1000 if round_trip else 0
        if self._number is not None and self._level and self._level.refresh(wait):
            self._refreshed += 1

    def _adapt(self) -> None:
        """Send as much as arrives."""
        self._adapting = self._loop.call_later(ADAPT_S, self._adapt)
        lost = self._reception.take_loss() if self._reception else None
        if self._number is not None and self._bandwidth and self._level:
            self._bandwidth.adapt(lost)
            self._fit(self._bandwidth, self._level)
            self._level.adapt()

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
        if self._adapting is not None:
            self._adapting.cancel()
            self._adapting = None
        if self._rtcp is not None:
            self._rtcp.close()
            self._rtcp = None
        if self._receiver is not None:
            self._receiver.stop()
        self._shared.counters.talkback_packets += self._forwarder.packets
        self._forwarder.packets = 0
        self._forwarder.close()
        # The doorbell may stop a view that is just ending itself; never cancel
        # that one before its ffmpeg is gone.
        async with self._stopping:
            await self._stop_sending()
            tasks = self._tasks - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run a task of this view; it is cancelled when the view stops."""
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
