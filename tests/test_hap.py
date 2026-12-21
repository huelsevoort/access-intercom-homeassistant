"""The HA-free HomeKit doorbell parts: ffmpeg arguments, prebuffer, motion,
recorder and Talkback, with a stand-in ffmpeg."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import struct
import subprocess
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.unifi_access_intercom.hap import ffmpeg, motion, talkback
from custom_components.unifi_access_intercom.hap import night as night_module
from custom_components.unifi_access_intercom.hap.ffmpeg import (
    NIGHT_LOOK,
    Sources,
    audio_filter,
    input_args,
    live_args,
    night_video_args,
    recording_args,
    tlv_int,
)
from custom_components.unifi_access_intercom.hap.motion import (
    MotionDetector,
    area_for_sensitivity,
    changed_share,
)
from custom_components.unifi_access_intercom.hap.night import NightView
from custom_components.unifi_access_intercom.hap.prebuffer import TsPrebuffer
from custom_components.unifi_access_intercom.hap.recorder import IntercomRecorder
from custom_components.unifi_access_intercom.hap.talkback import (
    TalkbackForwarder,
    rtp_header,
)

FAKE = Path(__file__).parent / "fake_ffmpeg"
HIGH = "rtsps://192.0.2.1:7441/high"
MEDIUM = "rtsps://192.0.2.1:7441/medium"
LOW = "rtsps://192.0.2.1:7441/low"


@pytest.fixture
def fake_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the stand-in ffmpeg first on PATH; returns its argument log."""
    log = tmp_path / "ffmpeg.log"
    monkeypatch.setenv("PATH", f"{FAKE}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_FFMPEG_LOG", str(log))
    return log


def calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_sources_pick_the_smallest_channel_that_fills_the_height() -> None:
    full = Sources(HIGH, MEDIUM, LOW)
    assert full.for_height(240) == LOW
    assert full.for_height(360) == LOW
    assert full.for_height(720) == MEDIUM
    assert full.for_height(1080) == MEDIUM
    assert full.for_height(1600) == HIGH
    only_high = Sources(HIGH)
    assert only_high.for_height(240) == HIGH
    assert only_high.for_height(720) == HIGH


def test_tlv_int_reads_little_endian_bytes() -> None:
    assert tlv_int(b"b\x05", 0) == 1378
    assert tlv_int(None, 7) == 7
    assert tlv_int(20, 0) == 20
    assert tlv_int("24", 0) == 24
    assert tlv_int(1.5, 3) == 3


def test_input_args_rtsps_or_looped_file() -> None:
    assert input_args(HIGH)[-2:] == ["-i", HIGH]
    assert "-tls_verify" in input_args(HIGH)
    assert input_args("fake.mp4")[:4] == ["-re", "-stream_loop", "-1", "-i"]


def test_live_args_copy_video_and_gain_on_opus() -> None:
    config: dict[str, object] = {
        "address": "192.0.2.5",
        "v_port": 50000,
        "a_port": 50002,
        "v_srtp_key": "vkey",
        "a_srtp_key": "akey",
        "v_max_mtu": b"b\x05",
        "v_payload_type": b"c",
        "v_ssrc": b"\x01\x00\x00\x00",
        "a_ssrc": 2,
        "a_sample_rate": 24,
        "a_max_bitrate": 24,
        "a_packet_time": 60,
        "a_payload_type": 110,
    }
    args = live_args(LOW, config, gain_db=12)
    assert args[args.index("-c:v") + 1] == "copy"
    assert args[args.index("-af") + 1] == audio_filter(12)
    assert "volume=12dB" in audio_filter(12)
    assert args[args.index("-frame_duration") + 1] == "60"
    assert "pkt_size=1378" in args[args.index("vkey") + 1]
    assert "pkt_size=512" in args[-1]
    assert args[args.index("-payload_type") + 1] == "99"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.parametrize(("rate", "packet_ms"), [(24, 20), (24, 60), (16, 60)])
def test_live_audio_runs_on_the_negotiated_clock(rate: int, packet_ms: int) -> None:
    """HomeKit counts Opus RTP time in the negotiated sample rate."""
    config: dict[str, object] = {
        "address": "127.0.0.1",
        "v_port": 9,
        "a_port": 9,
        "v_srtp_key": "v",
        "a_srtp_key": "a",
        "a_sample_rate": rate,
        "a_packet_time": packet_ms,
    }
    args = live_args("x", config, gain_db=0)
    audio = args[args.index("-c:a") :]
    encode = audio[: audio.index("-f") + 2]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(10)
        port = sock.getsockname()[1]
        proc = subprocess.Popen(  # noqa: S603
            [
                *("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=2"),
                *encode,
                f"rtp://127.0.0.1:{port}",
            ]
        )
        stamps = [
            struct.unpack("!I", sock.recv(2048)[4:8])[0]
            for _ in range(20)  # RTP only: RTCP is off
        ]
        proc.kill()
        proc.wait()
    steps = [(b - a) & 0xFFFFFFFF for a, b in pairwise(stamps)]
    assert sum(steps) / len(steps) == pytest.approx(rate * packet_ms, rel=0.01)


