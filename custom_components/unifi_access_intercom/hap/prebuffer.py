"""The last seconds of the Intercom stream as MPEG-TS, indexed by keyframe.

While the hub has recording on, one ffmpeg copies the high channel to
MPEG-TS. The ring keeps (time, chunk, starts a keyframe); PAT and PMT are
cached and put in front of every replay, so a consumer can start at any
keyframe. A recording starts at the last real keyframe before the
prebuffer window, not on a fixed clock: the Intercom's keyframes come
about every 5 s, irregularly and sometimes in pairs.

All of it runs on Home Assistant's event loop, at some 4500 TS packets a
second. So blocks are scanned by slicing out every packet's flag byte, and
only packets that start a unit (about 1 in 50) are looked at in Python.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import logging
import time
from collections.abc import Callable, Hashable, Iterator
from typing import IO, Final, NamedTuple

from .ffmpeg import prebuffer_args
from .pull import Pull, enlarge

_LOGGER = logging.getLogger(__name__)

TS_PACKET: Final = 188
TS_SYNC: Final = 0x47
# Flag byte of a packet to 1 where a unit (picture, audio frame, table) starts.
UNIT_START: Final = bytes(int(bool(flags & 0x40)) for flags in range(256))
VIDEO_PID: Final = 0x100
# A consumer that falls this far behind is ended instead of using up memory
# (about 40 s of the high channel).
MAX_BACKLOG: Final = 32 * 1024 * 1024
# A keyframe older than this is no picture of now (the stream hangs).
MAX_KEYFRAME_AGE_S: Final = 12.0
# Without anything new for this long, the stream does not flow.
FLOWING_S: Final = 2.0
# Less of the stream says too little about its rate.
MIN_RATE_S: Final = 2.0


class LostSyncError(Exception):
    """The bytes are not MPEG-TS packets any more."""


class Chunk(NamedTuple):
    """Whole TS packets that arrived together."""

    arrived: float
    data: bytes
    key: bool  # starts with a keyframe


class Replay:
    """What a subscriber gets: buffered bytes, then live chunks until closed."""

    def __init__(self, head: bytes, reach_s: float) -> None:
        """Start with the replayed head; live chunks follow in the queue."""
        self.head = head
        self.reach_s = reach_s
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.backlog = 0

    async def next(self) -> bytes | None:
        """Return the next live chunk, None at the end."""
        data = await self.queue.get()
        if data is not None:
            self.backlog -= len(data)
        return data

    def put(self, data: bytes) -> bool:
        """Queue a live chunk; False once the consumer is too far behind."""
        if self.backlog + len(data) > MAX_BACKLOG:
            self.queue.put_nowait(None)
            return False
        self.backlog += len(data)
        self.queue.put_nowait(data)
        return True


def unit_starts(data: bytes) -> Iterator[tuple[int, int]]:
    """Yield (offset, PID) of every TS packet that starts a unit."""
    starts = data[1::TS_PACKET].translate(UNIT_START)
    index = starts.find(1)
    while index >= 0:
        offset = index * TS_PACKET
        yield offset, ((data[offset + 1] & 0x1F) << 8) | data[offset + 2]
        index = starts.find(1, index + 1)


def pictures_in(data: bytes) -> int:
    """Count the pictures that start in the stream's data."""
    return sum(pid == VIDEO_PID for _, pid in unit_starts(data))


def is_keyframe(data: bytes, offset: int) -> bool:
    """Whether the packet has the random access flag in its adaptation field."""
    return bool(
        data[offset + 3] & 0x20 and data[offset + 4] > 0 and data[offset + 5] & 0x40
    )


