"""FFmpeg command lines for live view, HKSV recordings, snapshots and motion.

Pure functions, so the exact arguments are tested without running ffmpeg.
The Intercom streams H.264 High without B-frames, so video is copied by
default (not the night picture or info cards); only audio is re-encoded
(Opus live, AAC-LC for recordings).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NamedTuple

from .chip import HERE, PACE, PORT, SOUND
from .crop import Crop
from .look import (
    LIMIT,
    NEUTRAL,
    NIGHT_BLACK,
    NIGHT_COLOUR,
    NIGHT_EXPONENT,
    Look,
)
from .redact import redact

SRTP_SUITE: Final = "AES_CM_128_HMAC_SHA1_80"
# RTSPS from Protect: certificate names only unifi.local, TCP for reliability.
# Without a timeout ffmpeg waits for ever on a console that stopped answering.
RTSP_TIMEOUT_US: Final = 10_000_000
RTSP_INPUT: Final = (
    "-rtsp_transport",
    "tcp",
    "-tls_verify",
    "0",
    "-timeout",
    str(RTSP_TIMEOUT_US),
)
# ffmpeg looks at a stream until it has seen a keyframe, but for 5 s at most. This
# makes it half a second. It then knows the size only from what the camera says
# about the stream beforehand.
HASTY_INPUT: Final = ("-analyzeduration", "500000")
# On four cores ffmpeg decodes several pictures side by side, so each of them comes
# out four later. At 15 a second that is a quarter of a second.
ONE_BY_ONE: Final = ("-thread_type", "slice")
# Seconds of the video buffer, for a snapshot or for the start of a night picture.
TS_INPUT: Final = ("-f", "mpegts", "-i", "pipe:0")
JPEG_INPUT: Final = ("-f", "mjpeg", "-i", "pipe:0")
# An RTP stream that goes on after a restart starts this much further, so the
# controller does not drop its packets as replayed ones (16-bit counter).
RTP_SEQ_STEP: Final = 16384
# ffmpeg's last words, kept for the log.
ERROR_TAIL: Final = 400
# Notification previews / Watch ask for 60 ms Opus frames: room for them.
AUDIO_PKT_SIZE: Final = 512
DEFAULT_MTU: Final = 1378
# FFmpeg stamps Opus RTP with a 48 kHz clock (RFC 7587).
OPUS_RTP_CLOCK: Final = 48000
# HKSV audio: AAC-LC mono at 64 kbps (the hub picks the sample rate).
RECORDING_AUDIO_KBPS: Final = 64
RECORDING_SAMPLE_RATES: Final = {
    0: 8000,
    1: 16000,
    2: 24000,
    3: 32000,
    4: 44100,
    5: 48000,
}


def tlv_int(value: object, default: int) -> int:
    """Read a stream value; HAP-python hands some over as little-endian bytes."""
    if value is None:
        return default
    if isinstance(value, (bytes, bytearray)):
        return int.from_bytes(value, "little")
    if isinstance(value, (int, str)):
        return int(value)
    return default


def audio_filter(gain_db: float) -> str:
    """Build fixed gain plus a limiter for the Intercom's quiet microphone.

    No lookahead normaliser: it would add latency to live view.
    """
    return f"volume={gain_db:g}dB,alimiter=limit=0.9:level=false"


def opus_clock_filter(sample_rate: int) -> str:
    """Rescale ffmpeg's Opus RTP timestamps to HomeKit's sample rate clock."""
    scale = f"{sample_rate}/{OPUS_RTP_CLOCK}"
    return f"setts=pts=PTS*{scale}:dts=DTS*{scale}"


# Heights of the Intercom's channels: low, medium, high.
HEIGHTS: Final = (480, 1280, 1600)
# What the video chip makes instead by day, all three of High. Its memory is
# enough for 1200x1600 and 720x960 at the same time, but not for 960x1280.
CHIP_HEIGHTS: Final = (480, 960, 1600)


@dataclass(frozen=True, slots=True)
class Sources:
    """RTSPS URLs of the Intercom's channels; only ``high`` is required."""

    high: str
    medium: str | None = None
    low: str | None = None

    def for_height(self, height: int) -> str:
        """Pick the smallest channel that still fills the requested height.

        The Intercom streams portrait (1200x1600, 960x1280, 360x480) and iOS
        letterboxes it, so the requested height is what counts: a 640x360
        notification preview is served from low, 1280x720 from medium.
        """
        if height <= HEIGHTS[0] and self.low:
            return self.low
        if height <= HEIGHTS[1] and self.medium:
            return self.medium
        return self.high

    def rank(self, source: str) -> int:
        """Order the channels by size: low, medium, high."""
        return 2 if source == self.high else int(source == self.medium)