def test_recording_args_with_and_without_audio() -> None:
    with_audio = recording_args(["-i", "x"], sample_rate=32000, gain_db=6, audio=True)
    assert with_audio[with_audio.index("-b:a") + 1] == "64k"
    assert with_audio[with_audio.index("-af") + 1] == audio_filter(6)
    assert with_audio[with_audio.index("-c:v") + 1] == "copy"
    without = recording_args(["-i", "x"], sample_rate=32000, gain_db=6, audio=False)
    assert "-c:a" not in without


def test_motion_area_and_share() -> None:
    assert area_for_sensitivity(1) == pytest.approx(motion.MAX_AREA)
    assert area_for_sensitivity(100) == pytest.approx(motion.MIN_AREA)
    assert area_for_sensitivity(500) == area_for_sensitivity(100)
    assert changed_share(bytes(4), bytes([255, 0, 30, 10])) == 0.5


def test_motion_holds_then_clears() -> None:
    clock = Clock()
    seen: list[bool] = []
    detector = MotionDetector(LOW, seen.append, sensitivity=100, clock=clock)
    still = bytes(100)
    moved = bytes([200]) * 100
    detector.feed(still)
    detector.feed(still)
    assert seen == []
    detector.feed(moved)
    assert seen == [True]
    clock.now += 5
    detector.feed(moved)
    assert seen == [True]
    clock.now += motion.HOLD_S
    detector.feed(moved)
    assert seen == [True, False]
    assert detector.frames == 5


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_motion_detector_reads_ffmpeg_frames(fake_ffmpeg: Path) -> None:
    seen: list[bool] = []
    detector = MotionDetector(LOW, seen.append, sensitivity=50)
    detector.start()
    detector.start()  # idempotent
    for _ in range(100):
        if seen:
            break
        await asyncio.sleep(0.05)
    assert seen == [True]
    assert detector.running
    await detector.stop()
    assert seen == [True, False]
    assert not detector.running
    args = calls(fake_ffmpeg)[0]
    assert "fps=3,scale=60:80,format=gray" in args
    assert LOW in args


async def test_motion_detector_restarts_with_backoff(
    fake_ffmpeg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "rawvideo")
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    detector = MotionDetector(LOW, lambda _: None)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    detector.start()
    while len(sleeps) < 3:
        await real_sleep(0.02)
    await detector.stop()
    assert sleeps[:3] == [1.0, 2.0, 4.0]


def _ts(pid: int, *, start: bool = False, key: bool = False) -> bytes:
    flags = 0x40 if start else 0
    head = bytes([0x47, flags | (pid >> 8), pid & 0xFF])
    head += bytes([0x30, 1, 0x40]) if key else bytes([0x10])
    return head.ljust(188, b"\xff")


PAT = bytes([0x47, 0x40, 0, 0x10, 0, 0, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0])
PAT = PAT.ljust(188, b"\xff")
PMT = _ts(0x1000, start=True)


def test_prebuffer_replays_from_the_first_keyframe_in_the_window() -> None:
    clock = Clock()
    buffer = TsPrebuffer(HIGH, keep_s=12, clock=clock)
    buffer.feed(PAT)
    buffer.feed(PMT)
    for _ in range(4):  # a keyframe every 5 s
        buffer.feed(_ts(0x100, start=True, key=True))
        buffer.feed(_ts(0x101, start=True))
        buffer.feed(_ts(0x100, start=True))
        clock.now += 5
    # The last keyframe chunk is cut once the next video unit starts.
    buffer.feed(_ts(0x100, start=True, key=True))
    replay = buffer.subscribe(4)
    assert replay.head.startswith(PAT + PMT)
    assert 0 < replay.reach_s <= 5
    # A wide window starts at the oldest keyframe still kept.
    wide = buffer.subscribe(60)
    assert wide.reach_s > replay.reach_s
    for _ in range(70):  # long enough to be cut and sent on
        buffer.feed(_ts(0x100, start=True))
    assert replay.queue.get_nowait()
    buffer.unsubscribe(replay)
    buffer.unsubscribe(replay)
    assert buffer.last_keyframe() is not None


def test_prebuffer_cuts_long_chunks_and_has_no_keyframe_yet() -> None:
    clock = Clock()
    buffer = TsPrebuffer(HIGH, keep_s=10, clock=clock)
    assert buffer.last_keyframe() is None
    for _ in range(70):
        buffer.feed(_ts(0x100, start=True))
    replay = buffer.subscribe(4)
    assert replay.reach_s == 0.0
    assert buffer.last_keyframe() is None


