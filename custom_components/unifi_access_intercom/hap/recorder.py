"""HKSV recordings: copied H.264 with an H.264 prebuffer, AAC with live gain.

HAP-python's ``RecordingMediaDelegate`` reads H.265 only (ADR 0005), so this
producer brings its own: while armed, ``TsPrebuffer`` keeps the stream; a
recording replays it from the last keyframe before the prebuffer window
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

from .ffmpeg import (
    RECORDING_SAMPLE_RATES,
    TS_INPUT,
    input_args,
    read_errors,
    recording_args,
    stop_process,
)
from .prebuffer import Replay, TsPrebuffer
from .pull import STALL_S

if TYPE_CHECKING:
    from pyhap.hksv_recording import SelectedRecordingConfiguration

_LOGGER = logging.getLogger(__name__)

# Advertised to the hub. Changing it changes the accessory database, which
# disarms recording until the owner toggles it in the Home app: keep it fixed.
PREBUFFER_MS: Final = 4000
# What a recording really goes back, at least. The hub asks for it a moment
# after the motion was found, and motion is found a moment after it began; with
# the advertised 4 s, clips started with the person already at the door. With
# the way to the keyframe before, it is 5 to 10 s. Not more: Scrypted, which also
# sends up to 10 s, notes that hubs hang up on too much of it at once.
# The owner can choose another time. Tried with 10 s: the hub took it all, but
# of 28 s Apple Home showed 20, and cut now the beginning, now the end.
REPLAY_S: Final = 5.0
# A recording never runs longer than this, even if the hub keeps asking.
MAX_RECORDING_S: Final = 180.0


def keep_s(lead_s: float) -> float:
    """How much video to keep: the lead plus a GOP and a bit (~5 s, irregular).

    Live views start from it too, so a short lead does not shrink it.
    """
    return max(lead_s, REPLAY_S) + 7


class IntercomRecorder:
    """A ``pyhap.hds_recording.RecordingProducer`` for the Intercom."""

    prebuffer_ms = PREBUFFER_MS

    def __init__(  # noqa: PLR0913
        self,
        source: str,
        *,
        gain_db: Callable[[], float],
        lead_s: float = REPLAY_S,
        ffmpeg: str = "ffmpeg",
        max_s: float = MAX_RECORDING_S,
        clock: Callable[[], float] = time.monotonic,
        prebuffer: TsPrebuffer | None = None,
        note: Callable[[str], None] = lambda _text: None,
        trace: Callable[[str], None] = lambda _text: None,
    ) -> None:
        """Record ``source``; ``gain_db`` is read at each recording start.

        Recordings go back at least ``lead_s`` seconds. ``prebuffer`` can
        be shared with other doorbells of the Intercom. ``trace`` gets each
        step of a recording, for the timeline of a Ring.
        """
        self._source = source
        self._gain_db = gain_db
        self.lead_s = lead_s
        self._ffmpeg = ffmpeg
        self._max_s = max_s
        self._clock = clock
        self._note = note
        self._trace = trace
        self.prebuffer = prebuffer or TsPrebuffer(
            source, keep_s(lead_s), ffmpeg=ffmpeg, clock=clock, note=note
        )
        self.armed = False
        self.recordings = 0
        self.last_recording: dict[str, object] | None = None

    async def set_armed(self, armed: bool) -> None:  # noqa: FBT001
        """Start or stop the prebuffer as the hub turns recording on or off."""
        _LOGGER.debug("HKSV %s by the hub", "armed" if armed else "disarmed")
        self._note(f"Recording {'on' if armed else 'off'} (Home hub)")
        self.armed = armed
        if armed:
            self.prebuffer.start(self)
        else:
            await self.prebuffer.stop(self)

    async def close(self) -> None:
        """Stop the prebuffer for good."""
        self.armed = False
        await self.prebuffer.stop(self)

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
            replay = self.prebuffer.subscribe(self.lead_s)
            source = list(TS_INPUT)
        else:
            source = input_args(self._source)
        _LOGGER.info(
            "HKSV recording %s: hub selected %s, %s kbps, replay %.1f s",
            self.recordings + 1,
            f"{attrs.width}x{attrs.height}@{attrs.frame_rate}" if attrs else "?",
            selected.video.bitrate_kbps,
            replay.reach_s if replay else 0.0,
        )
        self._trace(
            "Recording asked for by the Home hub, "
            f"goes back {replay.reach_s if replay else 0.0:.1f} s"
        )
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg,
            *recording_args(
                source, sample_rate=sample_rate, gain_db=self._gain_db(), audio=audio
            ),
            stdin=asyncio.subprocess.PIPE if replay else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None  # noqa: S101 - PIPE above
        assert proc.stderr is not None  # noqa: S101
        loop = asyncio.get_running_loop()
        errors = loop.create_task(read_errors(proc.stderr))
        feeder = loop.create_task(_feed(proc, replay)) if replay else None
        self.recordings += 1
        started = self._clock()
        packets = 0
        size = 0
        try:
            async for packet in fmp4_recording_packets(proc.stdout):
                packets += 1
                size += len(packet.data)
                self._trace(f"Recording part {packets}, {len(packet.data) // 1000} kB")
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
            self._note(
                f"Recording {self.recordings}: {duration:.0f} s, {packets} packets"
            )
            self._trace(f"Recording ended after {duration:.1f} s")
            if replay is not None:
                self.prebuffer.unsubscribe(replay)
            if feeder is not None:
                feeder.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feeder
            await stop_process(proc)
            _LOGGER.debug(
                "HKSV recording ended: %s %s", self.last_recording, await errors
            )


async def _feed(proc: asyncio.subprocess.Process, replay: Replay) -> None:
    """Write the replay, then live chunks, into ffmpeg's stdin."""
    stdin = proc.stdin
    assert stdin is not None  # noqa: S101 - PIPE above
    try:
        stdin.write(replay.head)
        replay.head = b""
        await stdin.drain()
        while True:
            async with asyncio.timeout(STALL_S):
                data = await replay.next()
            if data is None:
                break
            stdin.write(data)
            await stdin.drain()
    except BrokenPipeError, ConnectionResetError:
        return
    except TimeoutError:
        _LOGGER.debug("HKSV recording: the stream stopped, ending it")
    with contextlib.suppress(OSError):
        stdin.close()
