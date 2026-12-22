"""A video made on the Pi's chip, for every live view that shows it.

Drawing cards into a video and giving it a look means to decode and encode it,
and the night picture has to be filtered as well. That is done once for each of
the camera's channels, however many devices watch it: the program that does it
(``chip.py``) sends the finished video to each. The first live view starts it,
the last one ends it.

What all of them see is the same, so the bitrate is what the weakest connection
carries, and the cards speak of everyone.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any, Final, NamedTuple, Protocol

from .chip import (
    KEYFRAME_MESSAGE,
    NO_CAMERA,
    Join,
    bitrate_message,
    join_message,
    leave_message,
)
from .encoder_slot import EncoderSlot
from .ffmpeg import (
    CHIP_FIRST_KBPS,
    CHIP_FPS,
    HEIGHTS,
    NIGHT_FPS,
    NIGHT_HIGH_HEIGHT,
    NIGHT_MIN_KBPS,
    Sources,
    chip_command,
    chip_kbps,
    night_command,
    read_errors,
    stop_process,
)
from .look import NEUTRAL, Look
from .overlay import ChipLayer, LiveLayer, Placed, VideoFacts, View
from .prebuffer import TsPrebuffer
from .quality import AS_ASKED, LiveQuality
from .talkback import SessionOpener

if TYPE_CHECKING:
    from .live_view import LiveView

_LOGGER = logging.getLogger(__name__)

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
    # The last seconds of the high channel, while recording is on.
    buffer: TsPrebuffer | None = None
    # Whether ffmpeg can read the camera's stream without waiting for a keyframe.
    hasty: bool = True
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
    # What the chip makes now, by the channel it is made of and whether it is
    # the night picture.
    videos: dict[tuple[str, bool], SharedVideo] = field(default_factory=dict)

    def channel(self, source: str) -> str:
        """Return the name of a channel."""
        sources = self.sources()
        if source == sources.low:
            return "low"
        return "medium" if source == sources.medium else "high"

    async def draw(
        self,
        facts: Callable[[], VideoFacts],
        size: tuple[int, int],
        kind: type[LiveLayer] = LiveLayer,
    ) -> LiveLayer | None:
        """Draw the cards for a live view; None if there are none."""
        layer = kind(lambda at: self.cards(View.LIVE, at, facts()), size)
        try:
            return layer if await layer.async_prepare() else None
        except Exception:
            _LOGGER.exception("The live view goes without info cards")
            return None


class Watching(NamedTuple):
    """What a live view knows about its controller."""

    # What its connection carries, and packets lost on the way.
    kbps: int
    lost: int | None
    # What it asked for, where it is, and what the owner chose for there.
    asked: tuple[int, int] | None
    connection: str
    quality: str


class Watcher(Protocol):
    """A live view, as its video sees it."""

    def watching(self) -> Watching:
        """Say what is known about the controller."""

    def told(self, news: str) -> None:
        """Hear that the ``first`` picture was sent, or one that is ``live``."""

    def video_ended(self, *, again: bool) -> None:
        """Hear that no more video comes; ``again``: another try may help."""


class SharedVideo:
    """One of the camera's channels with cards and look."""

    def __init__(self, shared: LiveShared, source: str, *, night: bool = False) -> None:
        """Do nothing until somebody joins. ``night`` is the night picture."""
        self._shared = shared
        self.source = source
        self._night = night
        self._loop = asyncio.get_running_loop()
        self._watchers: dict[int, tuple[Watcher, bytes]] = {}
        self._numbers = itertools.count(1)
        # The most that watched at the same time.
        self.most = 0
        self.kbps = CHIP_FIRST_KBPS
        self.from_buffer = False
        self.cards = False
        self.pace: deque[object] = deque(maxlen=PACES)
        # Pictures per second, and how many did not get to the senders. The start
        # leaves some out to catch up, so they count from the next report on.
        self.fps: float | None = None
        self.missed: int | None = None
        self._live = False
        # When a keyframe was last asked for.
        self._refreshed_at = -REFRESH_S
        self._process: asyncio.subprocess.Process | None = None
        self._opening: asyncio.Task[bool] | None = None
        self._closer: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        # Set once the chip is free again.
        self.closed = asyncio.Event()
        self.closing = False

    @property
    def height(self) -> int:
        """How high the pictures are."""
        sources = self._shared.sources()
        if self._night and self.source == sources.high:
            return NIGHT_HIGH_HEIGHT
        return HEIGHTS[sources.rank(self.source)]

    @property
    def full_kbps(self) -> int:
        """What such pictures are worth. In the dark there is always grain."""
        return max(chip_kbps(self.height), NIGHT_MIN_KBPS if self._night else 0)

    @property
    def viewers(self) -> int:
        """How many watch."""
        return len(self._watchers)

    # --------------------------------------------------------- who watches ---

    def join(self, watcher: Watcher, senders: tuple[list[str], list[str]]) -> int:
        """Send it to one more controller; return the number to leave with.

        Then ``opened`` says whether there is a video.
        """
        number = next(self._numbers)
        message = join_message(Join(number, *senders))
        self._watchers[number] = watcher, message
        self.most = max(self.most, len(self._watchers))
        if self._opening is None:
            self._opening = self._loop.create_task(self._open())
        elif self._write(message):
            # It starts with a keyframe, which is one for all.
            self._refreshed_at = self._loop.time()
            self.adapt()
        return number

    async def opened(self) -> bool:
        """Wait for it. False: nothing to draw, the camera's own video will do.

        OSError or ValueError if it cannot be made.
        """
        assert self._opening is not None  # noqa: S101 - somebody joined
        return await asyncio.shield(self._opening)

    async def leave(self, number: int) -> None:
        """Send it to one less, and end it after the last one."""
        if self._watchers.pop(number, None) is None:
            return
        if not self._watchers:
            await self.close()
            return
        self._write(leave_message(number))
        self.adapt()

    # ------------------------------------------------------------- program ---

    async def _open(self) -> bool:
        """Start the program; False if there is nothing for it to do."""
        try:
            shared = self._shared
            tones = shared.encoder.tones or self._night
            look = shared.look() if tones else NEUTRAL
            size = self.height * 3 // 4, self.height  # all are portrait 3:4
            layer = await shared.draw(lambda: self.facts(size), size, ChipLayer)
            if not (self._night or layer or look.tone_for_chip()):
                self._discard()
                return False
            self.cards = layer is not None
            self.kbps = self._carried()
            if self._night:
                await self._run(self._night_command(look), layer)
            else:
                await self._run_from_buffer(look, layer)
        except BaseException:
            self._discard()
            raise
        return True

    def _night_command(self, look: Look) -> list[str]:
        shared = self._shared
        return night_command(
            self.source,
            height=self.height,
            kbps=self.kbps,
            gain_db=shared.gain_db(),
            ffmpeg=shared.ffmpeg,
            look=look,
            hasty=shared.hasty,
        )

    async def _run_from_buffer(self, look: Look, layer: LiveLayer | None) -> None:
        """Start with what the video buffer has, if it runs.

        It has the high channel. For a smaller one the chip makes that smaller.
        """
        shared = self._shared
        source, smaller = self.source, 0
        high = shared.sources().high
        if shared.buffer is not None and (source == high or shared.encoder.scales):
            self.from_buffer = shared.buffer.flowing
        reader: int | None = None
        writer: IO[bytes] | None = None
        if self.from_buffer:
            if source != high:
                source, smaller = high, self.height
            reader, end = os.pipe()
            writer = os.fdopen(end, "wb", 0)
        command = chip_command(
            source,
            kbps=self.kbps,
            gain_db=shared.gain_db(),
            ffmpeg=shared.ffmpeg,
            look=look,
            height=smaller,
            start=reader,
            hasty=shared.hasty,
        )
        try:
            await self._run(command, layer, () if reader is None else (reader,))
        except BaseException:
            if writer is not None:
                writer.close()
            raise
        finally:
            if reader is not None:
                os.close(reader)
        if writer is not None and shared.buffer is not None:
            self._spawn(shared.buffer.pour(writer))

    async def _run(
        self, command: list[str], layer: LiveLayer | None, files: tuple[int, ...] = ()
    ) -> None:
        self._process = process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=files,
        )
        for _, message in self._watchers.values():
            self._write(message)
        if layer is not None and process.stdin is not None:
            self._spawn(layer.async_feed(process.stdin))
        self._spawn(self._watch(process))

    async def _watch(self, process: asyncio.subprocess.Process) -> None:
        """Tell the live views when the program ends by itself, and why it did."""
        assert process.stderr is not None  # noqa: S101 - PIPE above
        reason = await read_errors(process.stderr, self._report)
        code = await process.wait()
        if self.closing:
            return
        shared = self._shared
        shared.counters.failed += 1
        _LOGGER.warning("Live view ffmpeg ended (%s): %s", code, reason or "no reason")
        shared.note(f"Live view ffmpeg ended ({code}): {reason}")
        again = False
        if code == NO_CAMERA and shared.hasty:
            shared.hasty = False
            shared.note("The camera's stream needs more time, trying again")
            again = True
        elif code not in (0, NO_CAMERA):
            # The program tells its own failures from the camera's.
            shared.encoder.failed(self)
            shared.note("Encoding failed, going on with the normal picture")
            again = True
        watchers = [watcher for watcher, _ in self._watchers.values()]
        self._watchers.clear()
        await self.close()
        for watcher in watchers:
            watcher.video_ended(again=again)

    async def close(self) -> None:
        """End the program; only then the chip is free for another one."""
        if not self.closing:
            self.closing = True
            # By itself: whoever waits for it may be cancelled.
            closer = self._close(asyncio.current_task())
            self._closer = self._loop.create_task(closer)
        await self.closed.wait()

    async def _close(self, caller: asyncio.Task[Any] | None) -> None:
        try:
            if self._opening is not None:
                with contextlib.suppress(OSError, ValueError):
                    await asyncio.shield(self._opening)
            if self._process is not None:
                await stop_process(self._process, grace=2)
            tasks = self._tasks - {caller}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._discard()

    def _discard(self) -> None:
        """Let the next live view start a new one."""
        self.closing = True
        key = self.source, self._night
        if self._shared.videos.get(key) is self:
            del self._shared.videos[key]
        self._shared.encoder.release(self)
        self.closed.set()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run a task of this video; it is cancelled when that ends."""
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -------------------------------------------------------- what it says ---

    def _report(self, report: str) -> None:
        """Take a report of ``chip.py``."""
        with contextlib.suppress(ValueError, KeyError, TypeError):
            told = json.loads(report)
            if news := told.get("news"):
                self._live |= news == "live"
                if joined := self._watchers.get(told["to"]):
                    joined[0].told(str(news))
                return
            if gone := told.get("gone"):
                self._gone(gone, str(told["why"]))
                return
            self.pace.append(told)
            self.fps = round(told["out"][0] / told["seconds"], 1)
            if self.missed is not None:
                self.missed += told["missing"] + told["left_out"]
            elif self._live:
                self.missed = 0

    def _gone(self, number: int, why: str) -> None:
        """Go on without a live view whose ffmpeg ended."""
        if (joined := self._watchers.get(number)) is None:
            return
        self._shared.counters.failed += 1
        _LOGGER.warning("Live view ffmpeg ended: %s", why)
        self._shared.note(f"Live view ffmpeg ended: {why}")
        # It leaves by itself.
        joined[0].video_ended(again=True)

    # ------------------------------------------------- what it is asked for ---

    def facts(self, size: tuple[int, int] | None = None) -> VideoFacts:
        """Return what the cards can say about the video now."""
        watching = [watcher.watching() for watcher, _ in self._watchers.values()]
        lost = [each.lost for each in watching if each.lost is not None]
        one = watching[0] if len(watching) == 1 else None
        fps = NIGHT_FPS if self._night else CHIP_FPS
        return VideoFacts(
            fps if self.fps is None else round(self.fps),
            size,
            kbps=self.kbps,
            channel=self._shared.channel(self.source),
            asked=one.asked if one else None,
            connection=one.connection if one else None,
            quality=one.quality if one else None,
            # The night's filters fill gaps, so nobody knows of any.
            missing=None if self._night else self.missed,
            # They all see the same pictures, but each loses its own packets.
            lost=max(lost) if lost else None,
            viewers=max(1, len(watching)),
        )

    def _carried(self) -> int:
        """Return the bitrate that arrives everywhere."""
        carried = [watcher.watching().kbps for watcher, _ in self._watchers.values()]
        return min((self.full_kbps, *carried))

    def adapt(self) -> None:
        """Send as much as arrives everywhere."""
        if (kbps := self._carried()) != self.kbps:
            self.kbps = kbps
            self._write(bitrate_message(kbps))

    def refresh(self, round_trip_s: float) -> bool:
        """Send a keyframe now; without one, a lost packet stops the picture.

        Controllers ask until they have one. Those that asked before the last one
        can have arrived need no other: that would only fill the connection.
        """
        now = self._loop.time()
        if now - self._refreshed_at < REFRESH_S + round_trip_s:
            return False
        if not self._write(KEYFRAME_MESSAGE):
            return False
        self._refreshed_at = now
        return True

    def _write(self, message: bytes) -> bool:
        """Send the program a message; False if it does not run."""
        pipe = self._process.stdin if self._process else None
        if pipe is None or pipe.is_closing():
            return False
        pipe.write(message)
        return True