def test_prebuffer_snapshot_skips_a_keyframe_still_arriving() -> None:
    clock = Clock()
    buffer = TsPrebuffer(HIGH, keep_s=30, clock=clock)
    buffer.feed(PAT)
    buffer.feed(PMT)
    buffer.feed(_ts(0x100, start=True, key=True))
    buffer.feed(_ts(0x100, start=True))
    clock.now += 5
    buffer.feed(_ts(0x100, start=True, key=True))
    buffer.feed(_ts(0x100, start=True))
    older = buffer.last_keyframe()
    assert older is not None
    clock.now += 1
    newer = buffer.last_keyframe()
    assert newer is not None
    assert len(older) > len(newer)


async def test_prebuffer_pulls_through_ffmpeg(fake_ffmpeg: Path) -> None:
    buffer = TsPrebuffer(HIGH, keep_s=10)
    buffer.start()
    buffer.start()
    for _ in range(100):
        if buffer.last_keyframe():
            break
        await asyncio.sleep(0.05)
    assert buffer.running
    replay = buffer.subscribe(4)
    await buffer.stop()
    assert replay.queue.get_nowait() is None
    assert not buffer.running
    assert "mpegts" in calls(fake_ffmpeg)[0]


def _selected(sample_rate: int = 3, *, attrs: bool = True) -> Any:
    return SimpleNamespace(
        audio=SimpleNamespace(sample_rate=sample_rate),
        video=SimpleNamespace(
            attributes=[SimpleNamespace(width=1200, height=1600, frame_rate=30)]
            if attrs
            else [],
            bitrate_kbps=2000,
        ),
    )


async def test_recorder_records_straight_from_the_stream(fake_ffmpeg: Path) -> None:
    recorder = IntercomRecorder(HIGH, gain_db=lambda: 9.0)
    packets = [p async for p in recorder.record(_selected(), True)]
    assert packets[0].data.startswith(b"\x00\x00\x00\x0cftyp")
    assert len(packets) == 5  # init, 3 fragments, end marker
    assert packets[-1].is_last
    assert recorder.recordings == 1
    assert recorder.last_recording is not None
    assert recorder.last_recording["selected"] == "1200x1600@30"
    args = calls(fake_ffmpeg)[0]
    assert HIGH in args
    assert args[args.index("-ar") + 1] == "32000"
    assert "volume=9dB" in args[args.index("-af") + 1]


async def test_recorder_replays_the_prebuffer_when_armed(fake_ffmpeg: Path) -> None:
    recorder = IntercomRecorder(HIGH, gain_db=lambda: 12.0)
    await recorder.set_armed(True)
    assert recorder.armed
    for _ in range(100):
        if recorder.prebuffer.last_keyframe():
            break
        await asyncio.sleep(0.05)
    packets = [p async for p in recorder.record(_selected(attrs=False), False)]
    assert len(packets) == 5
    record_args = calls(fake_ffmpeg)[-1]
    assert "pipe:0" in record_args
    assert "-c:a" not in record_args
    await recorder.set_armed(False)
    assert not recorder.prebuffer.running
    await recorder.close()


