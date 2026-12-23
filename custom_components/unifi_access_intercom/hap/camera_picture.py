"""Every still picture of the Intercom's camera, for whoever asks.

One of these belongs to a config entry. It knows where a picture comes from
(video buffer, Protect, the stream itself), what is done to it (night look, the
day's detail, crop, info cards) and how much of that may run at once. Equal
wishes share one picture.

A picture is never from before the last Ring: the visitor would be missing.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any, Final, NamedTuple

from .crop import Crop, crop_jpeg, cut_middle
from .ffmpeg import (
    JPEG_INPUT,
    NIGHT_FPS,
    TS_INPUT,
    Sources,
    input_args,
    look_args,
    night_snapshot_args,
    snapshot_args,
    stop_process,
)
from .look import NEUTRAL, Look
from .overlay import Placed, VideoFacts, View, draw_on_jpeg
from .prebuffer import MAX_KEYFRAME_AGE_S, TsPrebuffer, pictures_in
from .scene import Scene

_LOGGER = logging.getLogger(__name__)

# The Home app gives up on a picture after 5 s; answer before that, with the
# last one if need be. The new one may take longer and is there next time.
ANSWER_S: Final = 4.5
# If there is no older picture that will do, such as after a Ring, and the good
# one is not there by now, a quick one is made next to it. On a Pi 4 a night
# preview takes 2.5 to 3.4 s, so mostly the good one is still in time.
QUICK_AFTER_S: Final = 2.5
FFMPEG_TIMEOUT: Final = 15.0
# Protect answers at once or not in time for the Home app.
FETCH_TIMEOUT: Final = 3.0
FRESH_S: Final = 2.0
# Next to the live night picture a new one took 4.6 s on a Pi 4, too long for the
# Home app, and cost the live view pictures: 36 in 35 s, with 5 previews.
FRESH_NEXT_TO_NIGHT_S: Final = 30.0
STALE_S: Final = 90.0
# Pictures remembered (the Home app asks for two or three sizes).
KEPT: Final = 6
# So many are made at the same time; the rest of the CPU is for live views.
PLACES: Final = 2
# By day previews get this many times the size asked for. Apple shrinks tiles
# back until they fit in it (seen on 2026-12-22): only the shape helps there.
SHARP: Final = 2
# Width to height of the Intercom's portrait picture.
CAMERA_ASPECT: Final = 3 / 4
CAMERA_HEIGHT: Final = 1600
# A night picture averages at least this much of the video buffer. More makes it
# no cleaner, only slower: what comes from the keyframe before is passed over.
NIGHT_S: Final = 2.0
NIGHT_PICTURES: Final = round(NIGHT_S * NIGHT_FPS)
# Buffered video that is decoded up to now starts at a keyframe this old, so
# that the keyframe is complete.
NEWEST_S: Final = 0.5
# Video that ended longer ago does not show who is ringing right now.
NOW_S: Final = 1.0
STOPPED: Final = "the camera's pictures were stopped"
# Never inside JPEG data, where 0xff is escaped.
JPEG_START: Final = b"\xff\xd8"


class PictureError(Exception):
    """No picture could be made."""


class NothingAtHandError(PictureError):
    """Neither the video buffer nor Protect has a picture."""


class Preview(NamedTuple):
    """What Apple Home gets."""

    image: bytes
    # An older picture, because the new one failed or took too long.
    stale: bool


@dataclass(slots=True)
class Durations:
    """How long previews took, with the wait for a free place."""

    count: int = 0
    total_s: float = 0
    longest_s: float = 0
    longest_wait_s: float = 0
    # The Home app did not wait for these.
    late: int = 0

    def add(self, took_s: float, waited_s: float) -> None:
        """Note one more."""
        self.count += 1
        self.total_s += took_s
        self.longest_s = max(self.longest_s, took_s)
        self.longest_wait_s = max(self.longest_wait_s, waited_s)
        self.late += took_s > ANSWER_S

    def as_dict(self) -> dict[str, float]:
        """Return them for diagnostics."""
        return {
            "count": self.count,
            "average_s": round(self.total_s / max(1, self.count), 2),
            "longest_s": round(self.longest_s, 2),
            "longest_wait_s": round(self.longest_wait_s, 2),
            "late": self.late,
        }


@dataclass(slots=True)
class PictureStatus:
    """What diagnostics show about the camera's pictures."""

    made: int = 0
    failed: int = 0
    # Quick ones, because the good one took too long and no older one would do.
    quick: int = 0
    # Where they came from: buffer (its last keyframe, or seconds of it at
    # night), buffer_now (decoded up to now), protect, protect_small or stream.
    sources: Counter[str] = field(default_factory=Counter)
    # Rings that made older pictures useless.
    rings: int = 0
    # How long Protect took the last time, and why it had no picture then.
    protect_s: float | None = None
    protect_error: str | None = None
    # Previews as the camera sees them, and those with the night look.
    plain_previews: Durations = field(default_factory=Durations)
    night_previews: Durations = field(default_factory=Durations)

    def as_dict(self) -> dict[str, object]:
        """Return them for diagnostics."""
        return {
            "made": self.made,
            "failed": self.failed,
            "quick": self.quick,
            "sources": dict(self.sources),
            "rings": self.rings,
            "protect_s": self.protect_s,
            "protect_error": self.protect_error,
            "plain_previews": self.plain_previews.as_dict(),
            "night_previews": self.night_previews.as_dict(),
        }