class Band(NamedTuple):
    """Lines of the video that have info cards."""

    top: int
    height: int


class Dial(NamedTuple):
    """Where a dial turns in the video, on a tile of this colour."""

    x: int
    y: int
    size: int
    colour: tuple[int, ...]


class DialSheet(NamedTuple):
    """Where a layer has all the turns of a dial, line by line."""

    dial: Dial
    top: int
    columns: int
    turns: int

    @property
    def height(self) -> int:
        """How many lines they take."""
        return -(-self.turns // self.columns) * self.dial.size

    def place(self, turn: int) -> tuple[int, int]:
        """Return the upper left corner of a turn."""
        row, column = divmod(turn, self.columns)
        return column * self.dial.size, self.top + row * self.dial.size

    def filters(self, fps: int) -> str:
        """Show the turn that belongs to the time: once round in a second."""
        size, turn = self.dial.size, f"mod(round(t*{self.turns}),{self.turns})"
        return (
            f"crop=iw:{self.height}:0:{self.top},fps={fps},crop={size}:{size}"
            f":'mod({turn},{self.columns})*{size}'"
            f":'floor({turn}/{self.columns})*{size}'"
        )


# The night picture: 15 fps is all the Intercom delivers in the dark, and
# 960x1280 is what a Pi 4 filters in real time. The high channel has three times
# as much data per pixel as the medium one then. If the video chip decodes it and
# makes it that size, it costs no more than the medium one (``fine``).
NIGHT_FPS: Final = 15
NIGHT_HEIGHT: Final = 1280
NIGHT_WIDTH: Final = 960
# Without the chip a Pi 4 only just keeps up with the high channel (1.1x real
# time). If there is no medium one (no Protect API key), the picture gets smaller:
# 768x1024.
NIGHT_HIGH_HEIGHT: Final = 1024
# A night picture this much later than usual is left out.
LATE_MS: Final = 600
# Keyframe every 2 s, so a lost packet does not freeze the picture for long.
GOP_S: Final = 2
# Info cards by day without the video chip (``chip.py``): on the processor of a
# Pi 4 they cost 1.3 cores at 15 fps and 1.9 at 30 fps.
DAY_FPS: Final = 15
# With the chip the picture keeps the camera's size and rate, and in full size
# also its bitrate; smaller ones get less by their area.
CHIP_FPS: Final = 30
CHIP_KBPS: Final = 6000
# When a view starts, only so much: the first picture is small then and there at
# once. ``Bandwidth`` raises it.
CHIP_FIRST_KBPS: Final = 2000
CHIP_FIRST_KBPS_AWAY: Final = 1000
CHIP_PROGRAM: Final = Path(__file__).with_name("chip.py")
# Runs a program from the bytecode that Home Assistant keeps of it. Python
# itself compiles a program anew every time, which takes a Pi a quarter second.
_LAUNCH: Final = (
    "import sys, importlib.util as u; sys.argv.pop(0); "
    "s = u.spec_from_file_location('__main__', sys.argv[0]); "
    "s.loader.exec_module(u.module_from_spec(s))"
)
# Video between ffmpeg and ``chip.py``. Without ``nobuffer``: it drops the
# keyframe that was read for probing.
QUIET: Final = ("-hide_banner", "-loglevel", "error")
CHIP_OUTPUT: Final = ("-f", "flv", "-flvflags", "no_duration_filesize", "pipe:1")
# Finished pictures, for the night picture: the chip has no such filters.
NIGHT_OUTPUT: Final = (
    *("-fps_mode", "passthrough", "-pix_fmt", "yuv420p"),
    *("-f", "rawvideo", "pipe:1"),
)
CHIP_INPUT: Final = (
    *("-probesize", "32", "-analyzeduration", "0"),
    *("-f", "flv", "-i", "pipe:0"),
)
# The sound between them: plain samples, for everyone to encode as they need it.
SOUND_FORMAT: Final = ("-f", "s16le", "-ar", "24000", "-ac", "1")
# Info cards for a live view: PNG pictures on stdin, one for every second of
# the video. Hardly any probing, or ffmpeg reads many of them before it starts.
LAYER_INPUT: Final = (
    *("-f", "image2pipe", "-probesize", "32", "-analyzeduration", "0"),
    *("-framerate", "1", "-c:v", "png", "-i", "pipe:0"),
)
LAYERED: Final = "layered"
# Limits for the bitrate HomeKit negotiates (kbps); the copied stream has 6000.
NIGHT_MIN_KBPS: Final = 1500
NIGHT_MAX_KBPS: Final = 4000
# Denoise over time first (strong where the picture is still, little where it
# moves), smooth the colour stripes, lift the shadows, then take the rest of
# the grain, which shows only now. The lift is in 10 bit against banding.
# Values tuned on a real night recording of the Intercom.
_NIGHT_LIFT: Final = (
    f"pow(max((val-64)/876-{NIGHT_BLACK},0)/{1 - NIGHT_BLACK:g},{NIGHT_EXPONENT})"
)
# How strongly that filter denoises: within a picture (brightness, colour) and
# over time (the same). It leans on what it has seen, which is nothing when a live
# view starts: the first picture stayed visible for seconds, and the camera
# compresses the dark into blocks of 16x16. So it learns fast at first and smooths
# more within the picture, from the picture with this number on. That is free.
# Values tuned on three minutes of a real night, at three starts.
_DENOISE: Final = (2, 4, 15, 25)
_STARTING: Final[dict[int, tuple[float, float, float, float]]] = {
    0: (12, 4, 1, 1.7),
    2: (8, 4, 2, 3.3),
    4: (5, 4, 4, 6.7),
    6: (3, 4, 4, 6.7),
    8: (2, 4, 8, 13),
    16: _DENOISE,
}
# If the video chip has lifted the shadows already, the grain is larger. But then
# 8 bit are enough, and the processor only has to denoise. It does so twice, which
# leaves less grain than once and strongly. It learns no faster at the start, as
# the high channel has no such blocks. Tuned on three minutes of a real night.
_DENOISE_FINE: Final = ((1, 20, 30, 60), (1, 20, 30, 10))


def _denoise_from_start() -> str:
    """Return the filter that denoises over time, for a video that starts now."""
    names = "luma_spatial", "chroma_spatial", "luma_tmp", "chroma_tmp"
    changes: list[str] = []
    last: tuple[float, ...] = _DENOISE
    for number, values in _STARTING.items():
        orders = ",".join(
            f"hqdn3d@time {name} {value}"
            for name, value, old in zip(names, values, last, strict=True)
            if value != old
        )
        # Half a picture early, so that rounding does not matter.
        changes.append(f"{max(0, number - 0.5) / NIGHT_FPS:.3f} {orders}")
        last = values
    # An FFmpeg that cannot change the filter goes on with the usual values.
    usual = ":".join(map(str, _DENOISE))
    return f"sendcmd=c='{';'.join(changes)}',hqdn3d@time={usual}"


def _denoise_fine(look: Look) -> str:
    """Return all that ffmpeg does to pictures which the video chip has lifted."""
    more = 1 + look.denoise / LIMIT
    return ",".join(
        "hqdn3d=" + ":".join(f"{value * more:g}" for value in strength)
        for strength in _DENOISE_FINE
    )


def night_look(look: Look = NEUTRAL, *, still: bool = False, live: bool = False) -> str:
    """Return the night picture's filters, with the owner's look in them.

    A Pi 4 has hardly any time left for more in a ``live`` view. So the look
    only changes what the filters do anyway, and sharpening is left out there:
    it would take a third longer. A ``still`` has no other pictures to average
    with and is smoothed in itself.
    """
    more = 1 + look.denoise / LIMIT
    first = f"hqdn3d={':'.join(map(str, _DENOISE))}"
    last = f"hqdn3d={8 * more:g}:0:{8 * more:g}:0"
    if live:
        first = _denoise_from_start()
    elif still:
        first, last = "hqdn3d=8:8:0:0", f"nlmeans=s={5 * more:g}:p=7:r=11"
    u, v = (
        f"{512 + 4 * move:g}+(val-512)*{NIGHT_COLOUR * look.colour:g}"
        for move in look.typical_cast
    )
    level = f"64+876*{look.tone_expression(_NIGHT_LIFT)}"
    parts = [
        *("format=yuv420p10le", first, "gblur=sigma=4:planes=6"),
        f"lutyuv=y='{level}':u='{u}':v='{v}'",
        *("format=yuv420p", last),
    ]
    return ",".join(parts + ([] if live else look.sharpening()))


def _layered(
    filters: str, bands: Sequence[Band], fps: int, sheet: DialSheet | None
) -> str:
    """Lay bands over the filtered video; only their lines cost anything."""
    parts = len(bands) + (sheet is not None)
    chains = [
        f"[0:v:0]{filters}[v0]",
        f"[1:v]split={parts}" + "".join(f"[s{i}]" for i in range(parts)),
    ]
    at = 0
    for i, (top, height) in enumerate(bands):
        out = LAYERED if i == parts - 1 else f"v{i + 1}"
        chains += [
            f"[s{i}]crop=iw:{height}:0:{at}[b{i}]",
            # When no more pictures come in, the last one stays.
            f"[v{i}][b{i}]overlay=0:{top}:format=yuv420[{out}]",
        ]
        at += height
    if sheet:
        x, y = sheet.dial[:2]
        chains += [
            f"[s{parts - 1}]{sheet.filters(fps)}[dial]",
            f"[v{parts - 1}][dial]overlay={x}:{y}:format=yuv420[{LAYERED}]",
        ]
    return ";".join(chains)


def encoded_video_args(  # noqa: PLR0913
    config: dict[str, object],
    *,
    height: int,
    night: bool = True,
    bands: Sequence[Band] = (),
    sheet: DialSheet | None = None,
    look: Look = NEUTRAL,
) -> list[str]:
    """Filter and encode a live view, ``height`` lines high.

    ``night`` applies the night look, ``look`` is the owner's. The
    pictures from ``LAYER_INPUT`` hold the ``bands`` one below the other; each
    is laid over its place. The ``sheet`` under them has a dial that turns.

    The processor encodes. ffmpeg's encoder for the video chip of a Raspberry Pi
    (``h264_v4l2m2m``) describes the video (SPS, PPS) only once, before the first
    keyframe. Apple Home then asked for keyframes all the time and showed nothing.
    """
    fps = NIGHT_FPS if night else DAY_FPS
    if night:
        filters = night_look(look, live=True)
    else:
        filters = ",".join(["format=yuv420p", *look.filters(live=True)])
    filters = f"fps={fps},scale=-2:{height},{filters}"
    kbps = tlv_int(config.get("v_max_bitrate"), NIGHT_MAX_KBPS)
    kbps = max(NIGHT_MIN_KBPS, min(NIGHT_MAX_KBPS, kbps))
    args = ["-vf", filters]
    if bands:
        args = ["-filter_complex", _layered(filters, bands, fps, sheet)]
    return [
        *(*args, "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency"),
        *("-crf", "23", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps}k"),
        *("-g", str(GOP_S * fps)),
    ]


def night_snapshot_args(
    input_: list[str],
    height: int,
    *,
    frames: bool,
    skip: int = 0,
    look: Look = NEUTRAL,
) -> list[str]:
    """Make filtered JPEGs of the requested height; the last one counts.

    With ``frames`` the input is the last seconds of the stream, and each
    picture is cleaner than the one before it; else it is a single picture.
    The first ``skip`` of them are passed over.
    """
    filters = night_look(look, still=not frames)
    first = f"select='gte(n,{skip})'," if skip else ""
    return [
        *("-hide_banner", "-loglevel", "error", *input_, "-an"),
        *("-vf", f"{first}scale=-2:{min(height, NIGHT_HEIGHT)},{filters}"),
        *("-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "-"),
    ]


def input_args(url: str) -> list[str]:
    """Input arguments for an RTSPS URL, or a looped file for tests."""
    if url.startswith(("rtsp://", "rtsps://")):
        return [*RTSP_INPUT, "-i", url]
    return ["-re", "-stream_loop", "-1", "-i", url]


def url_host(address: str) -> str:
    """Return an IP address as the host of a URL; anything else is refused."""
    ip = ipaddress.ip_address(address)
    return f"[{ip}]" if ip.version == 6 else str(ip)  # noqa: PLR2004


def live_args(
    source: str,
    config: dict[str, object],
    *,
    gain_db: float,
    restarts: int = 0,
    video: list[str] | None = None,
) -> list[str]:
    """Send H.264 as SRTP and encode the microphone as Opus.

    Video is copied unless ``video`` has other arguments
    (``encoded_video_args``); if those lay pictures over it, they come on stdin.

    ``config`` is HAP-python's negotiated stream configuration. ``restarts``
    counts the ffmpegs that already sent in this session: a new one goes on
    with higher RTP sequence numbers, or the controller takes its packets for
    replayed ones and shows nothing until they have caught up.

    The controller's RTCP goes to our own socket on the video port (see
    ``live.py``), so ffmpeg does not bind it.
    """
    layer = video is not None and "-filter_complex" in video
    return [
        *("-hide_banner", "-loglevel", "error", *input_args(source)),
        *(LAYER_INPUT if layer else ()),
        *("-map", f"[{LAYERED}]" if layer else "0:v:0"),
        *(video or ("-c:v", "copy", "-bsf:v", "dump_extra")),
        *_video_output(config, restarts),
        *_audio_output(config, restarts, gain_db),
    ]


def chip_command(  # noqa: PLR0913
    source: str,
    *,
    gain_db: float,
    ffmpeg: str = "ffmpeg",
    look: Look = NEUTRAL,
    start: int | None = None,
    hasty: bool = True,
) -> list[str]:
    """Return a video with cards and look made on the Pi's video chip.

    ``chip.py`` runs an ffmpeg that gets video and sound from the camera. The
    cards come on stdin, and so does who watches (``chip_viewer``), and in which
    of the ``HEIGHTS``. ``start`` is a pipe with what the video buffer has of
    ``source``. If it is ``hasty``, ffmpeg does not look at
    the stream until a keyframe comes.
    """
    camera, more = _coded_camera(source, gain_db, ffmpeg, hasty=hasty, start=start)
    return _chip(camera, CHIP_HEIGHTS[::-1], look, more)


def _coded_camera(
    source: str, gain_db: float, ffmpeg: str, *, hasty: bool, start: int | None
) -> tuple[list[str], list[str]]:
    """Return what brings the camera's own video, and options for ``start``."""
    camera = [
        *(ffmpeg, *QUIET),
        *(HASTY_INPUT if hasty else ()),
        *input_args(source),
        *("-map", "0:v:0", "-c:v", "copy"),
        # Not only from the next keyframe on: the buffer has the one before.
        *(("-copyinkf:v",) if start is not None else ()),
        *CHIP_OUTPUT,
        *_chip_sound(gain_db),
    ]
    return camera, ["--start", str(start)] if start is not None else []


class Start(NamedTuple):
    """What a video buffer has for the start of a live view."""

    # A pipe with the video from the last keyframe on, and how old that is.
    pipe: int
    age_s: float


def night_command(  # noqa: PLR0913
    source: str,
    *,
    heights: Sequence[int],
    gain_db: float,
    ffmpeg: str = "ffmpeg",
    look: Look = NEUTRAL,
    hasty: bool = True,
    start: Start | None = None,
) -> list[str]:
    """Return a night picture that ``chip.py`` encodes, with cards on it.

    The rest is as in ``chip_command``, but ffmpeg makes the picture, with the
    owner's look, and hands it over finished: as large as the first of the
    ``heights``, of which the chip can make the others. With ``start`` all of
    it comes through that pipe and nothing from the camera itself.
    """
    size = heights[0] * 3 // 4, heights[0]  # all channels are portrait 3:4
    filters = [f"fps={NIGHT_FPS}", f"scale={size[0]}:{size[1]}"]
    input_, more = input_args(source), []
    if start is not None:
        input_, more = list(TS_INPUT), ["--start", str(start.pipe)]
        filters.insert(1, _in_time(time.time() - start.age_s))
    filters.append(night_look(look, live=True))
    camera = [
        *(ffmpeg, *QUIET, *(HASTY_INPUT if hasty else ()), *ONE_BY_ONE),
        *input_,
        *("-map", "0:v:0", "-vf", ",".join(filters)),
        *(*NIGHT_OUTPUT, *_chip_sound(gain_db)),
    ]
    return _night(camera, size, heights, more)


def fine_night_command(  # noqa: PLR0913
    source: str,
    *,
    heights: Sequence[int],
    gain_db: float,
    ffmpeg: str = "ffmpeg",
    look: Look = NEUTRAL,
    hasty: bool = True,
    start: int | None = None,
) -> list[str]:
    """Return a night picture of the high channel, which the chip decodes.

    It also makes it smaller and lifts the shadows, with the owner's look, and
    ffmpeg only denoises. The rest is as in ``chip_command``.
    """
    camera, more = _coded_camera(source, gain_db, ffmpeg, hasty=hasty, start=start)
    return _fine_night(camera, heights, ffmpeg, look, more)


def _fine_night(
    camera: list[str],
    heights: Sequence[int],
    ffmpeg: str,
    look: Look,
    more: Sequence[str],
) -> list[str]:
    size = heights[0] * 3 // 4, heights[0]
    filters = [
        *(ffmpeg, *QUIET, "-probesize", "32", "-analyzeduration", "0"),
        *("-f", "rawvideo", "-pixel_format", "yuv420p"),
        *("-video_size", _numbers(size), "-framerate", str(NIGHT_FPS), "-i", "pipe:0"),
        *("-vf", _denoise_fine(look)),
        *NIGHT_OUTPUT,
    ]
    tone = look.tone_for_chip(night=True)
    chip = ["--filter", json.dumps(filters), "--tone", tone, *more]
    return _night(camera, size, heights, chip)


def _in_time(began: float) -> str:
    """Leave out pictures that come too late, except for the very first.

    ffmpeg decodes what a buffer has much faster than it was taken, but the
    filters of the night picture only just keep up. So the first picture is
    shown at once, and the next one is one of now. ``began`` is when the first was
    taken (Unix time).

    Each picture's time becomes its delay in milliseconds. In the variables of
    the expression: 0 is the delay that is usual, 1 how many pictures were left
    out without getting closer to it, 2 whether this one stays, 3 the delay when
    it last got closer: by 20 ms a picture, as from a buffer. After an outage the
    delay stays longer than before, or gets shorter only slowly. Then that is the
    usual one from now on.
    """
    late = f"settb=1/1000,setpts='RTCTIME/1000-{began * 1000:.0f}-PTS'"
    closer = "if(lt(pts,ld(3)-20*(1+ld(1))),st(1,0)*st(3,pts),st(1,ld(1)+1))"
    parts = [
        f"st(0,if(gt(ld(1),{NIGHT_FPS}),pts,min(ld(0)+0.02,pts)))",
        f"st(2,eq(n,0)+lt(pts,ld(0)+{LATE_MS}))",
        f"if(ld(2),st(1,0)*st(3,1e9),{closer})",
        "ld(2)",
    ]
    return f"{late},select='{';'.join(parts)}',setpts=N/({NIGHT_FPS}*TB)"


def _chip_sound(gain_db: float) -> list[str]:
    """Return the sound for ``chip.py``."""
    filters = f"{audio_filter(gain_db)},aresample=async=1"
    return [
        # Silence where some is missing, or later sound would come too early.
        *("-map", "0:a:0", "-af", filters),
        *(*SOUND_FORMAT, "-flush_packets", "1", SOUND),
    ]


type Senders = tuple[str, int, list[str], list[str]]


def chip_viewer(
    config: dict[str, object], *, restarts: int = 0, ffmpeg: str = "ffmpeg"
) -> Senders:
    """Return how ``chip.py`` sends video and sound to one controller.

    That is the address and the port of the video, what makes packets of it and
    what sends the sound. ``config`` and ``restarts`` are those of ``live_args``.
    """
    here = {**config, "address": HERE, "v_port": PORT}
    video = [
        *(ffmpeg, *QUIET, *CHIP_INPUT, "-map", "0:v:0"),
        *("-c:v", "copy", "-bsf:v", "h264_mp4toannexb"),
        *_video_output(here, restarts),
    ]
    sound = [
        *(ffmpeg, *QUIET, "-probesize", "32", "-analyzeduration", "0"),
        *(*SOUND_FORMAT, "-i", "pipe:0"),
        *_audio_output(config, restarts),
    ]
    return str(config["address"]), tlv_int(config["v_port"], 0), video, sound


def chip_kbps(height: int) -> int:
    """Return the full bitrate of a picture of this height."""
    return CHIP_KBPS * height**2 // HEIGHTS[-1] ** 2


def chip_probe_command(ffmpeg: str = "ffmpeg", look: Look = NEUTRAL) -> list[str]:
    """Return a run of the chip on a drawn video of the Intercom's full size."""
    camera = _drawn_camera(ffmpeg, CHIP_FPS)
    return _chip(camera, HEIGHTS[-1:], look, ["--always", str(CHIP_KBPS)])


def fine_night_probe_command(ffmpeg: str = "ffmpeg") -> list[str]:
    """Return a run of the chip and the filters on such a video."""
    camera, always = _drawn_camera(ffmpeg, NIGHT_FPS), ["--always", str(NIGHT_MAX_KBPS)]
    return _fine_night(camera, [NIGHT_HEIGHT], ffmpeg, NEUTRAL, always)


def _drawn_camera(ffmpeg: str, fps: int) -> list[str]:
    return [
        *(ffmpeg, *QUIET, "-f", "lavfi", "-i", f"testsrc2=size=1200x1600:rate={fps}"),
        *("-frames:v", "15", "-pix_fmt", "yuv420p", "-c:v", "libx264"),
        *("-preset", "ultrafast", "-tune", "zerolatency", *CHIP_OUTPUT),
    ]


def night_probe_command(ffmpeg: str = "ffmpeg") -> list[str]:
    """Return a run of the chip on finished pictures of the night's size."""
    size = NIGHT_WIDTH, NIGHT_HEIGHT
    camera = [
        *(ffmpeg, *QUIET, "-f", "lavfi", "-i"),
        f"testsrc2=size={size[0]}x{size[1]}:rate={NIGHT_FPS}",
        *("-frames:v", "10", *NIGHT_OUTPUT),
    ]
    return _night(camera, size, size[1:], ["--always", str(NIGHT_MAX_KBPS)])


def _chip(
    camera: list[str],
    heights: Sequence[int],
    look: Look,
    more: Sequence[str] = (),
) -> list[str]:
    if tone := look.tone_for_chip():
        more = [*more, "--tone", tone]
    return _launched(
        *("--fps", str(CHIP_FPS), "--heights", _numbers(heights), *more, "--", *camera)
    )


def _night(
    camera: list[str],
    size: tuple[int, int],
    heights: Sequence[int],
    more: Sequence[str] = (),
) -> list[str]:
    return _launched(
        *("--fps", str(NIGHT_FPS), "--heights", _numbers(heights)),
        *("--raw", _numbers(size), *more, "--", *camera),
    )


def _numbers(numbers: Sequence[int]) -> str:
    return "x".join(map(str, numbers))


def _launched(*args: str) -> list[str]:
    """Return a run of ``chip.py``."""
    # Isolated: neither the environment nor files next to it are imported.
    return [sys.executable, "-I", "-c", _LAUNCH, str(CHIP_PROGRAM), *args]


def _srtp(config: dict[str, object], kind: str, restarts: int, size: int) -> list[str]:
    """Send one stream; ``kind`` is v or a, as in the names of ``config``."""
    address = url_host(str(config["address"]))
    port = config[f"{kind}_port"]
    return [
        *("-seq", str(restarts * RTP_SEQ_STEP), "-f", "rtp"),
        *("-srtp_out_suite", SRTP_SUITE),
        *("-srtp_out_params", str(config[f"{kind}_srtp_key"])),
        f"srtp://{address}:{port}?rtcpport={port}&pkt_size={size}",
    ]


def _video_output(config: dict[str, object], restarts: int) -> list[str]:
    return [
        *("-payload_type", str(tlv_int(config.get("v_payload_type"), 99))),
        *("-ssrc", str(tlv_int(config.get("v_ssrc"), 1))),
        *_srtp(config, "v", restarts, tlv_int(config.get("v_max_mtu"), DEFAULT_MTU)),
    ]


def _audio_output(
    config: dict[str, object], restarts: int, gain_db: float | None = None
) -> list[str]:
    """Send the microphone as Opus, louder by ``gain_db`` unless it already is.

    HomeKit wants the Opus RTP timestamps in the negotiated sample rate, not
    in the 48 kHz of RFC 7587 that ffmpeg writes: uncorrected they run two or
    three times too fast and the sound breaks up. HA core, Scrypted and
    homebridge all convert them; here a bitstream filter does. ffmpeg's RTCP
    reports would still use 48 kHz, so they are left out for audio, as HA
    core does.
    """
    sample_rate = tlv_int(config.get("a_sample_rate"), 24) * 1000
    return [
        *("-map", "0:a:0"),
        *(() if gain_db is None else ("-af", audio_filter(gain_db))),
        *("-c:a", "libopus", "-application", "lowdelay"),
        *("-ac", "1", "-ar", str(sample_rate)),
        *("-b:a", f"{tlv_int(config.get('a_max_bitrate'), 24)}k"),
        *("-frame_duration", str(tlv_int(config.get("a_packet_time"), 20))),
        *("-bsf:a", opus_clock_filter(sample_rate), "-rtpflags", "skip_rtcp"),
        *("-payload_type", str(tlv_int(config.get("a_payload_type"), 110))),
        *("-ssrc", str(tlv_int(config.get("a_ssrc"), 2))),
        *_srtp(config, "a", restarts, AUDIO_PKT_SIZE),
    ]


def recording_args(
    input_: list[str], *, sample_rate: int, gain_db: float, audio: bool
) -> list[str]:
    """Copy H.264 into fragmented MP4 for HKSV, AAC-LC audio with live gain.

    Fragments follow the source's keyframes (``frag_keyframe``); the hub
    accepted the Intercom's irregular ~5 s GOP copied 1:1 (#21, test 3).
    """
    audio_args = (
        [
            "-map",
            "0:a:0",
            "-af",
            audio_filter(gain_db),
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-b:a",
            f"{RECORDING_AUDIO_KBPS}k",
        ]
        if audio
        else []
    )
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_,
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        *audio_args,
        "-f",
        "mp4",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof+skip_trailer",
        "-",
    ]


def _still_filters(look: Look) -> list[str]:
    """Filter a still, which may be a JPEG with full range."""
    filters = look.filters()
    return ["scale=out_range=tv", "format=yuv420p", *filters] if filters else []


def look_args(look: Look) -> list[str]:
    """Apply a look to the JPEG on stdin."""
    return [
        *("-hide_banner", "-loglevel", "error", *JPEG_INPUT, "-frames:v", "1"),
        *("-vf", ",".join(_still_filters(look) or ["null"])),
        *("-f", "image2", "-c:v", "mjpeg", "-q:v", "3", "-"),
    ]


def snapshot_args(  # noqa: PLR0913
    input_: list[str],
    height: int,
    crop: Crop | None = None,
    *,
    sharp: int = 0,
    skip: int = 0,
    look: Look = NEUTRAL,
) -> list[str]:
    """One JPEG frame or a part of it, scaled to the requested height.

    With ``sharp`` it gets up to that high, as far as the camera has the pixels.
    Of a video, the first ``skip`` pictures are passed over.
    """
    scale = f"scale=-2:{height}"
    if sharp > height:
        scale = f"scale=-2:'max({height},min(ih,{sharp}))'"
    filters = [scale]
    if crop:
        filters.insert(0, crop.ffmpeg_filter())
    if skip:
        filters.insert(0, f"select='gte(n,{skip})'")
    filters += _still_filters(look)
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_,
        "-frames:v",
        "1",
        "-vf",
        ",".join(filters),
        "-f",
        "image2",
        "-c:v",
        "mjpeg",
        # Without it ffmpeg squeezes the picture until it looks blurry.
        "-q:v",
        "3",
        "-",
    ]


