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
import sys
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from custom_components.unifi_access_intercom.hap import (
    encoder_slot,
    ffmpeg,
    motion,
    prebuffer,
    pull,
    talkback,
    zones,
)
from custom_components.unifi_access_intercom.hap import recorder as recorder_module
from custom_components.unifi_access_intercom.hap.encoder_slot import EncoderSlot, Making
from custom_components.unifi_access_intercom.hap.ffmpeg import (
    NIGHT_OUTPUT,
    Sources,
    audio_filter,
    encoded_video_args,
    fine_night_command,
    input_args,
    live_args,
    night_command,
    night_look,
    prebuffer_args,
    recording_args,
    snapshot_args,
    tlv_int,
    url_host,
)
from custom_components.unifi_access_intercom.hap.look import Look
from custom_components.unifi_access_intercom.hap.motion import (
    MotionDetector,
    spot_for_sensitivity,
    spots,
)
from custom_components.unifi_access_intercom.hap.prebuffer import (
    LostSyncError,
    TsPrebuffer,
)
from custom_components.unifi_access_intercom.hap.pull import Pull
from custom_components.unifi_access_intercom.hap.recorder import IntercomRecorder
from custom_components.unifi_access_intercom.hap.redact import redact
from custom_components.unifi_access_intercom.hap.talkback import (
    TalkbackForwarder,
    rtp_header,
)

REAL_SLEEP = asyncio.sleep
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


async def until(condition: Callable[[], object]) -> None:
    """Wait up to 10 s for something another process causes."""
    for _ in range(500):
        if condition():
            return
        await REAL_SLEEP(0.02)
    pytest.fail("it did not happen")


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
    # Without it ffmpeg waits for ever on a console that hangs.
    assert input_args(HIGH)[input_args(HIGH).index("-timeout") + 1] == "10000000"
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
    # Our own socket hears the controller's reports, not ffmpeg.
    assert "localrtcpport" not in " ".join(args)
    # A restarted ffmpeg goes on with higher sequence numbers.
    seqs = [args[i + 1] for i, a in enumerate(args) if a == "-seq"]
    assert seqs == ["0", "0"]
    again = live_args(LOW, config, gain_db=12, restarts=2)
    assert [again[i + 1] for i, a in enumerate(again) if a == "-seq"] == ["32768"] * 2


def test_controller_address_must_be_an_ip() -> None:
    assert url_host("192.0.2.5") == "192.0.2.5"
    assert url_host("2001:db8::1") == "[2001:db8::1]"
    with pytest.raises(ValueError, match="does not appear to be"):
        url_host("192.0.2.5:1?localaddr=x")


def test_redact_hides_stream_keys() -> None:
    text = f"Error opening input file {HIGH}?enableSrtp: srtp://192.0.2.5:1 failed"
    assert redact(text) == "Error opening input file rtsps://... srtp://... failed"


@pytest.mark.parametrize(
    ("text", "clean"),
    [
        # ffmpeg, aiohttp and the resolver as they really put it.
        (
            (
                "[tcp @ 0x55e43c450f40] Connection to tcp://192.0.2.1:7441?timeout=0 "
                "failed: Connection refused"
            ),
            "[tcp @ 0x55e43c450f40] Connection to tcp://... failed: Connection refused",
        ),
        (
            "Failed to resolve hostname console.home: Name or service not known",
            "Failed to resolve hostname <address>: Name or service not known",
        ),
        (
            "getaddrinfo(console.home, 5000): Name or service not known",
            "getaddrinfo(<address>, 5000): Name or service not known",
        ),
        (
            (
                "Cannot connect to host console.home:443 ssl:default "
                "[Connect call failed ('192.0.2.1', 443)]"
            ),
            (
                "Cannot connect to host <address> ssl:default "
                "[Connect call failed ('<address>', 443)]"
            ),
        ),
        ("no route to 192.0.2.1:443.", "no route to <address>."),
        ("[2001:db8::1]:443 and ::1", "[<address>]:443 and <address>"),
        ("aa:bb:cc:dd:ee:ff or AA-BB-CC-DD-EE-FF", "<address> or <address>"),
        # No addresses: these stay.
        ("at 23:15:12, v1.2.3.45, 1280x720@30", "at 23:15:12, v1.2.3.45, 1280x720@30"),
        ("Ring while no Home hub listens", "Ring while no Home hub listens"),
    ],
)
def test_redact_hides_addresses(text: str, clean: str) -> None:
    assert redact(text) == clean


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


def test_motion_spot() -> None:
    assert spot_for_sensitivity(1) == pytest.approx(motion.MAX_SPOT)
    assert spot_for_sensitivity(100) == pytest.approx(motion.MIN_SPOT)
    assert spot_for_sensitivity(500) == spot_for_sensitivity(100)


