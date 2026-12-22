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
from dataclasses import dataclass
from typing import Final

from .crop import Crop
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
# What a snapshot is made of when it does not come from the stream itself.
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
        if height <= 480 and self.low:  # noqa: PLR2004 - low channel height
            return self.low
        if height <= 1280 and self.medium:  # noqa: PLR2004 - medium channel height
            return self.medium
        return self.high

    def rank(self, source: str) -> int:
        """Order the channels by size: low, medium, high."""
        return 2 if source == self.high else int(source == self.medium)


# The night picture: 15 fps is all the Intercom delivers in the dark, and
# 960x1280 (its medium channel) is what a Pi 4 filters in real time.
NIGHT_FPS: Final = 15
NIGHT_HEIGHT: Final = 1280
NIGHT_WIDTH: Final = 960
# From the high channel (no Protect API key) a Pi 4 only just keeps up with
# that (1.1x real time), so the picture gets smaller: 768x1024.
NIGHT_HIGH_HEIGHT: Final = 1024
# With info cards on top a Pi 4 falls behind (0.9x real time at 960x1280), so
# the picture gets a fifth smaller. Widths stay multiples of 32 for its encoder.
NIGHT_LAYER_HEIGHT: Final = 1152
NIGHT_HIGH_LAYER_HEIGHT: Final = 896
# Keyframe every 2 s, so a lost packet does not freeze the picture for long.
GOP_S: Final = 2
# Info cards by day cost a Pi 4 1.3 cores at 15 fps and 1.9 at 30 fps.
DAY_FPS: Final = 15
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
    "gblur=sigma=4:planes=6,"
    "lutyuv=y='64+876*pow(max((val-64)/876-0.015,0)/0.985,0.4)'"
    ":u='512+(val-512)*1.5':v='512+(val-512)*1.5',format=yuv420p"
)
NIGHT_LOOK: Final = f"format=yuv420p10le,hqdn3d=2:4:15:25,{_NIGHT_LIFT},hqdn3d=8:0:8:0"
# A single picture has no others to average with: smooth it in itself.
NIGHT_STILL_LOOK: Final = (
    f"format=yuv420p10le,hqdn3d=8:8:0:0,{_NIGHT_LIFT},nlmeans=s=5:p=7:r=11"
)


def encoded_video_args(
    config: dict[str, object],
    *,
    height: int,
    hardware: bool,
    night: bool = True,
    layer_top: int | None = None,
) -> list[str]:
    """Filter and encode a live view, ``height`` lines high.

    ``night`` applies the night look. With ``layer_top`` the pictures from
    ``LAYER_INPUT`` are laid over it, that many lines from the top.
    """
    fps = NIGHT_FPS if night else DAY_FPS
    look = NIGHT_LOOK if night else "format=yuv420p"
    filters = f"fps={fps},scale=-2:{height},{look}"
    kbps = tlv_int(config.get("v_max_bitrate"), NIGHT_MAX_KBPS)
    kbps = max(NIGHT_MIN_KBPS, min(NIGHT_MAX_KBPS, kbps))
    args = ["-vf", filters]
    if layer_top is not None:
        # When no more pictures come in, the last one stays.
        overlay = f"[v][1:v]overlay=0:{layer_top}:format=yuv420"
        args = ["-filter_complex", f"[0:v:0]{filters}[v];{overlay}[{LAYERED}]"]
    if hardware:
        args += ["-c:v", "h264_v4l2m2m", "-b:v", f"{kbps}k"]
    else:
        args += [
            *("-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency"),
            *("-crf", "23", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps}k"),
        ]
    return [*args, "-g", str(GOP_S * fps)]