async def test_recorder_ends_at_the_cap(
    fake_ffmpeg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FRAGMENTS", "50")
    clock = Clock()

    def tick() -> float:
        clock.now += 1
        return clock.now

    recorder = IntercomRecorder(HIGH, gain_db=lambda: 0.0, max_s=3, clock=tick)
    packets = [p async for p in recorder.record(_selected(), True)]
    assert len(packets) < 10


async def test_stop_process_kills_a_stuck_ffmpeg(fake_ffmpeg: Path) -> None:
    proc = await asyncio.create_subprocess_exec(
        "python3",
        "-c",
        "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(30)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None
    await proc.stdout.readline()
    await ffmpeg.stop_process(proc, grace=0.2)
    assert proc.returncode is not None
    await ffmpeg.stop_process(proc)


def test_rtp_header() -> None:
    header = rtp_header(0x1FFFF, 0x1_0000_0001, 7)
    assert header == struct.pack("!BBHII", 0x80, 111, 0xFFFF, 1, 7)


@pytest.mark.usefixtures("socket_enabled")
async def test_talkback_forwards_payloads_with_48k_steps() -> None:
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    sink.setblocking(False)
    port = sink.getsockname()[1]
    opened = 0

    async def open_session() -> tuple[str, int]:
        nonlocal opened
        opened += 1
        return "127.0.0.1", port

    forwarder = TalkbackForwarder(open_session, 20)
    forwarder.send(b"dropped while opening")
    await asyncio.sleep(0.01)
    forwarder.send(b"one")
    forwarder.send(b"two")
    loop = asyncio.get_running_loop()
    first = await loop.sock_recv(sink, 2048)
    second = await loop.sock_recv(sink, 2048)
    assert first[12:] == b"one"
    assert second[12:] == b"two"
    seq1, ts1 = struct.unpack("!HI", first[2:8])
    seq2, ts2 = struct.unpack("!HI", second[2:8])
    assert (seq2 - seq1) & 0xFFFF == 1
    assert (ts2 - ts1) & 0xFFFFFFFF == 960
    assert forwarder.packets == 2
    assert opened == 1
    forwarder.close()
    forwarder.close()
    sink.close()


async def test_talkback_gives_up_when_protect_refuses() -> None:
    async def refuse() -> tuple[str, int]:
        msg = "no key"
        raise RuntimeError(msg)

    forwarder = TalkbackForwarder(refuse, 20)
    forwarder.send(b"x")
    await asyncio.sleep(0.01)
    assert forwarder.failed
    forwarder.send(b"y")
    assert forwarder.packets == 0


@pytest.mark.usefixtures("socket_enabled")
async def test_talkback_stops_after_a_send_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def open_session() -> tuple[str, int]:
        return "127.0.0.1", 9

    forwarder = TalkbackForwarder(open_session, 20)
    forwarder.send(b"x")
    await asyncio.sleep(0.01)

    def broken(*_: object) -> None:
        msg = "unreachable"
        raise OSError(msg)

    assert forwarder._sock is not None
    monkeypatch.setattr(
        forwarder, "_sock", SimpleNamespace(sendto=broken, close=lambda: None)
    )
    forwarder.send(b"y")
    assert forwarder.failed
    forwarder.close()


async def test_talkback_close_cancels_an_open_in_flight() -> None:
    gate = asyncio.Event()

    async def slow() -> tuple[str, int]:
        await gate.wait()
        return "127.0.0.1", 9

    forwarder = TalkbackForwarder(slow, 20)
    forwarder.send(b"x")
    await asyncio.sleep(0)
    forwarder.close()
    await asyncio.sleep(0)
    assert talkback.OPUS_PAYLOAD_TYPE == 111


def test_night_video_args_bound_the_bitrate_and_pick_the_encoder() -> None:
    software = night_video_args({"v_max_bitrate": 299}, height=1280, hardware=False)
    assert software[software.index("-c:v") + 1] == "libx264"
    assert software[software.index("-maxrate") + 1] == "1500k"
    chip = night_video_args({"v_max_bitrate": 9000}, height=1280, hardware=True)
    assert chip[chip.index("-c:v") + 1] == "h264_v4l2m2m"
    assert chip[chip.index("-b:v") + 1] == "4000k"
    args = live_args(
        MEDIUM,
        {
            "address": "192.0.2.5",
            "v_port": 1,
            "a_port": 2,
            "v_srtp_key": "v",
            "a_srtp_key": "a",
        },
        gain_db=0,
        video=software,
    )
    assert "copy" not in args
    assert "libx264" in args


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_night_look_brightens_shadows_and_keeps_black() -> None:
    """The real filter: near-black gets visible, black and white stay."""

    def luma(level: int) -> int:
        out = subprocess.run(  # noqa: S603
            [
                *("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"),
                (
                    f"color=black:s=96x128:r=15:d=1,format=yuv420p,"
                    f"lutyuv=y={level}:u=128:v=128,{NIGHT_LOOK}"
                ),
                *("-frames:v", "1", "-f", "rawvideo", "-"),
            ],
            check=True,
            capture_output=True,
        ).stdout
        return out[96 * 64 + 48]

    assert luma(16) == 16
    assert luma(24) > 60
    assert luma(235) >= 233


async def test_night_view_serves_one_view_and_pauses_after_a_failure() -> None:
    clock = Clock()
    dark = True
    night = NightView(lambda: dark, clock=clock)
    assert night.claim("a")
    assert not night.claim("b")
    night.release("b")
    assert night.active
    night.failed("a")
    assert not night.active
    assert not night.claim("b")
    clock.now += 601
    assert night.claim("b")
    night.release("b")
    dark = False
    assert not night.claim("b")
    assert (night.views, night.failures) == (2, 1)


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_night_view_probes_the_video_chip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    night = NightView(lambda: True)
    await night.probe()
    assert not night.hardware
    monkeypatch.setenv("FAKE_FFMPEG_V4L2", "1")
    await night.probe()
    assert night.hardware
    missing = NightView(lambda: True, ffmpeg="/nonexistent/ffmpeg")
    await missing.probe()
    assert not missing.hardware


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_night_view_probe_gives_up_on_a_stuck_encoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(night_module, "PROBE_TIMEOUT", 0.05)
    monkeypatch.setattr(night_module, "encoder_probe_args", lambda: ["-f", "rtp"])
    night = NightView(lambda: True)
    await night.probe()
    assert not night.hardware
