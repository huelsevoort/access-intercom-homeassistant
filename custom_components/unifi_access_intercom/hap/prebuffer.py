"""The last seconds of the Intercom stream as MPEG-TS, indexed by keyframe.

While the hub has recording on, one ffmpeg copies the high channel to
MPEG-TS. The ring keeps (time, chunk, starts a keyframe); PAT and PMT are
cached and put in front of every replay, so a consumer can start at any
keyframe. A recording starts at the first real keyframe inside the
prebuffer window, not on a fixed clock: the Intercom's keyframes come
about every 5 s, irregularly and sometimes in pairs.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Final

from .ffmpeg import prebuffer_args, stop_process

_LOGGER = logging.getLogger(__name__)

TS_PACKET: Final = 188
VIDEO_PID: Final = 0x100
# Cut a chunk at the latest after this many packets, so time stamps stay fine.
MAX_CHUNK_PACKETS: Final = 64
MAX_RESTART_DELAY: Final = 30.0


class Replay:
    """What a subscriber gets: buffered bytes, then live chunks until closed."""

    def __init__(self, head: bytes, reach_s: float) -> None:
        """Start with the replayed head; live chunks follow in the queue."""
        self.head = head
        self.reach_s = reach_s
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()


class TsPrebuffer:
    """Pull a source into a keyframe-indexed ring while started."""

    def __init__(
        self,
        source: str,
        keep_s: float,
        *,
        ffmpeg: str = "ffmpeg",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep ``keep_s`` seconds; nothing runs until ``start``."""
        self._source = source
        self._keep_s = keep_s
        self._ffmpeg = ffmpeg
        self._clock = clock
        self._ring: collections.deque[tuple[float, bytes, bool]] = collections.deque()
        self._pat = b""
        self._pmt = b""
        self._pmt_pid = -1
        self._replays: list[Replay] = []
        self._task: asyncio.Task[None] | None = None
        self._chunk = bytearray()
        self._chunk_key = False
        self._chunk_start = 0.0

    @property
    def running(self) -> bool:
        """Whether the pull is on."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start pulling (idempotent)."""
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="unifi_access_intercom prebuffer"
            )

    async def stop(self) -> None:
        """Stop pulling and forget the ring; open replays end."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        self._ring.clear()
        self._chunk.clear()
        for replay in self._replays:
            replay.queue.put_nowait(None)
        self._replays.clear()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            proc = await asyncio.create_subprocess_exec(
                self._ffmpeg,
                *prebuffer_args(self._source),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            _LOGGER.debug("Prebuffer: pulling the stream, keeping %.0f s", self._keep_s)
            started = self._clock()
            try:
                assert proc.stdout is not None  # noqa: S101 - PIPE above
                await self._read(proc.stdout)
            finally:
                await stop_process(proc)
            if self._clock() - started > MAX_RESTART_DELAY:
                delay = 1.0
            _LOGGER.debug("Prebuffer: stream ended, reopening in %.0f s", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RESTART_DELAY)

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                packet = await reader.readexactly(TS_PACKET)
            except asyncio.IncompleteReadError:
                return
            self.feed(packet)

    def feed(self, packet: bytes) -> None:
        """Take one TS packet (public for tests)."""
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        start = bool(packet[1] & 0x40)
        if pid == 0:
            self._pat = packet
            # PAT: pointer field, table header, first program's PMT PID.
            off = 5 + packet[4]
            self._pmt_pid = ((packet[off + 10] & 0x1F) << 8) | packet[off + 11]
            return
        if pid == self._pmt_pid:
            self._pmt = packet
            return
        key = (
            pid == VIDEO_PID
            and start
            and bool(packet[3] & 0x20)  # adaptation field present
            and packet[4] > 0
            and bool(packet[5] & 0x40)  # random_access_indicator
        )
        if key or (
            pid == VIDEO_PID
            and start
            and len(self._chunk) >= MAX_CHUNK_PACKETS * TS_PACKET
        ):
            self._push(bytes(self._chunk), self._chunk_key, self._chunk_start)
            self._chunk = bytearray()
            self._chunk_key = key
        if not self._chunk:
            self._chunk_start = self._clock()
        self._chunk += packet

    def _push(self, data: bytes, key: bool, started: float) -> None:  # noqa: FBT001
        """Add a chunk, stamped with when its first packet arrived."""
        if not data:
            return
        now = self._clock()
        self._ring.append((started, data, key))
        while self._ring and now - self._ring[0][0] > self._keep_s:
            self._ring.popleft()
        for replay in self._replays:
            replay.queue.put_nowait(data)

    def subscribe(self, back_s: float) -> Replay:
        """Replay from the first keyframe after ``now - back_s``, then follow live.

        Starting inside the window keeps the first fragment no longer than
        ``back_s`` (a 5.9 s first fragment made the hub drop a clip); with
        no keyframe inside the window, the newest one is used.
        """
        now = self._clock()
        start = None
        for i, (stamp, _data, key) in enumerate(self._ring):
            if key:
                start = i
                if stamp >= now - back_s:
                    break
        head = bytearray(self._pat + self._pmt)
        reach = 0.0
        if start is not None:
            items = list(self._ring)[start:]
            reach = now - items[0][0]
            for _stamp, data, _key in items:
                head += data
        replay = Replay(bytes(head), reach)
        self._replays.append(replay)
        return replay

    def unsubscribe(self, replay: Replay) -> None:
        """Stop feeding a replay."""
        with contextlib.suppress(ValueError):
            self._replays.remove(replay)

    def last_keyframe(self, settle_s: float = 0.5) -> bytes | None:
        """Return PAT, PMT and the stream from the newest whole keyframe.

        For a snapshot. A keyframe spans many chunks; one younger than
        ``settle_s`` may still be arriving, so the one before it is used then.
        """
        now = self._clock()
        items = list(self._ring)
        if self._chunk:
            items.append((self._chunk_start, bytes(self._chunk), self._chunk_key))
        keys = [i for i, (_stamp, _data, key) in enumerate(items) if key]
        if keys and now - items[keys[-1]][0] < settle_s and len(keys) > 1:
            keys.pop()
        if not keys:
            return None
        return self._pat + self._pmt + b"".join(d for _s, d, _k in items[keys[-1] :])