class TsPrebuffer:
    """Pull a source into a keyframe-indexed ring while someone needs it.

    Several HomeKit doorbells show the same Intercom, so they share one: it
    runs from the first ``start`` to the last ``stop``.
    """

    def __init__(  # noqa: PLR0913
        self,
        source: str | Callable[[], str],
        keep_s: float,
        *,
        prompt: bool = False,
        name: str = "Video buffer",
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
        note: Callable[[str], None] = lambda _text: None,
        on_outage: Callable[[str | None], None] = lambda _reason: None,
    ) -> None:
        """Keep ``keep_s`` seconds; nothing runs until ``start``.

        ``source`` can be a function, which is asked at every new connection.
        ``prompt`` is for sound that is heard live, ``name`` for the log.
        """
        self._keep_s = keep_s
        self._clock = clock
        self._ring: collections.deque[Chunk] = collections.deque()
        self._rest = b""
        self._pat = b""
        self._pmt = b""
        self._pmt_pid = -1
        self._replays: list[Replay] = []
        self._users: set[Hashable] = set()
        self.pull = Pull(
            name,
            lambda: prebuffer_args(
                source() if callable(source) else source, prompt=prompt
            ),
            self.feed,
            on_open=self._opened,
            on_outage=on_outage,
            note=note,
            ffmpeg=ffmpeg,
            clock=clock,
        )

    @property
    def running(self) -> bool:
        """Whether the pull is on."""
        return self.pull.running

    @property
    def size(self) -> int:
        """Bytes in the ring (diagnostics)."""
        return sum(len(chunk.data) for chunk in self._ring)

    def start(self, user: Hashable = None) -> None:
        """Start pulling for ``user`` (idempotent)."""
        self._users.add(user)
        self.pull.start()

    async def stop(self, user: Hashable = None) -> None:
        """``user`` is done; the last one stops the pull and ends open replays."""
        self._users.discard(user)
        if self._users:
            return
        await self.pull.stop()
        self._ring.clear()
        for replay in self._replays:
            replay.queue.put_nowait(None)
        self._replays.clear()

    def _opened(self) -> None:
        """Expect a packet boundary: a new ffmpeg starts at one."""
        self._rest = b""

    def feed(self, data: bytes) -> None:
        """Take a block of the stream; it may end in the middle of a packet."""
        if self._rest:
            data = self._rest + data
        whole = len(data) - len(data) % TS_PACKET
        self._rest = data[whole:]
        if not whole:
            return
        if data[0] != TS_SYNC:
            msg = "the stream is not MPEG-TS"
            raise LostSyncError(msg)
        if self._rest:
            data = data[:whole]
        cut = 0
        key = False
        for offset, pid in unit_starts(data):
            if pid == VIDEO_PID:
                if is_keyframe(data, offset):
                    self._push(data[cut:offset], key=key)
                    cut, key = offset, True
            elif pid == 0:
                self._pat = data[offset : offset + TS_PACKET]
                # PAT: pointer field, table header, first program's PMT PID.
                at = 5 + self._pat[4] + 10
                self._pmt_pid = ((self._pat[at] & 0x1F) << 8) | self._pat[at + 1]
            elif pid == self._pmt_pid:
                self._pmt = data[offset : offset + TS_PACKET]
        self._push(data[cut:], key=key)

    def _push(self, data: bytes, *, key: bool) -> None:
        """Add a chunk to the ring and to the open replays."""
        if not data:
            return
        self._ring.append(Chunk(self._clock(), data, key))
        self._forget_old()
        for replay in list(self._replays):
            if not replay.put(data):
                _LOGGER.warning(
                    "A recording or live view fell too far behind the stream, ending it"
                )
                self._replays.remove(replay)

    def _forget_old(self) -> None:
        oldest = self._clock() - self._keep_s
        while self._ring and self._ring[0].arrived < oldest:
            self._ring.popleft()

    def subscribe(self, back_s: float) -> Replay:
        """Replay at least ``back_s`` seconds if there are, then follow live.

        Starts at the newest keyframe that is that old, else at the oldest.
        Starting at the first one inside the window instead cost up to a
        whole keyframe interval, so clips began too late.
        """
        self._forget_old()
        now = self._clock()
        start = None
        for i, chunk in enumerate(self._ring):
            if chunk.key:
                if start is not None and chunk.arrived > now - back_s:
                    break
                start = i
        head = self._pat + self._pmt
        reach = 0.0
        if start is not None:
            reach = now - self._ring[start].arrived
            head += b"".join(
                chunk.data for chunk in itertools.islice(self._ring, start, None)
            )
        replay = Replay(head, reach)
        self._replays.append(replay)
        return replay

    def unsubscribe(self, replay: Replay) -> None:
        """Stop feeding a replay."""
        with contextlib.suppress(ValueError):
            self._replays.remove(replay)

    @property
    def flowing(self) -> bool:
        """Whether a live view can start from here: a keyframe, and more comes."""
        return (
            bool(self._ring)
            and self._ring[-1].arrived >= self._clock() - FLOWING_S
            and any(chunk.key for chunk in self._ring)
        )

    async def pour(self, replay: Replay, pipe: IO[bytes]) -> None:
        """Write a replay into a pipe, and close it.

        Ends when the reader closes its end: it has seen enough.
        """
        loop = asyncio.get_running_loop()
        # It holds megabytes at first.
        enlarge(pipe.fileno())
        transport, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, pipe
        )
        writer = asyncio.StreamWriter(transport, protocol, None, loop)
        self.pull.watched += 1
        try:
            data: bytes | None = replay.head
            while data is not None and not transport.is_closing():
                writer.write(data)
                await writer.drain()
                data = await replay.next()
        except ConnectionError:
            pass  # closed while something was still on the way
        finally:
            self.pull.watched -= 1
            self.unsubscribe(replay)
            if not transport.is_closing():
                transport.abort()

    def recent(
        self, back_s: float, max_age_s: float = MAX_KEYFRAME_AGE_S
    ) -> bytes | None:
        """Return at least ``back_s`` seconds up to the last complete picture.

        None if nothing arrived for ``max_age_s``.

        Starts at the newest keyframe that is that old, else at the oldest.
        """
        now = self._clock()
        keys = [i for i, chunk in enumerate(self._ring) if chunk.key]
        if not keys or self._ring[-1].arrived < now - max_age_s:
            return None
        old = [i for i in keys if self._ring[i].arrived <= now - back_s]
        start = old[-1] if old else keys[0]
        data = b"".join(c.data for c in itertools.islice(self._ring, start, None))
        # The newest picture is still arriving: leave it out.
        pictures = [offset for offset, pid in unit_starts(data) if pid == VIDEO_PID]
        if len(pictures) < 2:  # noqa: PLR2004 - the keyframe itself is unfinished
            return None
        return self._pat + self._pmt + data[: pictures[-1]]

    def rate(self) -> tuple[int, float] | None:
        """Pictures and kilobits per second of the stream, None if unknown."""
        if len(self._ring) < 2 or (  # noqa: PLR2004
            self._ring[-1].arrived < self._clock() - MAX_KEYFRAME_AGE_S
        ):
            return None
        span = self._ring[-1].arrived - self._ring[0].arrived
        if span < MIN_RATE_S:
            return None
        # What arrived with the first chunk belongs to the time before it.
        chunks = list(itertools.islice(self._ring, 1, None))
        pictures = sum(pictures_in(chunk.data) for chunk in chunks)
        size = sum(len(chunk.data) for chunk in chunks)
        return round(pictures / span), size * 8 / 1000 / span

    def last_keyframe(self, since: float = float("-inf")) -> bytes | None:
        """Return PAT, PMT and exactly the newest complete keyframe.

        For a snapshot. A keyframe is complete once the next picture starts;
        while one is still arriving, the one before it is used. None if it is
        from before ``since``.
        """
        oldest = max(since, self._clock() - MAX_KEYFRAME_AGE_S)
        for i in range(len(self._ring) - 1, -1, -1):
            chunk = self._ring[i]
            if chunk.arrived < oldest:
                return None
            if chunk.key and (picture := self._picture(i)) is not None:
                return self._pat + self._pmt + picture
        return None

    def _picture(self, index: int) -> bytes | None:
        """Return the picture that starts at chunk ``index``, None if unfinished."""
        parts: list[bytes] = []
        for chunk in itertools.islice(self._ring, index, None):
            first = not parts
            for offset, pid in unit_starts(chunk.data):
                if pid == VIDEO_PID and not (first and offset == 0):
                    parts.append(chunk.data[:offset])
                    return b"".join(parts)
            parts.append(chunk.data)
        return None