def motion_args(source: str, *, width: int, height: int, fps: int) -> list[str]:
    """Small grey pictures, one byte per pixel, video only.

    One decoder thread and no deblocking: a third less CPU, and the
    difference does not matter at this size.
    """
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-skip_loop_filter",
        "all",
        *input_args(source),
        "-an",
        "-filter_threads",
        "1",
        "-vf",
        f"fps={fps},scale={width}:{height},format=gray",
        "-f",
        "rawvideo",
        "-",
    ]


def prebuffer_args(source: str, *, prompt: bool = False) -> list[str]:
    """Copy the stream to MPEG-TS on stdout (video PID 0x100, audio 0x101).

    The sound comes in pieces of up to 0.35 s, which a recording does not mind.
    With ``prompt`` it comes at once.
    """
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_args(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-f",
        "mpegts",
        "-pat_period",
        "0.5",
        *(("-pes_payload_size", "0") if prompt else ()),
        "-",
    ]


async def read_errors(
    stream: asyncio.StreamReader, on_pace: Callable[[str], None] | None = None
) -> str:
    """Read ffmpeg's stderr to its end; return the redacted last line or two.

    Always read it: a full pipe would block ffmpeg. ``on_pace`` gets the
    reports of ``chip.py``, which are no errors.
    """
    tail = b""
    start = PACE.encode()
    while data := await stream.read(4096):
        *lines, rest = (tail + data).split(b"\n")
        errors = []
        for line in lines:
            if on_pace and line.startswith(start):
                on_pace(line.removeprefix(start).decode(errors="replace"))
            else:
                errors.append(line)
        tail = b"\n".join((*errors, rest))[-ERROR_TAIL * 4 :]
    text = redact(tail.decode(errors="replace"))
    return " | ".join(text.split("\n")[-3:]).strip(" |")[-ERROR_TAIL:]


async def stop_process(proc: asyncio.subprocess.Process, grace: float = 3) -> None:
    """Stop an ffmpeg whose output nobody reads any more.

    A graceful SIGTERM can block on a full stdout pipe, so it is killed after
    a short grace period; stdin is closed first so a pipe input ends.
    """
    if proc.stdin is not None and not proc.stdin.is_closing():
        proc.stdin.close()
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