def test_motion_counts_connected_changes_only() -> None:
    changed = np.zeros((motion.HEIGHT, motion.WIDTH), np.bool_)
    changed[0:6, 0:12] = True  # two cells side by side
    changed[6:12, 12:18] = True  # and one touching at the corner
    changed[60:66, 60:66] = True  # one elsewhere
    changed[100, 0:4] = True  # too few in their cell
    assert sorted(spot.size for spot in spots(changed)) == [36, 3 * 36]


DOWN = np.arange(motion.HEIGHT)[:, None]


class Yard:
    """Pictures of a still scene with noise, and a detector that sees them."""

    def __init__(self, brightness: int) -> None:
        self.clock = Clock()
        self.seen: list[bool] = []
        self.detector = MotionDetector(
            lambda: LOW, self.seen.append, sensitivity=50, clock=self.clock
        )
        self._random = np.random.default_rng(1)
        columns = np.arange(motion.WIDTH) % 9 * brightness // 40
        self.empty = np.tile(brightness + columns, (motion.HEIGHT, 1))
        self.watch(5, lambda _second: self.empty)
        assert self.seen == []

    def watch(self, seconds: float, look: Callable[[float], Any]) -> None:
        for i in range(round(seconds * motion.FPS)):
            noise = self._random.integers(-1, 2, self.empty.shape)
            picture = np.clip(look(i / motion.FPS) + noise, 0, 255)
            self.detector.feed(picture.astype(np.uint8).tobytes())
            self.clock.now += 1 / motion.FPS

    def person(self, column: int, height: int, contrast: int) -> Any:
        picture = self.empty.copy()
        picture[80 - height : 80, column : column + height // 4] += contrast
        return picture


@pytest.mark.parametrize(("brightness", "contrast"), [(110, -50), (6, 12)])
def test_motion_finds_a_person_far_away(brightness: int, contrast: int) -> None:
    """By day and in the dark; under 1 % of the picture, which used to be missed."""
    yard = Yard(brightness)
    yard.watch(3, lambda second: yard.person(int(60 - 6 * second), 20, contrast))
    assert yard.seen == [True]
    yard.watch(motion.HOLD_S - 2, lambda _second: yard.empty)
    assert yard.seen == [True]
    yard.watch(4, lambda _second: yard.empty)
    assert yard.seen == [True, False]


def test_motion_goes_on_while_someone_stands_at_the_door() -> None:
    yard = Yard(110)
    yard.watch(2, lambda second: yard.person(int(40 - 5 * second), 40, -50))
    yard.watch(60, lambda second: yard.person(30 + int(second) % 2, 40, -50))
    assert yard.seen == [True]


def test_motion_ends_for_a_parked_car() -> None:
    yard = Yard(110)
    still = motion.STILL_FRAMES / motion.FPS
    yard.watch(2, lambda second: yard.person(int(40 - 10 * second), 60, -50))
    yard.watch(still + motion.HOLD_S + 2, lambda _second: yard.person(20, 60, -50))
    assert yard.seen == [True, False]


def test_motion_ignores_a_changing_exposure() -> None:
    yard = Yard(110)
    yard.watch(20, lambda second: yard.empty * (1 - second / 100))
    assert yard.seen == []


def test_motion_ignores_a_raindrop() -> None:
    yard = Yard(110)
    yard.watch(0.4, lambda _second: yard.person(20, 60, 50))
    yard.watch(3, lambda _second: yard.empty)
    assert yard.seen == []


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_motion_detector_reads_ffmpeg_frames(fake_ffmpeg: Path) -> None:
    seen: list[bool] = []
    detector = MotionDetector(lambda: LOW, seen.append, sensitivity=50)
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
    assert "fps=5,scale=90:120,format=gray" in args[args.index("-vf") + 1]
    assert LOW in args


class FastSleep:
    """Skip real waiting; remember the pauses between attempts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
        self.pauses: list[float] = []
        self._clock = clock
        self.real = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", self)

    async def __call__(self, delay: float) -> None:
        if delay >= 1:
            self.pauses.append(delay)
        self._clock.now += delay
        await self.real(0.001)


async def test_pull_tries_again_with_growing_pauses(
    fake_ffmpeg: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "mpegts")
    monkeypatch.setattr(pull, "OUTAGE_S", 5.0)
    clock = Clock()
    notes: list[str] = []
    outages: list[str | None] = []
    sleep = FastSleep(monkeypatch, clock)
    buffer = TsPrebuffer(
        HIGH, 10, clock=clock, note=notes.append, on_outage=outages.append
    )
    buffer.start()
    await until(lambda: len(sleep.pauses) >= 7)
    assert buffer.running
    assert not buffer.pull.flowing
    assert sleep.pauses[:7] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert buffer.pull.last_error == "the stream ended: fake failure"
    # One warning, one note and one report per outage, however long it lasts.
    assert caplog.text.count("trying again") == 1
    assert notes == ["Video buffer lost: the stream ended: fake failure"]
    assert outages == ["the stream ended: fake failure"]
    # The stream comes back and stays.
    monkeypatch.delenv("FAKE_FFMPEG_FAIL")
    monkeypatch.setattr(pull, "HEALTHY_S", 0.0)
    monkeypatch.setattr(pull, "STALL_S", 1e9)
    buffer.pull._stall_s = 1e9
    seen = len(sleep.pauses)
    await until(lambda: buffer.pull.flowing)
    await buffer.stop()
    assert outages[-1] is None
    assert len(sleep.pauses) <= seen + 1


async def test_pull_starts_over_when_the_stream_hangs(
    fake_ffmpeg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "rawvideo")
    detector = MotionDetector(lambda: LOW, lambda _: None)
    detector.pull._stall_s = 0.3
    detector.start()
    await until(lambda: len(calls(fake_ffmpeg)) >= 2)
    assert detector.pull.last_error == "no data for 0 s"
    assert detector.pull.restarts >= 1
    await detector.stop()


async def test_pull_survives_a_missing_ffmpeg_and_a_broken_consumer(
    fake_ffmpeg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = Pull("Test", list, lambda _: None, ffmpeg="/nonexistent/ffmpeg")
    missing.start()
    await until(lambda: missing.last_error)
    assert missing.last_error is not None
    assert missing.last_error.startswith("ffmpeg did not start")
    assert missing.running
    await missing.stop()
    await missing.stop()

    def broken(_data: bytes) -> None:
        msg = "bug"
        raise RuntimeError(msg)

    buggy = Pull("Test", lambda: ["-f", "rawvideo", "-"], broken)
    buggy.start()
    await until(lambda: buggy.last_error)
    assert buggy.last_error == "unexpected RuntimeError"
    assert buggy.running
    await buggy.stop()

    def no_pipe() -> None:
        msg = "too many open files"
        raise OSError(msg)

    monkeypatch.setattr(os, "pipe", no_pipe)
    full = Pull("Test", list, lambda _: None)
    full.start()
    await until(lambda: full.last_error)
    assert full.last_error is not None
    assert "too many open files" in full.last_error
    await full.stop()


async def test_pull_reports_the_end_of_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    monkeypatch.setattr(pull, "OUTAGE_S", 0.0)
    monkeypatch.setattr(pull, "HEALTHY_S", 0.3)
    online = tmp_path / "online"
    script = (
        "import pathlib,sys,time\n"
        f"if not pathlib.Path({str(online)!r}).exists(): sys.exit('offline')\n"
        "while True: print('data', flush=True); time.sleep(0.05)\n"
    )
    outages: list[str | None] = []
    notes: list[str] = []
    stream = Pull(
        "Test",
        lambda: ["-c", script],
        lambda _: None,
        ffmpeg=sys.executable,
        on_outage=outages.append,
        note=notes.append,
        max_delay=0.1,
    )
    stream.start()
    await until(lambda: outages)
    assert outages == ["the stream ended: offline"]
    online.touch()
    await until(lambda: len(outages) == 2)
    assert outages[1] is None
    assert stream.flowing
    assert "Test: working again after" in caplog.text
    assert notes[-1].startswith("Test back after")
    await stream.stop()


def test_pipe_keeps_its_size_where_it_cannot_grow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read, write = os.pipe()
    assert pull.enlarge(read) == pull.PIPE_SIZE
    monkeypatch.setattr(pull, "PIPE_SIZE", -1)
    assert pull.enlarge(read) == pull.DEFAULT_PIPE_SIZE
    os.close(read)
    os.close(write)


def _ts(pid: int, *, start: bool = False, key: bool = False) -> bytes:
    flags = 0x40 if start else 0
    head = bytes([0x47, flags | (pid >> 8), pid & 0xFF])
    head += bytes([0x30, 1, 0x40]) if key else bytes([0x10])
    return head.ljust(188, b"\xff")


PAT = bytes([0x47, 0x40, 0, 0x10, 0, 0, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0])
PAT = PAT.ljust(188, b"\xff")
PMT = _ts(0x1000, start=True)


KEY = _ts(0x100, start=True, key=True)
NEXT = _ts(0x100, start=True)
MORE = _ts(0x100)
SOUND = _ts(0x101, start=True)


def test_prebuffer_replays_from_the_last_keyframe_before_the_window() -> None:
    clock = Clock()
    buffer = TsPrebuffer(HIGH, keep_s=12, clock=clock)
    buffer.feed(PAT + PMT)
    for _ in range(4):  # a keyframe every 5 s
        buffer.feed(KEY + SOUND + NEXT)
        clock.now += 5
    buffer.feed(NEXT + KEY)
    replay = buffer.subscribe(4)
    assert replay.head == PAT + PMT + KEY + SOUND + NEXT + NEXT + KEY
    assert replay.reach_s == 5
    # Exactly as old as asked for is old enough.
    assert buffer.subscribe(5).reach_s == 5
    assert buffer.subscribe(0).reach_s == 0
    clock.now += 1
    # A wide window starts at the oldest keyframe still kept.
    assert buffer.subscribe(60).reach_s == 11
    buffer.feed(NEXT)
    assert replay.queue.get_nowait() == NEXT
    buffer.unsubscribe(replay)
    buffer.unsubscribe(replay)
    assert buffer.size == 9 * 188


async def test_a_live_view_starts_from_the_newest_keyframe() -> None:
    clock = Clock()
    buffer = TsPrebuffer(HIGH, keep_s=12, clock=clock)
    buffer.feed(PAT + PMT + NEXT)
    assert not buffer.flowing  # without a keyframe there is nothing to see
    buffer.feed(KEY + SOUND + NEXT)
    clock.now += 1
    buffer.feed(NEXT + KEY + MORE)
    assert buffer.flowing
    clock.now += 3
    assert not buffer.flowing

    reader, writer = os.pipe()
    pouring = asyncio.create_task(
        buffer.pour(buffer.subscribe(0), os.fdopen(writer, "wb", 0))
    )
    await until(lambda: buffer.pull.watched)
    buffer.feed(NEXT + SOUND)
    expected = PAT + PMT + KEY + MORE + NEXT + SOUND
    await asyncio.sleep(0.05)
    assert os.read(reader, 1 << 20) == expected
    # The reader has seen enough: with the next block it ends.
    os.close(reader)
    buffer.feed(NEXT)
    await asyncio.wait_for(pouring, 5)
    assert not buffer.pull.watched
    assert not buffer._replays

    # It also ends with the buffer, and with more on its way than a pipe holds.
    buffer.feed(KEY + MORE * 20_000)
    for ends in (True, False):
        reader, writer = os.pipe()
        pouring = asyncio.create_task(
            buffer.pour(buffer.subscribe(0), os.fdopen(writer, "wb", 0))
        )
        await until(lambda: buffer.pull.watched)
        if ends:
            os.close(reader)
        else:
            await buffer.stop()
            await asyncio.to_thread(_drain, reader)
        await asyncio.wait_for(pouring, 5)
        assert not buffer.pull.watched


def _drain(pipe: int) -> None:
    while os.read(pipe, 1 << 20):
        pass
    os.close(pipe)


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_a_watched_stream_is_read_more_often(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    real = asyncio.sleep

    async def sleep(delay: float) -> None:
        pauses.append(delay)
        await real(0.001)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    stream = Pull("Test", lambda: prebuffer_args(HIGH), lambda _: None)
    stream.start()
    await until(lambda: pull.POLL_S in pauses)
    stream.watched = 1
    await until(lambda: pull.WATCHED_POLL_S in pauses)
    await stream.stop()


def test_prebuffer_takes_blocks_cut_anywhere() -> None:
    stream = PAT + PMT + KEY + MORE + SOUND + NEXT + KEY + MORE + NEXT
    whole = TsPrebuffer(HIGH, keep_s=10)
    whole.feed(stream)
    pieces = TsPrebuffer(HIGH, keep_s=10)
    for i in range(0, len(stream), 101):
        pieces.feed(stream[i : i + 101])
    expected = PAT + PMT + KEY + MORE
    assert whole.last_keyframe() == pieces.last_keyframe() == expected
    assert whole.subscribe(5).head == pieces.subscribe(5).head
    with pytest.raises(LostSyncError):
        whole.feed(b"x" * 188)


def test_prebuffer_forgets_the_picture_of_a_stream_that_hangs() -> None:
    clock = Clock()
    buffer = TsPrebuffer(HIGH, keep_s=30, clock=clock)
    assert buffer.last_keyframe() is None
    buffer.feed(PAT + PMT + NEXT)
    assert buffer.last_keyframe() is None
    assert buffer.subscribe(4).reach_s == 0.0
    buffer.feed(KEY + NEXT)
    assert buffer.last_keyframe() is not None
    clock.now += prebuffer.MAX_KEYFRAME_AGE_S + 1
    assert buffer.last_keyframe() is None
    clock.now += 30
    assert buffer.subscribe(4).head == PAT + PMT


def test_prebuffer_snapshot_skips_a_keyframe_still_arriving() -> None:
    buffer = TsPrebuffer(HIGH, keep_s=30)
    buffer.feed(PAT + PMT + KEY + MORE + SOUND + NEXT)
    buffer.feed(KEY)
    buffer.feed(MORE + MORE)
    assert buffer.last_keyframe() == PAT + PMT + KEY + MORE + SOUND
    buffer.feed(NEXT)
    assert buffer.last_keyframe() == PAT + PMT + KEY + MORE + MORE


def test_prebuffer_ends_a_replay_nobody_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prebuffer, "MAX_BACKLOG", 3 * 188)
    buffer = TsPrebuffer(HIGH, keep_s=30)
    replay = buffer.subscribe(4)
    for _ in range(5):
        buffer.feed(NEXT)
    chunks = [replay.queue.get_nowait() for _ in range(replay.queue.qsize())]
    assert chunks == [NEXT, NEXT, NEXT, None]


async def test_prebuffer_runs_for_as_long_as_one_doorbell_needs_it(
    fake_ffmpeg: Path,
) -> None:
    buffer = TsPrebuffer(HIGH, keep_s=10)
    first, second = (
        IntercomRecorder(HIGH, gain_db=lambda: 0.0, prebuffer=buffer) for _ in range(2)
    )
    await first.set_armed(True)
    await second.set_armed(True)
    await first.set_armed(False)
    assert buffer.running
    await second.close()
    assert not buffer.running
    assert len(calls(fake_ffmpeg)) <= 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_prebuffer_keyframe_makes_a_picture(tmp_path: Path) -> None:
    """A real stream: exactly one keyframe is enough for the snapshot."""
    stream = tmp_path / "stream.ts"
    subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"),
            "testsrc2=s=240x320:r=30:d=3",
            *("-f", "lavfi", "-i", "sine=d=3", "-g", "45", "-bf", "0"),
            *("-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac"),
            *("-f", "mpegts", str(stream)),
        ],
        check=True,
    )
    data = stream.read_bytes()
    buffer = TsPrebuffer(HIGH, keep_s=30)
    for i in range(0, len(data), 10_000):
        buffer.feed(data[i : i + 10_000])
    picture = buffer.last_keyframe()
    assert picture is not None
    assert len(picture) < len(data) / 4
    done = subprocess.run(  # noqa: S603
        [*("ffmpeg",), *snapshot_args(list(ffmpeg.TS_INPUT), 160)],
        input=picture,
        capture_output=True,
        check=True,
    )
    assert done.stdout.startswith(b"\xff\xd8")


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
    steps: list[str] = []
    recorder = IntercomRecorder(HIGH, gain_db=lambda: 9.0, trace=steps.append)
    packets = [p async for p in recorder.record(_selected(), True)]
    assert steps[0] == "Recording asked for by the Home hub, goes back 0.0 s"
    assert steps[1].startswith("Recording part 1, ")
    assert steps[-1].startswith("Recording ended after ")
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


@pytest.mark.parametrize(("lead", "kept"), [(0, 12), (5, 12), (10, 17)])
def test_the_buffer_holds_the_chosen_lead(lead: float, kept: float) -> None:
    recorder = IntercomRecorder(HIGH, gain_db=lambda: 0.0, lead_s=lead)
    assert recorder.lead_s == lead
    assert recorder.prebuffer._keep_s == kept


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


@pytest.mark.parametrize("ends", [True, False])
async def test_recorder_feeds_ffmpeg_until_the_stream_stops(
    monkeypatch: pytest.MonkeyPatch,
    ends: bool,  # noqa: FBT001
) -> None:
    """The buffer ends the replay, or nothing comes any more."""
    monkeypatch.setattr(recorder_module, "STALL_S", 0.2)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    replay = prebuffer.Replay(b"head", 1.0)
    assert replay.put(b" one")
    assert replay.put(b" two")
    if ends:
        replay.queue.put_nowait(None)
    await recorder_module._feed(proc, replay)
    assert proc.stdout is not None
    assert await proc.stdout.read() == b"head one two"
    assert replay.backlog == 0
    # ffmpeg is gone: nothing to do.
    await proc.wait()
    await recorder_module._feed(proc, prebuffer.Replay(b"x" * 100_000, 1.0))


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


def test_encoded_video_args_bound_the_bitrate() -> None:
    video = encoded_video_args({"v_max_bitrate": 299}, height=1280)
    assert video[video.index("-maxrate") + 1] == "1500k"
    more = encoded_video_args({"v_max_bitrate": 9000}, height=1280)
    assert more[more.index("-maxrate") + 1] == "4000k"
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
        video=video,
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
                    f"lutyuv=y={level}:u=128:v=128,{night_look()}"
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


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_the_first_picture_of_a_live_night_picture_is_soon_forgotten() -> None:
    """The real filter: the camera's blocks are in the first picture only."""

    def blocks(filters: str) -> list[int]:
        # Every other block of the first picture is two levels brighter.
        block = "22+2*eq(N,0)*mod(floor(X/16)+floor(Y/16),2)"
        out = subprocess.run(  # noqa: S603
            [
                *("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"),
                (
                    f"color=black:s=96x128:r=15:d=2,format=yuv420p,"
                    f"geq=lum='{block}':cb=128:cr=128,{filters}"
                ),
                *("-f", "rawvideo", "-"),
            ],
            check=True,
            capture_output=True,
        ).stdout
        size = 96 * 128 * 3 // 2
        pictures = [out[at : at + size] for at in range(0, len(out), size)]
        assert len(pictures) == 30
        middle = 96 * 72
        return [abs(p[middle + 40] - p[middle + 56]) for p in pictures]

    before, now = blocks(night_look()), blocks(night_look(live=True))
    assert min(before[:6]) > 3
    assert max(now) <= 2
    assert now[-1] == 0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_the_night_picture_of_the_high_channel_is_only_denoised() -> None:
    """The real filter, which gets its pictures from the video chip."""
    look = Look(denoise=50)
    command = fine_night_command(HIGH, heights=[128], gain_db=0, look=look)
    assert command[command.index("--raw") + 1] == "96x128"
    assert command[command.index("--tone") + 1] == look.tone_for_chip(night=True)
    camera = command[command.index("--") + 1 :]
    assert HIGH in camera
    assert "copy" in camera
    # Something rough that does not move, and grain that is new in every picture.
    rng = np.random.default_rng(1)
    still = np.full((30, 192, 96), 128, np.int16)
    still[:, :128] = rng.integers(80, 100, (128, 96))
    grain = still.copy()
    grain[:, :128] += rng.integers(-15, 16, (30, 128, 96), np.int16)
    out = subprocess.run(  # noqa: S603
        json.loads(command[command.index("--filter") + 1]),
        input=grain.astype(np.uint8).tobytes(),
        check=True,
        capture_output=True,
    ).stdout
    # One for each: the program gives them the camera's times.
    shown = np.frombuffer(out, np.uint8).reshape(30, 192, 96)[-1, :128]
    before, after = (
        np.abs(p - still[0, :128]).mean() for p in (grain[-1, :128], shown)
    )
    assert after < before / 2
    assert abs(float(shown.mean()) - 90) < 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
async def test_a_night_picture_from_the_buffer_skips_to_now() -> None:
    """The real filter: 6 s of video at once, or as fast as a camera sends it."""

    async def shown(age_s: float, *speed: str, seconds: int = 6) -> int:
        command = night_command(
            MEDIUM, heights=[128], gain_db=0, start=ffmpeg.Start(9, age_s)
        )
        filters = command[command.index("-vf") + 1]
        # The night look takes time here and has nothing to do with it.
        filters = filters[: filters.index(",format=yuv420p10le")]
        process = await asyncio.create_subprocess_exec(
            *("ffmpeg", "-loglevel", "error", *speed, "-f", "lavfi"),
            *("-i", f"color=gray:s=96x128:r=15:d={seconds}", "-vf", filters),
            *NIGHT_OUTPUT[:-1],
            "-",
            stdout=asyncio.subprocess.PIPE,
        )
        pictures, _ = await process.communicate()
        return len(pictures) // (96 * 128 * 3 // 2)

    skipped, in_time, late, slow = await asyncio.gather(
        *(shown(5.5), shown(0), shown(9, "-re", seconds=3)),
        shown(9, "-readrate", "1.05", seconds=3),
    )
    # The first one, and those of the last second.
    assert 4 < skipped < 20
    assert in_time == 90
    # What stays late after an outage is shown all the same, a second later. The
    # same goes for a camera that catches up slowly.
    assert 5 < late < 35
    assert 5 < slow < 35


def test_a_night_picture_with_a_buffer_reads_nothing_else() -> None:
    parts: dict[str, Any] = {"heights": [1280, 480], "gain_db": 0}
    live = night_command(MEDIUM, **parts)
    assert MEDIUM in live
    assert "--start" not in live
    buffered = night_command(MEDIUM, **parts, start=ffmpeg.Start(9, 2.5))
    assert MEDIUM not in buffered
    assert buffered[buffered.index("--start") + 1] == "9"
    assert buffered.index("--start") < buffered.index("--")
    assert buffered[buffered.index("-i") - 1 :][:3] == ["mpegts", "-i", "pipe:0"]


async def test_encoder_slot_serves_one_view_and_pauses_after_a_failure() -> None:
    clock = Clock()
    dark = True
    night = EncoderSlot(lambda: dark, clock=clock)
    assert night.claim("a") is Making.NIGHT
    assert night.claim("b") is Making.COPY
    night.release("b")
    assert night.active
    night.failed("a")
    assert not night.active
    assert night.claim("b") is Making.COPY
    clock.now += 601
    assert night.claim("b") is Making.NIGHT
    night.release("b")
    dark = False
    assert night.claim("b") is Making.COPY
    assert (night.views, night.failures) == (2, 1)
    # What had worked gets one more try, but not again and again.
    dark = True
    for later, paused in ((601, False), (599, True), (601, False)):
        clock.now += later
        assert night.claim("c") is Making.NIGHT
        night.failed("c", worked=True)
        assert night.paused is paused


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_the_chip_is_tried_only_for_cards_by_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "chip.py"
    monkeypatch.setattr(ffmpeg, "CHIP_PROGRAM", program)
    # It cannot do the night picture.
    program.write_text("import sys; raise SystemExit('--raw' in sys.argv)")
    dark = True
    night = EncoderSlot(lambda: dark)
    await night.probe()
    assert not night.chip
    assert not night.chip_night
    both = EncoderSlot(lambda: dark, always=True)
    probe = asyncio.create_task(both.probe())
    await asyncio.sleep(0)
    # Two on the chip at once can hang it.
    assert both.claim("a") is Making.COPY
    await probe
    assert both.chip
    assert not both.tones  # nobody wants a look
    dark = False
    assert [both.claim(name) for name in "ab"] == ["chip", "copy"]
    dark = True
    assert both.claim("b") is Making.COPY
    both.release("a")
    assert [both.claim(name) for name in "ab"] == ["night", "copy"]
    both.release("a")
    program.write_text("raise SystemExit('no chip')")
    await both.probe()
    assert not both.chip
    dark = False
    assert both.claim("a") is Making.CARDS


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_the_chip_encodes_the_night_picture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "chip.py"
    monkeypatch.setattr(ffmpeg, "CHIP_PROGRAM", program)
    program.write_text("import sys; raise SystemExit('--raw' not in sys.argv)")
    dark = True
    slot = EncoderSlot(lambda: dark, always=True)
    await slot.probe()
    assert (slot.chip_night, slot.fine, slot.chip) == (True, True, False)
    assert [slot.claim(name) for name in "ab"] == ["chip_night", "copy"]
    slot.failed("a")
    assert not slot.active
    # It may only be able to encode what the processor decodes and filters.
    program.write_text("import sys; raise SystemExit('--filter' in sys.argv)")
    await slot.probe()
    assert (slot.chip_night, slot.fine) == (True, False)


async def test_a_night_picture_that_fails_is_made_of_the_medium_channel() -> None:
    clock = Clock()
    slot = EncoderSlot(lambda: True, clock=clock)
    slot.chip_night = slot._chip_fine = True
    assert slot.fine
    assert slot.claim("a") is Making.CHIP_NIGHT
    slot.failed("a", worked=True, fine=slot.fine)
    assert not slot.fine
    assert not slot.paused
    assert slot.failures == 1
    # What fails then as well is a reason for the camera's own video.
    assert slot.claim("a") is Making.CHIP_NIGHT
    slot.failed("a", fine=slot.fine)
    assert slot.claim("a") is Making.COPY
    clock.now += encoder_slot.PAUSE_S
    assert slot.fine
    assert slot.claim("a") is Making.CHIP_NIGHT


@pytest.mark.usefixtures("fake_ffmpeg")
async def test_the_chip_can_be_there_for_the_look_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "chip.py"
    monkeypatch.setattr(ffmpeg, "CHIP_PROGRAM", program)
    program.write_text("import sys; raise SystemExit('--tone' not in sys.argv)")
    slot = EncoderSlot(lambda: True, night=False, look=True)
    assert slot.claim("a") is Making.COPY
    await slot.probe()
    assert slot.tones
    assert slot.claim("a") is Making.CHIP


async def test_the_chip_is_not_used_if_it_cannot_be_tried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = EncoderSlot(lambda: True)
    for command in (["sleep", "9"], ["/nonexistent/python"]):
        for probe in ("night_probe_command", "fine_night_probe_command"):
            monkeypatch.setattr(encoder_slot, probe, lambda _, c=command: c)
        monkeypatch.setattr(encoder_slot, "PROBE_TIMEOUT", 0.05)
        await slot.probe()
        assert not slot.chip_night


async def test_a_view_waits_for_the_chip_only_a_little(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(encoder_slot, "READY_S", 0.05)
    probe_command = "fine_night_probe_command"
    monkeypatch.setattr(encoder_slot, probe_command, lambda _: ["sleep", "9"])
    both = EncoderSlot(lambda: False, always=True)
    probe = asyncio.create_task(both.probe())
    await asyncio.sleep(0)
    await both.ready()
    assert not probe.done()
    # Nobody knows yet who would do the work, so the camera's own video it is.
    assert both.claim("a") is Making.COPY
    probe.cancel()
    await asyncio.gather(probe, return_exceptions=True)
    assert both.claim("a") is Making.CARDS


def test_prebuffer_recent_ends_with_a_complete_picture() -> None:
    def packet(kind: bytes, *, key: bool = False, start: bool = True) -> bytes:
        flags = 0x41 if start else 0x01
        head = bytes([0x47, flags, 0, 0x30, 1, 0x40 if key else 0])
        return (head + kind).ljust(188, b"\xff")

    clock = Clock()
    ring = TsPrebuffer(HIGH, 11, clock=clock)
    assert ring.recent(2) is None
    ring.feed(packet(b"I1", key=True))
    assert ring.recent(2) is None  # still arriving
    ring.feed(packet(b"P1"))
    recent = ring.recent(2)
    assert recent is not None
    assert b"I1" in recent
    assert b"P1" not in recent
    clock.now += 5
    ring.feed(packet(b"I2", key=True) + packet(b"P2"))
    clock.now += 1
    ring.feed(packet(b"P3") + packet(b"rest", start=False))
    recent = ring.recent(2)
    assert recent is not None
    assert b"I1" in recent  # I2 is younger than 2 s
    assert b"P2" in recent
    assert b"P3" not in recent
    clock.now += 2
    recent = ring.recent(2)
    assert recent is not None
    assert b"I1" not in recent
    clock.now += 60
    assert ring.recent(2) is None  # the stream hangs


def test_motion_ignores_a_lamp() -> None:
    """It lights up at once, stays for a minute and goes out (seen at night)."""
    yard = Yard(9)
    lit = yard.empty.copy()
    lit[50:75, 0:12] += 11
    random = np.random.default_rng(2)

    def flicker() -> Any:
        """A few pixels change now and then."""
        change = np.zeros(lit.shape)
        change[50:75, 0:12] = 6 * (random.random((25, 12)) < 0.03)
        return change

    for _ in range(2):
        yard.watch(63, lambda _second: lit + flicker())
        yard.watch(60, lambda _second: yard.empty)
    assert yard.seen == []
    # Somebody who comes in its light is seen.
    somebody = lit.copy()
    somebody[45:75, 5:12] = 40
    yard.watch(3, lambda second: np.roll(somebody, int(second * 5), axis=1))
    assert yard.seen == [True]


def test_motion_ends_when_a_change_of_the_scene_only_flickers() -> None:
    """Sunlight someone walked through kept it on for 40 minutes."""
    yard = Yard(100)
    sunny = yard.empty.copy()
    sunny[60:85, 40:65] += 45
    random = np.random.default_rng(3)

    def light(_second: float) -> Any:
        picture = sunny.copy()
        # Enough to never be learned as still, too little to be a person.
        picture[60:85, 40:65] -= 30 * (random.random((25, 25)) < 0.008)
        return picture

    yard.watch(3, lambda second: yard.person(int(60 - 6 * second), 20, -50))
    assert yard.seen == [True]
    yard.watch(zones.STANDING_S - 5, light)
    assert yard.seen == [True]
    yard.watch(motion.HOLD_S + 10, light)
    assert yard.seen == [True, False]
    yard.watch(120, light)
    assert yard.seen == [True, False]
    # The light is part of the scene now and hides nobody in front of it.

    def passer(second: float) -> Any:
        picture = light(second)
        picture[62:80, int(60 - 6 * second) :][:, :5] -= 60
        return picture

    yard.watch(3, passer)
    assert yard.seen == [True, False, True]
    (*_, last) = yard.detector.times()
    assert last["size"] < 250  # type: ignore[operator]


def test_motion_ignores_a_light_that_goes_out() -> None:
    """After minutes it was part of the scene, and the dark a large new spot."""
    yard = Yard(9)
    lit = yard.empty.copy()
    lit[40:80, 30:60] += 25
    for _ in range(2):
        yard.watch(7 * 60, lambda _second: lit)
        # It goes out bit by bit, which looks like something that moves.
        yard.watch(2, lambda second: np.where(40 + 20 * second > DOWN, 9, lit))
        yard.watch(60, lambda _second: yard.empty)
        yard.watch(2, lambda second: np.where(40 + 20 * second > DOWN, lit, 9))
    assert yard.seen == []


def test_motion_forgets_what_the_scene_looked_like_long_ago() -> None:
    """Somebody in black at noon looks like the yard at night."""
    yard = Yard(9)
    yard.watch(5, lambda _second: yard.empty)
    yard.empty = yard.empty + 100
    yard.watch(31 * 60, lambda _second: yard.empty)
    yard.seen.clear()
    yard.watch(3, lambda second: yard.person(int(60 - 6 * second), 20, -100))
    assert yard.seen == [True]


def test_motion_times_say_what_was_seen() -> None:
    yard = Yard(110)
    yard.watch(3, lambda second: yard.person(int(60 - 6 * second), 20, -50))
    yard.watch(motion.HOLD_S + 1, lambda _second: yard.empty)
    (time,) = yard.detector.times()
    assert time["brightness"] == 120
    assert time["y"] == 0.66
    assert time["size"] > 40  # type: ignore[operator]
    assert time["seconds"] == 23