class _Look(Enum):
    PREVIEW = "preview"  # everything the options add
    QUICK = "quick"  # a preview without the night look
    PLAIN = "plain"  # the whole picture as the camera sees it


class _Wish(NamedTuple):
    """Equal wishes share a picture."""

    look: _Look
    width: int
    height: int
    # For a tile: cut to the shape asked for.
    tile: bool = False


_PLAIN: Final = _Wish(_Look.PLAIN, 0, CAMERA_HEIGHT)


class _Raw(NamedTuple):
    """What a picture is made from."""

    source: str
    input_: list[str]
    data: bytes | None
    # Of video: how many pictures to pass over.
    skip: int = 0


class _Taken(NamedTuple):
    image: bytes
    source: str
    # Whether it has the night look.
    filtered: bool = False


class _Order(IntEnum):
    """Who gets the next free place."""

    APPLE_HOME = 0
    HOME_ASSISTANT = 1
    LEARNING = 2


class _Kept(NamedTuple):
    begun: float
    done: float
    image: bytes


@dataclass(slots=True)
class _Making:
    """A picture on its way; ``begun`` once it has a place."""

    task: asyncio.Task[_Taken]
    asked: float
    begun: float | None = None


class _Places:
    """A semaphore that lets the more urgent go first."""

    def __init__(self, count: int) -> None:
        self._free = count
        self._queue: list[tuple[_Order, int, asyncio.Future[None]]] = []
        self._numbers = itertools.count()

    @contextlib.asynccontextmanager
    async def take(self, order: _Order) -> AsyncGenerator[None]:
        """Wait for a place and keep it for the block."""
        if self._free:
            self._free -= 1
        else:
            turn = asyncio.get_running_loop().create_future()
            heapq.heappush(self._queue, (order, next(self._numbers), turn))
            try:
                await turn
            except asyncio.CancelledError:
                if not turn.cancelled():  # it was given away at that moment
                    self._pass_on()
                raise
        try:
            yield
        finally:
            self._pass_on()

    def _pass_on(self) -> None:
        while self._queue:
            _, _, turn = heapq.heappop(self._queue)
            if not turn.done():
                turn.set_result(None)
                return
        self._free += 1


