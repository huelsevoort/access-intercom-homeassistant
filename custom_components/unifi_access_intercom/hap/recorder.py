"""HKSV recordings: copied H.264 with an H.264 prebuffer, AAC with live gain.

HAP-python's ``RecordingMediaDelegate`` reads H.265 only (ADR 0005), so this
producer brings its own: while armed, ``TsPrebuffer`` keeps the stream; a
recording replays it from the first keyframe inside the prebuffer window
and follows live, through ffmpeg into fragmented MP4.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Final

from pyhap.hds_recording import RecordingPacket, fmp4_recording_packets

from .ffmpeg import RECORDING_SAMPLE_RATES, input_args, recording_args, stop_process
from .prebuffer import Replay, TsPrebuffer

if TYPE_CHECKING:
    from pyhap.hksv_recording import SelectedRecordingConfiguration

_LOGGER = logging.getLogger(__name__)

# Advertised to the hub. Changing it changes the accessory database, which
# disarms recording until the owner toggles it in the Home app: keep it fixed.
PREBUFFER_MS: Final = 4000
# Keep the prebuffer plus a GOP and a bit (the Intercom: ~5 s, irregular).
KEEP_S: Final = PREBUFFER_MS / 1000 + 7
# A recording never runs longer than this, even if the hub keeps asking.
MAX_RECORDING_S: Final = 180.0


class IntercomRecorder:
    """A ``pyhap.hds_recording.RecordingProducer`` for the Intercom."""

    prebuffer_ms = PREBUFFER_MS

    def __init__(
        self,
        source: str,
        *,
        gain_db: Callable[[], float],
        ffmpeg: str = "ffmpeg",
        max_s: float = MAX_RECORDING_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Record ``source``; ``gain_db`` is read at each recording start."""
        self._source = source
        self._gain_db = gain_db
        self._ffmpeg = ffmpeg
        self._max_s = max_s
        self._clock = clock
        self.prebuffer = TsPrebuffer(source, KEEP_S, ffmpeg=ffmpeg, clock=clock)
        self.armed = False
        self.recordings = 0
        self.last_recording: dict[str, object] | None = None

    async def set_armed(self, armed: bool) -> None:  # noqa: FBT001
        """Start or stop the prebuffer as the hub turns recording on or off."""
        _LOGGER.debug("HKSV %s by the hub", "armed" if armed else "disarmed")
        self.armed = armed
        if armed:
            self.prebuffer.start()
        else:
            await self.prebuffer.stop()

    async def close(self) -> None:
        """Stop the prebuffer for good."""
        self.armed = False
        await self.prebuffer.stop()

    async def record(
        self,
        selected: SelectedRecordingConfiguration,
        audio: bool,  # noqa: FBT001
    ) -> AsyncIterator[RecordingPacket]:
        """Yield the init segment and media fragments for one recording."""
        sample_rate = RECORDING_SAMPLE_RATES.get(int(selected.audio.sample_rate), 32000)
        attrs = selected.video.attributes[0] if selected.video.attributes else None
        replay: Replay | None = None
        if self.prebuffer.running:
            replay = self.prebuffer.subscribe(self.prebuffer_ms / 1000)
            source = ["-f", "mpegts", "-i", "pipe:0"]
        else:
            source = input_args(self._source)
        _LOGGER.info(
            "HKSV recording %s: hub selected %s, %s kbps, replay %.1f s",
            self.recordings + 1,
            f"{attrs.width}x{attrs.height}@{attrs.frame_rate}" if attrs else "?",
            selected.video.bitrate_kbps,
            replay.reach_s if replay else 0.0,
        )
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg,
            *recording_args(
                source, sample_rate=sample_rate, gain_db=self._gain_db(), audio=audio
            ),
            stdin=asyncio.subprocess.PIPE if replay else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        feeder = (
            asyncio.get_running_loop().create_task(_feed(proc, replay))
            if replay
            else None
        )
        self.recordings += 1
        started = self._clock()
        packets = 0
        size = 0
        try:
            assert proc.stdout is not None  # noqa: S101 - PIPE above
            async for packet in fmp4_recording_packets(proc.stdout):
                packets += 1
                size += len(packet.data)
                yield packet
                if self._clock() - started >= self._max_s:
                    _LOGGER.info("HKSV recording reached %.0f s, ending", self._max_s)
                    break
        finally:
            duration = self._clock() - started
            self.last_recording = {
                "duration_s": round(duration, 1),
                "packets": packets,
                "bytes": size,
                "replay_s": round(replay.reach_s, 1) if replay else 0.0,
                "selected": (
                    f"{attrs.width}x{attrs.height}@{attrs.frame_rate}"
                    if attrs
                    else None
                ),
                "hub_bitrate_kbps": selected.video.bitrate_kbps,
            }
            _LOGGER.debug("HKSV recording ended: %s", self.last_recording)
            if replay is not None:
                self.prebuffer.unsubscribe(replay)
            if feeder is not None:
                feeder.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feeder
            await stop_process(proc)


async def _feed(proc: asyncio.subprocess.Process, replay: Replay) -> None:
    """Write the replay, then live chunks, into ffmpeg's stdin."""
    stdin = proc.stdin
    assert stdin is not None  # noqa: S101 - PIPE above
    try:
        stdin.write(replay.head)
        await stdin.drain()
        while (data := await replay.queue.get()) is not None:
            stdin.write(data)
            await stdin.drain()
    except BrokenPipeError, ConnectionResetError:
        return
    with contextlib.suppress(OSError):
        stdin.close()
