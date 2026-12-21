"""FFmpeg command lines for live view, HKSV recordings, snapshots and motion.

Pure functions, so the exact arguments are tested without running ffmpeg.
The Intercom streams H.264 High without B-frames, so video is copied by
default (the night picture of a live view is not); only audio is re-encoded
(Opus live, AAC-LC for recordings).
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Final

SRTP_SUITE: Final = "AES_CM_128_HMAC_SHA1_80"
# RTSPS from Protect: certificate names only unifi.local, TCP for reliability.
RTSP_INPUT: Final = ("-rtsp_transport", "tcp", "-tls_verify", "0")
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


# The night picture: 15 fps is all the Intercom delivers in the dark, and
# 960x1280 (its medium channel) is what a Pi 4 filters in real time.
NIGHT_FPS: Final = 15
NIGHT_HEIGHT: Final = 1280
NIGHT_WIDTH: Final = 960
# Keyframe every 2 s, so a lost packet does not freeze the picture for long.
NIGHT_GOP: Final = 2 * NIGHT_FPS
# Limits for the bitrate HomeKit negotiates (kbps); the copied stream has 6000.
NIGHT_MIN_KBPS: Final = 1500
NIGHT_MAX_KBPS: Final = 4000
# Denoise over time first (strong where the picture is still, little where it
# moves), then lift the shadows and some colour. In 10 bit against banding.
# Values tuned on a real night recording of the Intercom.
NIGHT_LOOK: Final = (
    "format=yuv420p10le,hqdn3d=2:4:15:20,"
    "lutyuv=y='64+876*pow(max((val-64)/876-0.015,0)/0.985,0.4)'"
    ":u='512+(val-512)*1.5':v='512+(val-512)*1.5',format=yuv420p"
)


def night_video_args(
    config: dict[str, object], *, height: int, hardware: bool
) -> list[str]:
    """Filter and encode a live view at night, ``height`` lines high."""
    kbps = tlv_int(config.get("v_max_bitrate"), NIGHT_MAX_KBPS)
    kbps = max(NIGHT_MIN_KBPS, min(NIGHT_MAX_KBPS, kbps))
    args = ["-vf", f"fps={NIGHT_FPS},scale=-2:{height},{NIGHT_LOOK}"]
    if hardware:
        args += ["-c:v", "h264_v4l2m2m", "-b:v", f"{kbps}k"]
    else:
        args += [
            *("-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency"),
            *("-crf", "23", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps}k"),
        ]
    return [*args, "-g", str(NIGHT_GOP)]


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


def live_args(
    source: str,
    config: dict[str, object],
    *,
    gain_db: float,
    video: list[str] | None = None,
) -> list[str]:
    """Send H.264 as SRTP and encode the microphone as Opus.

    ``config`` is HAP-python's negotiated stream configuration. Video is
    copied unless ``video`` has other arguments (``night_video_args``).

    HomeKit wants the Opus RTP timestamps in the negotiated sample rate, not
    in the 48 kHz of RFC 7587 that ffmpeg writes: uncorrected they run two or
    three times too fast and the sound breaks up. HA core, Scrypted and
    homebridge all convert them; here a bitstream filter does. ffmpeg's RTCP
    reports would still use 48 kHz, so they are left out for audio, as HA
    core does.
    """
    address = config["address"]
    sample_rate = tlv_int(config.get("a_sample_rate"), 24) * 1000
    v_port = config["v_port"]
    a_port = config["a_port"]
    mtu = tlv_int(config.get("v_max_mtu"), DEFAULT_MTU)
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_args(source),
        "-map",
        "0:v:0",
        *(video or ("-c:v", "copy", "-bsf:v", "dump_extra")),
        "-payload_type",
        str(tlv_int(config.get("v_payload_type"), 99)),
        "-ssrc",
        str(tlv_int(config.get("v_ssrc"), 1)),
        "-f",
        "rtp",
        "-srtp_out_suite",
        SRTP_SUITE,
        "-srtp_out_params",
        str(config["v_srtp_key"]),
        (
            f"srtp://{address}:{v_port}?rtcpport={v_port}"
            f"&localrtcpport={v_port}&pkt_size={mtu}"
        ),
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
        "-f",
        "rtp",
        "-srtp_out_suite",
        SRTP_SUITE,
        "-srtp_out_params",
        str(config["a_srtp_key"]),
        (
            f"srtp://{address}:{a_port}?rtcpport={a_port}"
            f"&localrtcpport={a_port}&pkt_size={AUDIO_PKT_SIZE}"
        ),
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


def snapshot_args(input_: list[str], height: int) -> list[str]:
    """One JPEG frame, scaled to the requested height."""
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_,
        "-frames:v",
        "1",
        "-vf",
        f"scale=-2:{height}",
        "-f",
        "image2",
        "-c:v",
        "mjpeg",
        "-",
    ]


def motion_args(source: str, *, width: int, height: int, fps: int) -> list[str]:
    """Small grey frames for the motion detector, video only."""
    return [
        "-hide_banner",
        "-loglevel",
        "error",
        *input_args(source),
        "-an",
        "-vf",
        f"fps={fps},scale={width}:{height},format=gray",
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