class CameraPicture:
    """Make still pictures of one Intercom's camera."""

    def __init__(  # noqa: PLR0913
        self,
        sources: Callable[[], Sources],
        *,
        prebuffer: TsPrebuffer | None = None,
        night_buffer: TsPrebuffer | None = None,
        fetch: Callable[[], Awaitable[bytes]] | None = None,
        fetch_small: Callable[[], Awaitable[bytes]] | None = None,
        dark: Callable[[], bool] = lambda: False,
        night_live: Callable[[], bool] = lambda: False,
        scene: Callable[[], Scene | None] = lambda: None,
        crop: Callable[[], Crop | None] = lambda: None,
        cards: Callable[[View, float, VideoFacts | None], Sequence[Placed]] = (
            lambda _view, _time, _facts: ()
        ),
        look: Callable[[], Look] = lambda: NEUTRAL,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Nothing runs until somebody asks.

        ``fetch`` gets a JPEG of now from Protect. ``fetch_small`` gets a small
        one from a camera that has no others, for previews that would need a
        new stream. ``dark`` says whether
        pictures need the night look, ``night_live`` whether a live view has it
        and needs the CPU. ``scene`` is what is known of the day.
        ``look``, ``crop`` and ``cards`` are for previews. ``clock`` is the one of
        ``prebuffer``.
        """
        self._sources = sources
        self._prebuffer = prebuffer
        self._night_buffer = night_buffer
        self._fetch = fetch
        self._fetch_small = fetch_small
        self._dark = dark
        self._night_live = night_live
        self._scene = scene
        self._crop = crop
        self._cards = cards
        self._look = look
        self._ffmpeg = ffmpeg
        self._clock = clock
        self._rang_at = float("-inf")
        self._last_preview: _Wish | None = None
        self._kept: dict[_Wish, _Kept] = {}
        self._making: dict[_Wish, _Making] = {}
        self._places = _Places(PLACES)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stopped = False
        self.status = PictureStatus()

    # -------------------------------------------------------- who asks ---

    def ring(self) -> None:
        """Somebody rang at the Intercom: older pictures miss the visitor."""
        self._rang_at = self._clock()
        self.status.rings += 1
        if self._last_preview is not None and not self._stopped:
            # The notification asks for a picture right away.
            self._start(self._last_preview._replace(tile=False))

    async def preview(self, width: int, height: int, *, tile: bool = False) -> Preview:
        """Return what Apple Home shows for a doorbell, in time for it.

        That is a new picture, else one of up to 90 s ago. If there is none,
        or somebody rang since, it is a quick one without the night look. That is
        almost black, so it is only shown when there is no more time.

        A ``tile`` shows only the middle of the portrait picture. Apple first
        shrinks what it gets until it fits in 640x360, which leaves 270 pixels
        of the whole picture's width. So a tile gets the middle, in its shape.
        """
        wish = _Wish(_Look.PREVIEW, width, height, tile)
        self._last_preview = wish
        fresh_s = FRESH_NEXT_TO_NIGHT_S if self._night_live() else FRESH_S
        if (fresh := self._usable(wish, fresh_s)) is not None:
            return Preview(fresh, stale=False)
        older = self._usable(wish, STALE_S)
        making = self._start(wish)
        tasks = {making.task}
        clock = asyncio.get_running_loop().time
        until = clock() + ANSWER_S
        if older is None:
            await asyncio.wait(tasks, timeout=QUICK_AFTER_S)
            dark = self._dark()
            # By day the quick one is no quicker, unless this one still waits.
            if not _succeeded(making.task) and (making.begun is None or dark):
                quick = self._start(wish._replace(look=_Look.QUICK)).task
                if dark:
                    await asyncio.wait(tasks, timeout=until - clock())
                if not _succeeded(making.task):
                    tasks.add(quick)
        if (taken := await _first_success(tasks, until - clock())) is not None:
            return Preview(taken.image, stale=False)
        reason = _why_not(making.task)
        if older is None:
            raise PictureError(reason)
        _LOGGER.debug("The Home app gets an older picture: %s", reason)
        return Preview(older, stale=True)

    async def plain(self, crop: Crop | None = None) -> bytes:
        """Return the camera's picture as it is, whole or a part of it.

        Only from the video buffer or Protect: whoever asks has a stream of
        their own (``NothingAtHandError``).
        """
        image = self._usable(_PLAIN, FRESH_S)
        if image is None:
            image = (await _result(self._start(_PLAIN).task)).image
        if crop is None:
            return image
        return await _in_thread(crop_jpeg, image, crop)

    async def to_learn_from(self, height: int) -> tuple[bytes, bool]:
        """Return the whole picture and whether it has the night look.

        The owner's look is left out: this is what it is chosen from. It waits
        until nobody else needs the CPU for pictures.
        """
        self._check_running()

        async def make() -> _Taken:
            async with self._places.take(_Order.LEARNING):
                return await self._take(height, night=True)

        task = self._spawn(make())
        task.add_done_callback(self._count)
        taken = await _result(task)
        return taken.image, taken.filtered

    async def corrected(self, image: bytes, look: Look) -> bytes:
        """Return a JPEG with a look applied."""
        self._check_running()
        return await self._run(look_args(look), image)

    async def stop(self) -> None:
        """End what is being made; from now on there is only ``PictureError``."""
        self._stopped = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --------------------------------------------------------- sharing ---

    def _usable(self, wish: _Wish, max_age: float) -> bytes | None:
        """Return the last picture unless it is too old or misses a visitor."""
        kept = self._kept.get(wish)
        if (
            kept is None
            or kept.begun < self._rang_at
            or self._clock() - kept.done >= max_age
        ):
            return None
        return kept.image

    def _check_running(self) -> None:
        if self._stopped:
            raise PictureError(STOPPED)

    def _start(self, wish: _Wish) -> _Making:
        """Make a picture, or join the one that is being made."""
        making = self._making.get(wish)
        if making is not None and (
            making.begun is None or making.begun >= self._rang_at
        ):
            return making
        self._check_running()
        making = _Making(self._spawn(self._make(wish)), self._clock())
        self._making[wish] = making
        making.task.add_done_callback(lambda task: self._done(wish, making, task))
        return making

    def _done(self, wish: _Wish, making: _Making, task: asyncio.Task[_Taken]) -> None:
        self._count(task)
        if self._making.get(wish) is making:
            del self._making[wish]
        if task.cancelled() or task.exception() is not None or making.begun is None:
            return
        if wish.look is _Look.PREVIEW:
            taken = task.result()
            status = self.status
            previews = (
                status.night_previews if taken.filtered else status.plain_previews
            )
            previews.add(self._clock() - making.asked, making.begun - making.asked)
        kept = self._kept.get(wish)
        if kept is not None and kept.begun > making.begun:
            return  # one that began after a Ring was faster
        self._kept.pop(wish, None)
        self._kept[wish] = _Kept(making.begun, self._clock(), task.result().image)
        if wish.look is _Look.QUICK:
            self.status.quick += 1
        while len(self._kept) > KEPT:
            del self._kept[next(iter(self._kept))]

    def _count(self, task: asyncio.Task[_Taken]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            self.status.made += 1
            self.status.sources[task.result().source] += 1
        elif not isinstance(error, NothingAtHandError):
            self.status.failed += 1

    def _spawn[T](self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ---------------------------------------------------------- making ---

    async def _make(self, wish: _Wish) -> _Taken:
        # Runs only after ``_start`` has noted it.
        making = self._making[wish]
        if wish.look is _Look.QUICK:
            # The time is almost up.
            making.begun = self._clock()
            return await self._make_preview(wish)
        plain = wish.look is _Look.PLAIN
        order = _Order.HOME_ASSISTANT if plain else _Order.APPLE_HOME
        async with self._places.take(order):
            making.begun = self._clock()
            return await (self._make_plain() if plain else self._make_preview(wish))

    async def _make_plain(self) -> _Taken:
        raw = await self._at_hand()
        if raw is None:
            msg = "neither the video buffer nor Protect has a picture"
            raise NothingAtHandError(msg)
        if raw.source == "protect" and raw.data is not None:
            return _Taken(raw.data, raw.source)
        args = snapshot_args(raw.input_, CAMERA_HEIGHT, skip=raw.skip)
        return _Taken(await self._run(args, raw.data), raw.source)

    async def _make_preview(self, wish: _Wish) -> _Taken:
        """Take the chosen part and draw the info cards into it.

        At night the day's detail is added before that, once it is known. It is
        compared with what was learned, so the owner's look comes after it.
        """
        look = self._look()
        if wish.look is _Look.QUICK and self._dark():
            look = NEUTRAL  # it was chosen for the night picture
        scene = self._scene()
        detail = scene is not None and scene.ready and self._dark()
        crop = self._crop()
        tile = wish.tile and crop is None and wish.width > wish.height * CAMERA_ASPECT
        # Home fills the tile, so the narrower side of the picture decides.
        aspect = CAMERA_ASPECT * (crop.width / crop.height if crop else 1)
        sharp = SHARP * max(wish.height, round(wish.width / aspect))
        height = wish.height
        if tile:
            # Cards have their places in the whole picture: it is cut last.
            height = min(CAMERA_HEIGHT, round(wish.width / CAMERA_ASPECT))
            sharp = 0
        taken = await self._take(
            height,
            crop,
            sharp=sharp,
            night=wish.look is _Look.PREVIEW,
            look=NEUTRAL if detail else look,
            small=True,
        )
        image = taken.image
        if detail:
            image = await self._add_detail(image, look, filtered=taken.filtered)
        if taken.filtered and crop is not None:
            image = await _in_thread(crop_jpeg, image, crop)
        rate = self._prebuffer.rate() if self._prebuffer else None
        facts = VideoFacts(rate[0], kbps=rate[1]) if rate else None
        try:
            if cards := self._cards(View.PREVIEW, time.time(), facts):
                image = await _in_thread(draw_on_jpeg, image, cards)
        except Exception:
            _LOGGER.exception("The preview goes without info cards")
        if tile:
            try:
                image = await _in_thread(cut_middle, image, wish.width, wish.height)
            except Exception:
                _LOGGER.exception("The tile gets the whole picture")
        return taken._replace(image=image)

    async def _add_detail(self, image: bytes, look: Look, *, filtered: bool) -> bytes:
        """Add the day's detail to a filtered picture, and then the look."""
        scene = self._scene()
        if filtered and scene is not None:
            try:
                image = await _in_thread(scene.enhance, image)
            except Exception:
                _LOGGER.exception("The night preview goes without the day's detail")
        if look != NEUTRAL:
            try:
                image = await self._run(look_args(look), image)
            except PictureError as err:
                _LOGGER.debug("The preview goes without the chosen look: %s", err)
        return image

    async def _take(  # noqa: PLR0913
        self,
        height: int,
        crop: Crop | None = None,
        *,
        sharp: int = 0,
        night: bool,
        look: Look = NEUTRAL,
        small: bool = False,
    ) -> _Taken:
        """Take a picture, with the night look if it is dark and ``night``.

        In the dark it is made from seconds of the video buffer. Otherwise it
        is what is at hand. The stream alone needs up to 5 s until its next
        keyframe, so it comes last.

        With ``crop`` that part fills the height. Only a filtered picture is
        still whole then, just bigger: the day's detail needs all of it.

        Up to ``sharp`` lines are used if the camera has them. Not for a
        filtered picture: the filter would take longer than the Home app waits.

        ``small`` takes a small picture from Protect before a new stream.
        """
        needed = min(CAMERA_HEIGHT, round(height / crop.height)) if crop else height
        night = night and self._dark()
        if night and (data := self._recent(NIGHT_S, night=True)):
            args = night_snapshot_args(
                list(TS_INPUT),
                needed,
                frames=True,
                skip=max(0, pictures_in(data) - NIGHT_PICTURES),
                look=look,
            )
            try:
                return _Taken(await self._run(args, data), "buffer", filtered=True)
            except PictureError as err:
                _LOGGER.debug("No night picture from the video buffer: %s", err)
        raw = await self._at_hand()
        if raw is None and small and (data := await self._ask(self._fetch_small)):
            raw = _Raw("protect_small", list(JPEG_INPUT), data)
        if raw is None:
            lines = max(height, sharp) / (crop.height if crop else 1)
            source = self._sources().for_height(min(CAMERA_HEIGHT, round(lines)))
            raw = _Raw("stream", input_args(source), None)
        elif night and not raw.skip:
            args = night_snapshot_args(raw.input_, needed, frames=False, look=look)
            return _Taken(await self._run(args, raw.data), raw.source, filtered=True)
        args = snapshot_args(
            raw.input_, height, crop, sharp=sharp, skip=raw.skip, look=look
        )
        return _Taken(await self._run(args, raw.data), raw.source)

    # --------------------------------------------------------- sources ---

    async def _at_hand(self) -> _Raw | None:
        """Return the newest picture that needs no new stream.

        The buffer's last keyframe is up to 5 s old. If somebody rang since,
        Protect is asked, and without it the buffered video is decoded up to
        now.
        """
        buffer = self._prebuffer
        if buffer and (data := buffer.last_keyframe(since=self._rang_at)):
            return _Raw("buffer", list(TS_INPUT), data)
        if data := await self._ask(self._fetch):
            return _Raw("protect", list(JPEG_INPUT), data)
        if data := self._recent(NEWEST_S):
            # The one before the last: ffmpeg may not give out the very last.
            skip = max(0, pictures_in(data) - 2)
            return _Raw("buffer_now", list(TS_INPUT), data, skip)
        return None

    async def _ask(self, fetch: Callable[[], Awaitable[bytes]] | None) -> bytes | None:
        """Ask Protect for a picture; note how that went."""
        if fetch is None:
            return None
        asked = self._clock()
        error: str | None = None
        try:
            async with asyncio.timeout(FETCH_TIMEOUT):
                return await fetch()
        except Exception as err:  # noqa: BLE001 - there are other sources
            _LOGGER.debug("No picture from Protect: %r", err)
            # The message can quote the console's address, ``kind`` never does.
            error = str(getattr(err, "kind", type(err).__name__))
            return None
        finally:
            self.status.protect_s = round(self._clock() - asked, 2)
            self.status.protect_error = error

    def _recent(self, back_s: float, *, night: bool = False) -> bytes | None:
        """Return the last seconds of video; right after a Ring up to now.

        At ``night`` preferably of the medium channel: it looks the same then,
        and is decoded in half the time.
        """
        rang = self._clock() - self._rang_at < MAX_KEYFRAME_AGE_S
        max_age = NOW_S if rang else MAX_KEYFRAME_AGE_S
        buffers = [self._night_buffer] if night else []
        for buffer in (*buffers, self._prebuffer):
            if buffer and (data := buffer.recent(back_s, max_age)):
                return data
        return None

    async def _run(self, args: list[str], data: bytes | None) -> bytes:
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
            raise PictureError(msg) from err
        try:
            async with asyncio.timeout(FFMPEG_TIMEOUT):
                image, _ = await proc.communicate(data)
        except TimeoutError as err:
            msg = f"ffmpeg took over {FFMPEG_TIMEOUT:g} s"
            raise PictureError(msg) from err
        finally:
            await stop_process(proc, grace=1)
        if not image:
            msg = f"ffmpeg made none ({proc.returncode})"
            raise PictureError(msg)
        return image[image.rfind(JPEG_START) :]


async def _in_thread[*Ts, T](function: Callable[[*Ts], T], *args: *Ts) -> T:
    return await asyncio.get_running_loop().run_in_executor(None, function, *args)


def _succeeded(task: asyncio.Task[_Taken]) -> bool:
    return task.done() and not task.cancelled() and task.exception() is None


async def _first_success(
    tasks: set[asyncio.Task[_Taken]], timeout_s: float
) -> _Taken | None:
    """Return the first result; None if all fail or the time is up."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        for task in tasks:
            if _succeeded(task):
                return task.result()
        waiting = {task for task in tasks if not task.done()}
        left = deadline - loop.time()
        if not waiting or left <= 0:
            return None
        await asyncio.wait(waiting, timeout=left, return_when=asyncio.FIRST_COMPLETED)


async def _result(task: asyncio.Task[_Taken]) -> _Taken:
    """Wait for a shared picture; giving up does not end it for the others."""
    await asyncio.wait({task})
    if _succeeded(task):
        return task.result()
    if not task.cancelled() and isinstance(error := task.exception(), PictureError):
        raise error
    raise PictureError(_why_not(task))


def _why_not(task: asyncio.Task[_Taken]) -> str:
    if not task.done():
        return f"it takes over {ANSWER_S:g} s"
    if task.cancelled():
        return STOPPED
    return str(task.exception())