def night_snapshot_args(input_: list[str], height: int, *, frames: bool) -> list[str]:
    """Make filtered JPEGs of the requested height; the last one counts.

    With ``frames`` the input is the last seconds of the stream, and each
    picture is cleaner than the one before it; else it is a single picture.
    """
    look = NIGHT_LOOK if frames else NIGHT_STILL_LOOK
    return [
        *("-hide_banner", "-loglevel", "error", *input_, "-an"),
        *("-vf", f"scale=-2:{min(height, NIGHT_HEIGHT)},{look}"),
        *("-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "-"),
    ]


def encoder_probe_args() -> list[str]:
    """Encode a few frames on the Pi's video chip, raw H.264 on stdout."""
    return [
        *("-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i"),
        f"testsrc2=size={NIGHT_WIDTH}x{NIGHT_HEIGHT}:rate={NIGHT_FPS}",
        *("-frames:v", "10", "-pix_fmt", "yuv420p"),
        *("-c:v", "h264_v4l2m2m", "-b:v", "2000k", "-f", "h264", "-"),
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

    HomeKit wants the Opus RTP timestamps in the negotiated sample rate, not
    in the 48 kHz of RFC 7587 that ffmpeg writes: uncorrected they run two or
    three times too fast and the sound breaks up. HA core, Scrypted and
    homebridge all convert them; here a bitstream filter does. ffmpeg's RTCP
    reports would still use 48 kHz, so they are left out for audio, as HA
    core does.
    """
    address = url_host(str(config["address"]))
    seq = str(restarts * RTP_SEQ_STEP)
    sample_rate = tlv_int(config.get("a_sample_rate"), 24) * 1000
    v_port = config["v_port"]
    a_port = config["a_port"]
    mtu = tlv_int(config.get("v_max_mtu"), DEFAULT_MTU)
    layer = video is not None and "-filter_complex" in video
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_args(source),
        *(LAYER_INPUT if layer else ()),
        "-map",
        f"[{LAYERED}]" if layer else "0:v:0",
        *(video or ("-c:v", "copy", "-bsf:v", "dump_extra")),
        "-payload_type",
        str(tlv_int(config.get("v_payload_type"), 99)),
        "-ssrc",
        str(tlv_int(config.get("v_ssrc"), 1)),
        "-seq",
        seq,
        "-f",
        "rtp",
        "-srtp_out_suite",
        SRTP_SUITE,
        "-srtp_out_params",
        str(config["v_srtp_key"]),
        f"srtp://{address}:{v_port}?rtcpport={v_port}&pkt_size={mtu}",
        "-map",
        "0:a:0",
        "-af",
        audio_filter(gain_db),
        "-c:a",
        "libopus",
        "-application",
        "lowdelay",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-b:a",
        f"{tlv_int(config.get('a_max_bitrate'), 24)}k",
        "-frame_duration",
        str(tlv_int(config.get("a_packet_time"), 20)),
        "-bsf:a",
        opus_clock_filter(sample_rate),
        "-rtpflags",
        "skip_rtcp",
        "-payload_type",
        str(tlv_int(config.get("a_payload_type"), 110)),
        "-ssrc",
        str(tlv_int(config.get("a_ssrc"), 2)),
        "-seq",
        seq,
        "-f",
        "rtp",
        "-srtp_out_suite",
        SRTP_SUITE,
        "-srtp_out_params",
        str(config["a_srtp_key"]),
        f"srtp://{address}:{a_port}?rtcpport={a_port}&pkt_size={AUDIO_PKT_SIZE}",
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


def snapshot_args(
    input_: list[str], height: int, crop: Crop | None = None, *, sharp: int = 0
) -> list[str]:
    """One JPEG frame or a part of it, scaled to the requested height.

    With ``sharp`` it gets up to that high, as far as the camera has the pixels.
    """
    scale = f"scale=-2:{height}"
    if sharp > height:
        scale = f"scale=-2:'max({height},min(ih,{sharp}))'"
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_,
        "-frames:v",
        "1",
        "-vf",
        f"{crop.ffmpeg_filter()},{scale}" if crop else scale,
        "-f",
        "image2",
        "-c:v",
        "mjpeg",
        # Without it ffmpeg squeezes the picture until it looks blurry.
        "-q:v",
        "3",
        "-",
    ]


def motion_args(
    source: str, *, width: int, height: int, fps: int, threshold: int
) -> list[str]:
    """Which pixels changed since the last small grey frame, video only.

    One byte per pixel, 1 where the grey level moved by more than
    ``threshold``. One decoder thread and no deblocking: a third less CPU,
    and the difference does not matter at this size.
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
        (
            f"fps={fps},scale={width}:{height},format=gray,"
            f"tblend=all_mode=difference,lut=c0='gt(val,{threshold})'"
        ),
        "-f",
        "rawvideo",
        "-",
    ]


def prebuffer_args(source: str) -> list[str]:
    """Copy the stream to MPEG-TS on stdout (video PID 0x100, audio 0x101)."""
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
        "-",
    ]


async def read_errors(stream: asyncio.StreamReader) -> str:
    """Read ffmpeg's stderr to its end; return the redacted last line or two.

    Always read it: a full pipe would block ffmpeg.
    """
    tail = b""
    while data := await stream.read(4096):
        tail = (tail + data)[-ERROR_TAIL * 4 :]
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
