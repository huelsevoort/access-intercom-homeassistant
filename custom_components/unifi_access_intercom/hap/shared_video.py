"""A video made on the Pi's chip, for every live view that shows it.

Drawing cards into a video and giving it a look means to decode and encode it,
and the night picture has to be filtered as well. That is done once for each
doorbell, however many devices watch: one program (``chip.py``) decodes the
video, makes each size of it that is wanted (``Level``) and sends that to each
device. The first live view starts it, the last one ends it.

Who shows the same size sees the same pictures, so the bitrate is what the
weakest of their connections carries, and the cards speak of all of them.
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
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Protocol

from .chip import (
    KEYFRAME_MESSAGE,
    NO_CAMERA,
    Join,
    Move,
    bitrate_message,
    for_level,
    join_message,
    leave_message,
    move_message,
)
from .encoder_slot import EncoderSlot
from .ffmpeg import (
    CHIP_FIRST_KBPS,
    CHIP_FPS,
    CHIP_HEIGHTS,
    HEIGHTS,
    NIGHT_FPS,
    NIGHT_HEIGHT,
    NIGHT_HIGH_HEIGHT,
    NIGHT_MIN_KBPS,
    Senders,
    Sources,
    Start,
    chip_command,
    chip_kbps,
    fine_night_command,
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

# The camera's channels, the smallest first: their heights are ``HEIGHTS``.
CHANNELS: Final = ("low", "medium", "high")
# Reports of ``chip.py`` that are kept, one every 5 s.
PACES: Final = 12
# Live views that diagnostics still know: the newest and those before it.
RECENT: Final = 4
# A keyframe is large: not more of them than this, however often one is wanted.
REFRESH_S: Final = 0.5
# The program ends within 2 s, or is killed. If it is still there after this many
# seconds, it waits for the chip inside of the kernel, and nothing can end it.
STUCK_S: Final = 5.0


@dataclass(slots=True)
class LiveCounters:
    """What diagnostics show about all live views of a doorbell."""

    sessions: int = 0
    # Those that ended by themselves: ffmpeg failed, controller gone.
    failed: int = 0
    abandoned: int = 0
    talkback_packets: int = 0
    # The last ones, open or not; the newest comes first.
    recent: deque[LiveView] = field(default_factory=lambda: deque(maxlen=RECENT))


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
    # The last seconds of the high channel, while recording is on, and of the
    # medium one for the night picture.
    buffer: TsPrebuffer | None = None
    night_buffer: TsPrebuffer | None = None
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
    # What the chip makes now.
    video: SharedVideo | None = None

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


class Level:
    """The video in one size, from the first live view that shows it to the last."""

    def __init__(self, video: SharedVideo, channel: str, height: int) -> None:
        """Do nothing until somebody joins. ``channel`` is what it is called."""
        self._video = video
        self.channel = channel
        self.height = height
        self._loop = asyncio.get_running_loop()
        # Who came from another level has its senders already.
        self._watchers: dict[int, tuple[Watcher, Senders | None]] = {}
        # The most that watched at the same time.
        self.most = 0
        # Whether the chip has no room for it next to the others.
        self.full = False
        self.kbps = CHIP_FIRST_KBPS
        self.cards = False
        self.pace: deque[object] = deque(maxlen=PACES)
        # Pictures per second, and how many did not get to the senders. The start
        # leaves some out to catch up, so they count from the next report on.
        self.fps: float | None = None
        self.missed: int | None = None
        self._live = False
        # When a keyframe was last asked for.
        self._refreshed_at = -REFRESH_S
        self._opening: asyncio.Task[bool] | None = None
        self._feeding: asyncio.Task[None] | None = None

    @property
    def rank(self) -> int:
        """Its place in the order of the channels."""
        return CHANNELS.index(self.channel)

    @property
    def size(self) -> tuple[int, int]:
        """How large the pictures are; all are portrait 3:4."""
        return self.height * 3 // 4, self.height

    @property
    def full_kbps(self) -> int:
        """What such pictures are worth. In the dark there is always grain."""
        night = NIGHT_MIN_KBPS if self._video.night else 0
        return max(chip_kbps(self.height), night)

    @property
    def viewers(self) -> int:
        """How many watch."""
        return len(self._watchers)

    @property
    def video(self) -> SharedVideo:
        """What it is made of."""
        return self._video

    # --------------------------------------------------------- who watches ---

    def join(self, watcher: Watcher, senders: Senders) -> int:
        """Send it to one more controller; return the number to leave with.

        Then ``opened`` says whether there is a video.
        """
        number = self._video.next_number()
        self._add(number, watcher, senders)
        return number

    def take(self, number: int, other: Level) -> None:
        """Send this to somebody who watches another level, without a gap."""
        self._add(number, other.release(number), None)

    def release(self, number: int) -> Watcher:
        """Give up somebody who gets another level as soon as that is made."""
        watcher, _ = self._watchers.pop(number)
        self._video.spawn(self._go_on())
        return watcher

    def _add(self, number: int, watcher: Watcher, senders: Senders | None) -> None:
        self._watchers[number] = watcher, senders
        self.most = max(self.most, len(self._watchers))
        if self._opening is None:
            self._opening = self._loop.create_task(self._open())
        elif self._opening.done() and self._welcome(number):
            # It starts with a keyframe, which is one for all.
            self._refreshed_at = self._loop.time()

    async def opened(self) -> bool:
        """Wait for it. False: nothing to draw, the camera's own video will do.

        OSError or ValueError if it cannot be made.
        """
        assert self._opening is not None  # noqa: S101 - somebody joined
        return await asyncio.shield(self._opening)

    async def _open(self) -> bool:
        """Have it made, with its cards from the first picture on."""
        shared = self._video.shared
        layer = await shared.draw(self.facts, self.size, ChipLayer)
        self.cards = layer is not None
        if not await self._video.run(cards=self.cards):
            return False
        for number in list(self._watchers):
            self._welcome(number)
        if layer is not None and self._watchers and (pipe := self._video.pipe):
            self._feeding = self._video.spawn(layer.async_feed(pipe))
        return True

    def _welcome(self, number: int) -> bool:
        """Have it sent to one more; False if the program does not run."""
        self.kbps = self._carried()
        _, senders = self._watchers[number]
        if senders is None:
            message = move_message(Move(number, self.height, self.kbps))
        else:
            message = join_message(Join(number, self.height, self.kbps, *senders))
        return self._video.write(message)

    async def leave(self, number: int) -> None:
        """Send it to one less; after the last one it is not made any more."""
        if self._watchers.pop(number, None) is None:
            return
        self._video.write(leave_message(number))
        await self._go_on()

    async def _go_on(self) -> None:
        """Go on for those who are left; end if there are none."""
        if self._watchers:
            self.adapt()
            return
        if self._feeding is not None:
            self._feeding.cancel()
        await self._video.left(self)

    def disband(self) -> list[Watcher]:
        """Return who watched: nobody does any more."""
        watchers = [watcher for watcher, _ in self._watchers.values()]
        self._watchers.clear()
        return watchers

    def find(self, number: int) -> Watcher | None:
        """Return who has this number."""
        joined = self._watchers.get(number)
        return joined[0] if joined else None

    # -------------------------------------------------------- what it says ---

    def sent(self, number: int, news: str) -> None:
        """Hear that somebody got the first picture, or one that is live."""
        self._live |= news == "live"
        if watcher := self.find(number):
            watcher.told(news)

    def flows(self, report: dict[str, Any]) -> None:
        """Take a report on how the video flows."""
        self.pace.append(report)
        self.fps = round(report["out"][0] / report["seconds"], 1)
        if self.missed is not None:
            self.missed += report["missing"] + report["left_out"]
        elif self._live:
            self.missed = 0

    def facts(self) -> VideoFacts:
        """Return what the cards can say about the video now."""
        watching = [watcher.watching() for watcher, _ in self._watchers.values()]
        lost = [each.lost for each in watching if each.lost is not None]
        one = watching[0] if len(watching) == 1 else None
        night = self._video.night
        fps = NIGHT_FPS if night else CHIP_FPS
        return VideoFacts(
            fps if self.fps is None else round(self.fps),
            self.size,
            kbps=self.kbps,
            channel=self.channel,
            asked=one.asked if one else None,
            connection=one.connection if one else None,
            quality=one.quality if one else None,
            # Filters that also decode fill gaps, so nobody knows of any.
            missing=None if night and not self._video.fine else self.missed,
            # They all see the same pictures, but each loses its own packets.
            lost=max(lost) if lost else None,
            viewers=max(1, len(watching)),
        )

    # ------------------------------------------------- what it is asked for ---

    def _carried(self) -> int:
        """Return the bitrate that arrives everywhere."""
        carried = [watcher.watching().kbps for watcher, _ in self._watchers.values()]
        return min((self.full_kbps, *carried))

    def adapt(self) -> None:
        """Send as much as arrives everywhere."""
        if (kbps := self._carried()) != self.kbps:
            self.kbps = kbps
            self._tell(bitrate_message(kbps))

    def refresh(self, round_trip_s: float) -> bool:
        """Send a keyframe now; without one, a lost packet stops the picture.

        Controllers ask until they have one. Those that asked before the last one
        can have arrived need no other: that would only fill the connection.
        """
        now = self._loop.time()
        if now - self._refreshed_at < REFRESH_S + round_trip_s:
            return False
        if not self._tell(KEYFRAME_MESSAGE):
            return False
        self._refreshed_at = now
        return True

    def _tell(self, message: bytes) -> bool:
        return self._video.write(for_level(self.height, message))


class SharedVideo:
    """The camera's video with cards and look, in every size.

    The program decodes the high channel once, from the video buffer on if that
    runs, and makes each ``Level`` of it that somebody watches. The night picture
    comes filtered from ffmpeg, which the full size would be too much for. If the
    chip makes the high channel smaller first, the picture is ``fine``. If not, it
    is made of the medium channel, which has a buffer of its own in the dark.
    """

    def __init__(self, shared: LiveShared, *, night: bool = False) -> None:
        """Do nothing until somebody joins a level."""
        self.shared = shared
        self.night = night
        self._loop = asyncio.get_running_loop()
        sources = shared.sources()
        self.source = sources.high
        self.fine = night and shared.encoder.fine
        heights: Sequence[int] = CHIP_HEIGHTS
        if night and sources.medium and not self.fine:
            self.source, heights = sources.medium, HEIGHTS[:2]
        sizes = list(zip(CHANNELS, heights, strict=False))
        if night and self.source == sources.high:
            # The processor can only filter a smaller one, or only make that.
            height = NIGHT_HEIGHT if self.fine else NIGHT_HIGH_HEIGHT
            sizes = [sizes[0], (CHANNELS[2], height)]
        # The largest first.
        self.levels = [Level(self, *size) for size in reversed(sizes)]
        self._numbers = itertools.count(1)
        self.from_buffer = False
        # Whether somebody already had a live picture.
        self._worked = False
        self._process: asyncio.subprocess.Process | None = None
        self._starting: asyncio.Task[None] | None = None
        self._closer: asyncio.Task[None] | None = None
        self._stuck: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        # Set once the chip is free again, or never will be.
        self.closed = asyncio.Event()
        self.closing = False

    def level_for(self, height: int) -> Level:
        """Return the smallest that is high enough, if the chip has room for it.

        What counts is the camera's channel of that name, one of the ``HEIGHTS``.
        """
        levels = [each for each in self.levels if not each.full] or self.levels
        high_enough = (e for e in reversed(levels) if HEIGHTS[e.rank] >= height)
        return next(high_enough, levels[0])

    def beside(self, level: Level) -> tuple[Level | None, Level | None]:
        """Return the next smaller and the next larger one, if there is room."""
        at = self.levels.index(level)
        larger = self.levels[at - 1] if at else None
        smaller = next(iter(self.levels[at + 1 :]), None)
        return (
            None if smaller is None or smaller.full else smaller,
            None if larger is None or larger.full else larger,
        )

    def next_number(self) -> int:
        """Return a number for somebody who joins."""
        return next(self._numbers)

    async def left(self, level: Level) -> None:
        """Hear that nobody watches a level any more; end after the last one."""
        # Who comes next starts anew, and this one keeps what it knows.
        new = Level(self, level.channel, level.height)
        new.full = level.full
        self.levels[self.levels.index(level)] = new
        if not level.full:
            for each in self.levels:  # now there may be room
                each.full = False
        if not any(each.viewers for each in self.levels):
            await self.close()

    # ------------------------------------------------------------- program ---

    async def run(self, *, cards: bool) -> bool:
        """Start the program, unless it runs; False if it has nothing to do."""
        if self._starting is None:
            shared = self.shared
            look = shared.look() if shared.encoder.tones or self.night else NEUTRAL
            wanted = self.night or cards or look.tone_for_chip()
            if self.closing or not wanted:
                return False
            self._starting = self._loop.create_task(self._start(look))
        await asyncio.shield(self._starting)
        return True

    def _command(self, look: Look, start: Start | None) -> list[str]:
        shared = self.shared
        if self.fine:
            return fine_night_command(
                self.source,
                heights=[each.height for each in self.levels],
                gain_db=shared.gain_db(),
                ffmpeg=shared.ffmpeg,
                look=look,
                hasty=shared.hasty,
                start=start.pipe if start else None,
            )
        if self.night:
            return night_command(
                self.source,
                heights=[each.height for each in self.levels],
                gain_db=shared.gain_db(),
                ffmpeg=shared.ffmpeg,
                look=look,
                hasty=shared.hasty,
                start=start,
            )
        return chip_command(
            self.source,
            gain_db=shared.gain_db(),
            ffmpeg=shared.ffmpeg,
            look=look,
            start=start.pipe if start else None,
            hasty=shared.hasty,
        )

    def _buffer(self) -> TsPrebuffer | None:
        """Return the buffer of the channel that is decoded, if it runs."""
        shared = self.shared
        buffer = shared.buffer
        if self.night and not self.fine:
            of_medium = self.source == shared.sources().medium
            buffer = shared.night_buffer if of_medium else None
        return buffer if buffer is not None and buffer.flowing else None

    async def _start(self, look: Look) -> None:
        """Start with what the video buffer has, if it runs."""
        if (buffer := self._buffer()) is None:
            await self._run(self._command(look, None))
            return
        self.from_buffer = True
        reader, end = os.pipe()
        writer = os.fdopen(end, "wb", 0)
        replay = buffer.subscribe(0)
        try:
            command = self._command(look, Start(reader, replay.reach_s))
            await self._run(command, (reader,))
        except BaseException:
            buffer.unsubscribe(replay)
            writer.close()
            raise
        finally:
            os.close(reader)
        self.spawn(buffer.pour(replay, writer))

    async def _run(self, command: list[str], files: tuple[int, ...] = ()) -> None:
        self._process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=files,
        )
        self.spawn(self._watch(self._process))

    async def _watch(self, process: asyncio.subprocess.Process) -> None:
        """Tell the live views when the program ends by itself, and why it did."""
        assert process.stderr is not None  # noqa: S101 - PIPE above
        reason = await read_errors(process.stderr, self._report)
        code = await process.wait()
        if self.closing:
            return
        shared = self.shared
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
            shared.encoder.failed(self, worked=self._worked, fine=self.fine)
            paused = shared.encoder.paused
            what = "going on with the normal picture" if paused else "trying again"
            if self.fine:
                what = "going on with the medium channel"
            shared.note(f"Encoding failed, {what}")
            again = True
        watchers = [each for level in self.levels for each in level.disband()]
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
        release = True
        try:
            if self._starting is not None:
                with contextlib.suppress(OSError, ValueError):
                    await asyncio.shield(self._starting)
            if self._process is not None and not await self._ended(self._process):
                # No other program may use the chip as long as this one has it.
                release = False
                self._stuck = self._loop.create_task(self._outlive(self._process))
            tasks = self._tasks - {caller}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            # The next live view starts a new one.
            if self.shared.video is self:
                self.shared.video = None
            if release:
                self.shared.encoder.release(self)
            self.closed.set()

    async def _ended(self, process: asyncio.subprocess.Process) -> bool:
        """End the program; False if that is not possible."""
        try:
            async with asyncio.timeout(STUCK_S):
                await stop_process(process, grace=2)
        except TimeoutError:
            _LOGGER.error(  # noqa: TRY400 - the reason is enough
                "The video chip does not answer any more. Live views show the "
                "camera's own video until the computer is restarted"
            )
            self.shared.note("The video chip hangs")
            return False
        return True

    async def _outlive(self, process: asyncio.subprocess.Process) -> None:
        """Free the chip in case the program does end some day."""
        await process.wait()
        self.shared.encoder.release(self)
        self.shared.note("The video chip is free again")

    def spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run a task of this video; it is cancelled when that ends."""
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @property
    def pipe(self) -> asyncio.StreamWriter | None:
        """Where the program takes messages; None if it does not run."""
        pipe = self._process.stdin if self._process else None
        return None if pipe is None or pipe.is_closing() else pipe

    def write(self, message: bytes) -> bool:
        """Send the program a message; False if it does not run."""
        if (pipe := self.pipe) is None:
            return False
        pipe.write(message)
        return True

    def _report(self, report: str) -> None:
        """Take a report of ``chip.py``."""
        with contextlib.suppress(ValueError, KeyError, TypeError, StopIteration):
            told = json.loads(report)
            if news := told.get("news"):
                self._worked |= news == "live"
                self._level_of(told["to"]).sent(told["to"], str(news))
            elif gone := told.get("gone"):
                self._gone(gone, str(told["why"]), room=told.get("room", True))
            else:
                height = told["height"]
                next(e for e in self.levels if e.height == height).flows(told)

    def _level_of(self, number: int) -> Level:
        return next(each for each in self.levels if each.find(number))

    def _gone(self, number: int, why: str, *, room: bool) -> None:
        """Go on without a live view that gets nothing any more."""
        level = self._level_of(number)
        watcher = level.find(number)
        assert watcher is not None  # noqa: S101 - it has that number
        if room:
            self.shared.counters.failed += 1
            _LOGGER.warning("Live view ffmpeg ended: %s", why)
            self.shared.note(f"Live view ffmpeg ended: {why}")
        else:
            # It gets one of those that are made already.
            for each in self.levels:
                each.full |= each is level or not each.viewers
            _LOGGER.info("No room for the %s channel as well: %s", level.channel, why)
            self.shared.note(f"No room for the {level.channel} channel as well: {why}")
        # It leaves by itself.
        watcher.video_ended(again=True)
