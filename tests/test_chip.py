"""Info cards on the Pi's video chip: ``hap/chip.py`` against a drawn kernel."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import fcntl
import io
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator, Sequence
from fractions import Fraction
from itertools import count, cycle, groupby, pairwise
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import av
import numpy as np
import pylibsrtp
import pytest

from custom_components.unifi_access_intercom.hap import chip
from custom_components.unifi_access_intercom.hap.ffmpeg import RTP_SEQ_STEP, chip_viewer
from custom_components.unifi_access_intercom.hap.live import RTCP_TYPES
from custom_components.unifi_access_intercom.hap.look import Look

from .fake_chip import FakeKernel

NOTHING = Path(os.devnull).open("rb")  # noqa: SIM115
SIZE = (96, 128)
FRAMES = 24
# Nobody listens there.
NOWHERE = ("127.0.0.1", 9)
KEY = bytes(range(30))

pytestmark = pytest.mark.usefixtures("socket_enabled")


@pytest.fixture(autouse=True)
def ways(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """End the threads of a program that failed; else its process would."""
    made = []
    cleaned = []

    class Way(chip.Way):
        def __init__(self, address: str, port: int) -> None:
            super().__init__(address, port)
            made.append(self)

    class Cleaned(chip.Cleaned):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            cleaned.append(self)

    monkeypatch.setattr(chip, "Way", Way)
    monkeypatch.setattr(chip, "Cleaned", Cleaned)
    yield
    for source in cleaned:
        source.close()
    for way in made:
        way.end()
        way.wait()


@pytest.fixture
def kernel(monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    fake = FakeKernel()
    fake.install(monkeypatch)
    monkeypatch.setattr(chip, "DRAIN_S", 0.2)
    return fake


def video(size: tuple[int, int] = SIZE, grey: int = 200, start: int = 400) -> bytes:
    """An evenly grey video as the first ffmpeg writes it, times from ``start``."""
    out = io.BytesIO()
    with av.open(out, "w", format="flv") as container:
        stream: Any = container.add_stream("libx264", rate=25)
        stream.width, stream.height = size
        stream.pix_fmt = "yuv420p"
        stream.gop_size = 12
        stream.options = {"tune": "zerolatency", "preset": "ultrafast"}
        for index in range(FRAMES):
            picture = np.full((size[1] * 3 // 2, size[0]), 128, np.uint8)
            picture[: size[1]] = grey
            # Something that moves at the right, so that no two are the same.
            noise = np.random.default_rng(index).integers(80, 120, (size[1], 16))
            picture[: size[1], -16:] = noise
            frame = av.VideoFrame.from_ndarray(picture, format="yuv420p")
            frame.time_base = Fraction(1, 1000)
            frame.pts = start + index * 40
            container.mux(stream.encode(frame))
    return out.getvalue()


def bitmap(
    colour: tuple[int, ...] = (0, 0, 0, 255), at: tuple[int, int] = (16, 64)
) -> chip.Bitmap:
    rgba = np.zeros((32, 48, 4), np.uint8)
    rgba[:] = colour
    rgba[0, 0] = 0  # a round corner
    return chip.Bitmap(*at, 48, 32, rgba.tobytes())


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kernel: FakeKernel
) -> Iterator[Any]:
    """Run the program between two processes that read and write files."""
    ends: list[int] = []

    def run_(
        flv: bytes, message: bytes = b"", *more: str, stdin: bool = False
    ) -> tuple[int, bytes]:
        (tmp_path / "in.flv").write_bytes(flv)
        copy = "import shutil, sys; shutil.copyfileobj({}, {})"
        camera = f"open({str(tmp_path / 'in.flv')!r}, 'rb')"
        if stdin:
            camera = "sys.stdin.buffer"
        source = copy.format(camera, "sys.stdout.buffer")
        target = copy.format(
            "sys.stdin.buffer", f"open({str(tmp_path / 'out')!r}, 'wb')"
        )
        python = (sys.executable, "-I", "-c")
        height = int(more[more.index("--heights") + 1]) if "--heights" in more else 128
        join = chip.Join(1, height, 6000, *NOWHERE, [*python, target], [])
        watches = chip.join_message(join)
        cards, feed = os.pipe()
        ends.append(feed)
        if message:
            watches += chip.for_level(height, message)
        threading.Thread(target=os.write, args=(feed, watches)).start()
        with os.fdopen(cards, "rb") as told:
            monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": told}))
            code = chip.main(
                [
                    *("--fps", "30", "--heights", str(height), *more),
                    *("--", *python, source),
                ]
            )
        out = tmp_path / "out"
        return code, out.read_bytes() if out.exists() else b""

    yield run_
    for end in ends:
        os.close(end)


def frames(flv: bytes) -> list[tuple[int, Any]]:
    with av.open(io.BytesIO(flv), "r", format="flv") as container:
        return [
            (round(frame.time * 1000), frame.to_ndarray(format="yuv420p"))
            for frame in container.decode(video=0)
        ]


# ---------------------------------------------------------------- program ---


def test_cards_get_into_the_video(run: Any, kernel: FakeKernel) -> None:
    code, out = run(video(), chip.cards_message([bitmap()]))
    assert code == 0
    pictures = frames(out)
    # Every picture comes through, at its own time from the first one on.
    assert [ms for ms, _ in pictures] == [i * 40 for i in range(FRAMES)]
    last = pictures[-1][1]
    assert abs(int(last[20, 40]) - 200) < 4
    assert abs(int(last[80, 40]) - 16) < 4
    assert kernel.encoder.rate == 30
    assert kernel.encoder.controls == {
        chip.BITRATE: 6_000_000,
        chip.PROFILE: chip.HIGH,
        chip.LEVEL: chip.LEVEL_4,
        chip.KEY_PERIOD: 60,
        chip.REPEAT_HEADERS: 1,
    }


def test_a_keyframe_on_request(kernel: FakeKernel) -> None:
    relay = making()
    level = relay._levels[128]
    level.told(chip.Refresh())  # nothing is made yet
    relay._decode(pictures_of(video())[0])
    step(relay, kernel)
    level.told(chip.Refresh())  # the first picture is one anyway
    assert chip.FORCE_KEYFRAME not in kernel.encoder.controls
    while not step(relay, kernel)[128]:
        pass
    level.told(chip.Refresh())
    assert kernel.encoder.controls[chip.FORCE_KEYFRAME] == 1
    kernel.broken = chip.SET_CONTROL  # a driver that does not know it
    level.told(chip.Refresh())


def test_lines_are_as_long_as_the_encoder_wants(run: Any) -> None:
    """The decoder needs steps of 32 bytes, the encoder of 64."""
    code, out = run(video((90, 128)))
    assert code == 0
    last = frames(out)[-1][1]
    assert last.shape == (192, 90)
    assert np.abs(last[:128, :64].astype(int) - 200).max() < 4


@pytest.mark.parametrize(
    ("broken", "flv", "reason"),
    [
        (chip.SET_FORMAT, video(), "OSError"),
        (chip.EXPORT_BUFFER, video(), "OSError"),
        (None, b"no video at all, sorry", "ValueError: ffmpeg sent no FLV"),
        (None, video((96, 120)), "ChipError: the video chip cannot pass on"),
    ],
)
def test_failures_end_the_program(
    run: Any,
    kernel: FakeKernel,
    capfd: pytest.CaptureFixture[str],
    broken: int | None,
    flv: bytes,
    reason: str,
) -> None:
    kernel.broken = broken
    assert run(flv)[0] == 1
    assert reason in capfd.readouterr().err


@pytest.mark.parametrize("width", [96, 64])
def test_finished_pictures_only_get_cards(
    run: Any, kernel: FakeKernel, width: int
) -> None:
    """The night picture: ffmpeg filters it, so nothing has to be decoded."""
    height = 128
    grey = bytes([90]) * (width * height) + bytes([128]) * (width * height // 2)
    message = chip.cards_message([bitmap(at=(0, 64))])
    size = f"{width}x{height}"
    code, out = run(grey * FRAMES, message, "--raw", size, "--heights", "128")
    assert code == 0
    pictures = frames(out)
    # Nobody says when they were taken, only that they are 30 a second.
    assert [ms for ms, _ in pictures] == [i * 1000 // 30 for i in range(FRAMES)]
    last = pictures[-1][1]
    assert last.shape == (height * 3 // 2, width)
    assert abs(int(last[20, width - 1]) - 90) < 4
    assert abs(int(last[80, 20]) - 16) < 4
    assert "decoder" not in kernel.opened


def test_the_night_picture_starts_with_the_video_buffer(
    run: Any, capfd: pytest.CaptureFixture[str]
) -> None:
    """ffmpeg reads the buffer by itself."""
    source, target = os.pipe()
    size = 96, 128
    grey = bytes([90]) * (size[0] * size[1]) + bytes([128]) * (size[0] * size[1] // 2)
    os.write(target, grey * 3)
    os.close(target)
    code, out = run(b"", b"", "--raw", "96x128", "--start", str(source), stdin=True)
    assert code == 0
    assert len(frames(out)) == 3
    told = [each["news"] for each in news(capfd)]
    # The first picture is an old one.
    assert told == ["first", "live"]


def test_the_time_goes_on_where_night_pictures_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    reader = chip.RawReader(4, 4, 10)
    times = []
    for gap in (0, 2.05, 0.1, 0.01, 0.19, 0.1, 1.0):
        now += gap
        times += [coded.ms for coded in reader.feed(24)]
    assert times == [0, 2000, 2100, 2200, 2300, 2400, 3400]


def test_pictures_are_left_out_if_the_chip_does_not_keep_up(
    kernel: FakeKernel,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    source = chip.Filtered(chip.Shape(96, 128, 128))
    relay = making((128, 64), source=source)
    relay._levels[64].audience.always = True
    relay._arrange()
    large, small = (level.encoder for level in relay._levels.values())
    assert large
    assert small
    kernel.opened["encoder"][1].stuck = True
    pictures = 4 * chip.TONED_BUFFERS

    def feed() -> None:
        reader = chip.RawReader(96, 128, 15)
        for _ in range(pictures):
            for coded in reader.feed(len(reader.room)):
                relay._decode(coded)
                step(relay, kernel)
                step(relay, kernel)

    feed()
    # One that does not keep up costs the other one nothing.
    assert (large.taken, large.left_out, source.left_out) == (pictures, 0, 0)
    assert (small.taken, small.left_out) == (4, pictures - 4)
    assert small.inside == relay._waiting() == chip.MOST_INSIDE
    # One that does not come back is given up.
    monkeypatch.setattr(chip, "STALL_S", 0.05)
    time.sleep(0.1)
    relay._levels[64].audience.always = False
    relay._levels[64].audience._viewers[7] = MagicMock()
    step(relay, kernel)
    (told,) = news(capfd)
    assert (told["gone"], told["room"]) == (7, False)
    assert relay._encoders() == [large]
    monkeypatch.undo()
    kernel.install(monkeypatch)
    # A picture processor that does not: as many as there is memory for.
    monkeypatch.setattr(kernel, "tone", lambda _processor: None)
    feed()
    assert source.left_out == pictures - source.count


def tone(**values: int) -> str:
    text = Look(**values).tone_for_chip()
    assert text
    return text


def test_the_picture_gets_its_tone_before_the_cards(run: Any) -> None:
    look = Look(brightness=40, shadows=20, saturation=30)
    code, out = run(
        video(grey=80), chip.cards_message([bitmap()]), "--tone", tone(**look.as_dict())
    )
    assert code == 0
    shown = frames(out)
    assert [ms for ms, _ in shown] == [index * 40 for index in range(FRAMES)]
    last = shown[-1][1].astype(int)
    assert abs(last[:60, :72] - (16 + 219 * look.tone(64 / 219))).max() < 4
    # Grey stays grey, and a black card black.
    assert abs(last[128:] - 128).max() < 3
    assert abs(last[70:90, 20:60] - 16).max() < 4


def test_the_chip_balances_white(run: Any) -> None:
    look = Look(warmth=100)
    code, out = run(video(grey=126), b"", "--tone", tone(warmth=100))
    assert code == 0
    last = frames(out)[-1][1].astype(int)
    colours = last[128:]
    half = (126 - 16) / 219
    for plane, move in zip((colours[:32], colours[32:]), look.cast, strict=False):
        # Without what moves at the right.
        even = plane.reshape(-1, 48)[:, :36]
        assert abs(even - (128 + move * half)).max() < 4


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"broken": chip.SET_LONG_CONTROLS}, "OSError"),
        ({"odd": 16}, "ChipError: the picture processor does not take"),
    ],
)
def test_a_tone_that_cannot_be_had_is_a_failure(
    run: Any,
    kernel: FakeKernel,
    capfd: pytest.CaptureFixture[str],
    change: dict[str, int],
    reason: str,
) -> None:
    for name, value in change.items():
        setattr(kernel, name, value)
    assert run(video(), b"", "--tone", tone(brightness=20))[0] == 1
    assert reason in capfd.readouterr().err


def test_no_video_is_a_failure(run: Any, capfd: pytest.CaptureFixture[str]) -> None:
    assert run(b"")[0] == chip.NO_CAMERA
    assert "no video came" in capfd.readouterr().err


def test_a_silent_chip_ends_the_program(
    run: Any,
    kernel: FakeKernel,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel.silent = True
    assert run(video())[0] == 1
    assert "no video came out" in capfd.readouterr().err
    kernel.opened.clear()
    monkeypatch.setattr(chip, "STALL_S", 0.1)
    assert run(video())[0] == 1
    assert "does not answer" in capfd.readouterr().err


def test_an_encoder_or_a_picture_processor_that_is_silent(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel.silent = True
    monkeypatch.setattr(chip, "STALL_S", 0)
    relay = making(source=chip.Filtered(chip.Shape(96, 128, 128)))
    for coded in chip.RawReader(96, 128, 15).feed(96 * 128 * 3 // 2):
        relay._decode(coded)
    work(relay, kernel)
    with pytest.raises(chip.ChipError, match="does not answer"):
        work(relay, kernel)
    monkeypatch.setattr(kernel, "tone", lambda _processor: None)
    (toner,) = relay._toners.values()
    toner.put(chip.Picture(0, 40))
    with pytest.raises(chip.ChipError, match="picture processor does not answer"):
        toner.close(0)


def test_a_size_ends_only_after_what_is_inside(kernel: FakeKernel) -> None:
    relay = making((128, 64), source=chip.Filtered(chip.Shape(96, 128, 128)))
    (toner,) = relay._toners.values()
    toner.put(chip.Picture(3, 40))
    relay._levels[128].stop()
    toner.close(0)
    # Nobody needs a picture now, so it comes back at once.
    toner.put(chip.Picture(4, 80))
    assert toner.used() == [3, 4]


@pytest.mark.parametrize(
    "error", [chip.ChipError("it hangs"), OSError("a fault"), TypeError("a fault")]
)
def test_the_reason_for_an_end_is_the_last_that_is_said(
    run: Any,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    cameras = []
    start = chip._start_camera

    def starting(*args: Any) -> Any:
        cameras.append(start(*args))
        return cameras[-1]

    def fails(_relay: chip.Relay) -> None:
        raise error

    monkeypatch.setattr(chip, "_start_camera", starting)
    monkeypatch.setattr(chip.Relay, "run", fails)
    if isinstance(error, TypeError):
        with pytest.raises(TypeError):
            run(video())
    else:
        assert run(video())[0] == 1
        said = capfd.readouterr().err
        if isinstance(error, OSError):
            assert said.startswith("OSError: a fault (fails, line ")
        else:
            assert said == "ChipError: it hangs\n"
    ((camera, _),) = cameras
    assert camera.returncode is not None


def test_only_one_of_these_programs_runs(
    run: Any,
    kernel: FakeKernel,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel.locked = True
    monkeypatch.setattr(chip, "LOCK_S", 0.1)
    assert run(video())[0] == 1
    assert "already makes another video" in capfd.readouterr().err
    assert not kernel.opened
    # The one before it is just ending.
    monkeypatch.setattr(chip, "LOCK_S", 10)
    threading.Timer(0.2, lambda: setattr(kernel, "locked", False)).start()
    assert run(video())[0] == 0


def test_the_chip_is_left_alone_if_it_has_no_memory_left(
    run: Any, kernel: FakeKernel, capfd: pytest.CaptureFixture[str]
) -> None:
    kernel.free = b"reloc=9M\n"
    assert run(video())[0] == 1
    assert "has only 9 MB left, of 24 needed" in capfd.readouterr().err
    assert not kernel.opened
    # An answer that says nothing is no reason to show nothing.
    kernel.free = b"error=1"
    assert chip.free_mb() is None
    kernel.free = b""
    assert chip.free_mb() is None


def test_a_pause_of_the_camera_is_no_failure(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chip, "STALL_S", 0.1)
    flv = video()
    camera_out, camera_in = os.pipe()

    def camera() -> None:
        os.write(camera_in, flv[: len(flv) // 2])
        time.sleep(0.5)
        os.write(camera_in, flv[len(flv) // 2 :])
        os.close(camera_in)

    feeder = threading.Thread(target=camera)
    feeder.start()
    with os.fdopen(camera_out, "rb") as source:
        relay = making(camera=source)
        # The chip keeps one picture until it gets the next.
        monkeypatch.setattr(
            chip.Encoder, "inside", property(lambda self: self.taken - self._made + 1)
        )
        shown = MagicMock()
        monkeypatch.setattr(relay._levels[128].audience, "show", shown)
        relay.run()
    feeder.join()
    assert shown.call_count == FRAMES


def test_without_a_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "video10").mkdir()
    (tmp_path / "video10" / "name").write_text("a webcam\n")
    assert chip.find_devices(chip.DECODER, tmp_path) == []
    for number in (11, 9, 100):
        (tmp_path / f"video{number}").mkdir()
        (tmp_path / f"video{number}" / "name").write_text(f"{chip.ENCODER}\n")
    assert chip.find_devices(chip.ENCODER, tmp_path) == [
        "/dev/video9",
        "/dev/video11",
        "/dev/video100",
    ]
    assert not chip.present()
    monkeypatch.setattr(chip, "find_devices", lambda _name: [])
    assert chip.main(["--fps", "30", "--heights", "128", "--", "a"]) == 1
    assert "no video chip" in capfd.readouterr().err


# --------------------------------------------------------------- audience ---


WRITE = """
import sys
with open(sys.argv[1], "wb") as out:
    while block := sys.stdin.buffer.read1():
        out.write(block)
        out.flush()
"""


def watcher(number: int, *targets: Path) -> chip.Join:
    """Somebody who writes down what they get."""
    video_, *sound = [
        [sys.executable, "-I", "-c", WRITE, str(target)] for target in targets
    ]
    return chip.Join(number, 128, 6000, *NOWHERE, video_, sound[0] if sound else [])


def coded_pictures(flv: bytes) -> list[chip.Coded]:
    return [c._replace(data=bytes(c.data)) for c in pictures_of(flv)]


def news(capfd: pytest.CaptureFixture[str]) -> list[Any]:
    lines = capfd.readouterr().err.splitlines()
    return [json.loads(line.removeprefix(chip.PACE)) for line in lines]


def test_one_video_for_everybody(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    audience = chip.Audience()
    names = ("first", "sound", "second", "other")
    first, sound, second, other = (tmp_path / name for name in names)
    audience.hear(b"nobody")
    audience.join(watcher(1, first, sound))
    pictures = coded_pictures(video())
    keys = [index for index, coded in enumerate(pictures) if coded.key]
    assert keys == [0, 12]
    audience.show(pictures[0], pictures[0].ms, live=False)
    audience.hear(b"ab")
    audience.show(pictures[1], pictures[1].ms, live=True)
    audience.join(watcher(2, second, other))
    for coded in pictures[2:14]:
        audience.show(coded, coded.ms, live=True)
    audience.hear(b"cd")
    audience.end()
    assert sound.read_bytes() == b"abcd"
    assert other.read_bytes() == b"cd"
    # Who comes later starts with the next keyframe, and at 0 like everyone.
    assert [ms for ms, _ in frames(first.read_bytes())] == [i * 40 for i in range(14)]
    assert [ms for ms, _ in frames(second.read_bytes())] == [0, 40]
    assert news(capfd) == [
        {"news": "first", "to": 1},
        {"news": "live", "to": 1},
        {"news": "first", "to": 2},
        {"news": "live", "to": 2},
    ]


def test_who_leaves_or_fails_costs_nobody_else_the_video(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    audience = chip.Audience()
    pictures = coded_pictures(video())
    audience.join(chip.Join(1, 128, 1, *NOWHERE, ["/nonexistent/ffmpeg"], []))
    audience.join(watcher(2, tmp_path / "leaves"))
    audience.join(watcher(3, tmp_path / "stays"))
    # These two take nothing: the one is stuck, the other ends at once.
    sleeps = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    audience.join(chip.Join(4, 128, 1, *NOWHERE, sleeps, []))
    ends = [sys.executable, "-I", "-c", ""]
    audience.join(chip.Join(5, 128, 1, *NOWHERE, sleeps, ends))
    programs = [p for v in audience._viewers.values() for p in v._programs]
    programs[-1].wait()
    audience.hear(b"sound")
    audience.show(pictures[0], pictures[0].ms, live=True)
    audience.leave(2)
    audience.leave(2)
    with contextlib.suppress(BlockingIOError):
        while True:
            os.write(audience._viewers[4]._pipes[0].fileno(), bytes(1 << 16))
    for coded in pictures[1:]:
        audience.show(coded, coded.ms, live=True)
    assert list(audience._viewers) == [3]
    audience.end()
    for program in programs:
        program.wait()
    assert len(frames((tmp_path / "stays").read_bytes())) == FRAMES
    gone = {told["gone"]: told["why"] for told in news(capfd) if "gone" in told}
    assert gone[1].startswith("FileNotFoundError")
    assert gone[4].startswith("BlockingIOError")
    assert gone[5].startswith("BrokenPipeError")
    assert 2 not in gone


# ------------------------------------------------------------------- way ---


@pytest.fixture
def controller() -> Iterator[socket.socket]:
    """Hears the packets of a view."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(5)
        yield sock


def test_the_packets_of_a_keyframe_do_not_come_all_at_once(
    controller: socket.socket,
) -> None:
    way = chip.Way(*controller.getsockname())
    packets = [bytes([number]) * 1300 for number in range(100)]
    came = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as ffmpeg:
        for packet in packets:
            ffmpeg.sendto(packet, ("127.0.0.1", way.port))
        for packet in packets:
            assert controller.recv(2048) == packet
            came.append(time.monotonic())
        # All in less than the time of a picture, but none of them in a rush.
        assert came[-1] - came[0] > chip.SPREAD_S / 2
        # What is small does not wait.
        for packet in packets[:3]:
            ffmpeg.sendto(packet, ("127.0.0.1", way.port))
        came = [time.monotonic() for _ in range(3) if controller.recv(2048)]
        assert came[-1] - came[0] < chip.SPREAD_S / 2
        for packet in packets[:50]:
            ffmpeg.sendto(packet, ("127.0.0.1", way.port))
    # Who ends it still gets what is on its way.
    way.end()
    way.wait()
    assert [controller.recv(2048) for _ in range(50)] == packets[:50]
    way.end()


def test_a_sender_that_had_to_wait_does_not_hurry(
    controller: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a busy Pi it gets its turn late. The rest in one go would be a rush."""
    slow = MagicMock(sleep=lambda _seconds: time.sleep(0.01))
    monkeypatch.setattr(chip, "time", slow)
    way = chip.Way(*controller.getsockname())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as ffmpeg:
        for _ in range(100):
            ffmpeg.sendto(b"packet", ("127.0.0.1", way.port))
    began = time.monotonic()
    for _ in range(100):
        controller.recv(2048)
    # Not more than 12 at a time.
    assert time.monotonic() - began > 7 * 0.01


def test_a_controller_that_is_gone_does_not_end_the_way() -> None:
    # Port 0 is refused by the system.
    way = chip.Way("127.0.0.1", 0)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as ffmpeg:
        for _ in range(3):
            ffmpeg.sendto(b"packet", ("127.0.0.1", way.port))
            time.sleep(0.01)
    assert way._thread.is_alive()
    way.end()
    way.wait()


def unpacked(packets: Sequence[bytes]) -> bytes:
    """Return the H.264 that came in these RTP packets (RFC 6184)."""
    out = bytearray()
    for packet in packets:
        data = packet[12:]
        kind = data[0] & 0x1F
        if kind == 24:  # several small ones
            at = 1
            while at < len(data):
                size = int.from_bytes(data[at : at + 2])
                out += chip.START_CODE + data[at + 2 : at + 2 + size]
                at += 2 + size
        elif kind == 28:  # a part of a large one
            if data[1] & 0x80:
                out += chip.START_CODE + bytes((data[0] & 0xE0 | data[1] & 0x1F,))
            out += data[2:]
        else:
            out += chip.START_CODE + data
    return bytes(out)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_a_controller_gets_every_packet(
    controller: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    real = shutil.which("ffmpeg")
    assert real is not None
    config = {
        "address": "127.0.0.1",
        "v_port": controller.getsockname()[1],
        "a_port": 9,
        "v_srtp_key": base64.b64encode(KEY).decode(),
        "a_srtp_key": base64.b64encode(KEY).decode(),
        "v_ssrc": 5,
    }
    address, port, video_, _ = chip_viewer(config, restarts=1, ffmpeg=real)
    viewer = chip.Viewer(chip.Join(1, 128, 6000, address, port, video_, []))
    for coded in coded_pictures(video()):
        viewer.show(coded, coded.ms, live=True)
    # The rest is smaller, and its times are its own.
    viewer.move()
    for coded in coded_pictures(video((48, 64), start=7000)):
        taken = coded.ms - 7000 + 400 + FRAMES * 40
        viewer.show(coded, taken, live=True)
    viewer.end()
    viewer.wait()
    controller.setblocking(False)
    srtp = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND)
    )
    packets = []
    with contextlib.suppress(BlockingIOError):
        while data := controller.recv(2048):
            if data[1] in RTCP_TYPES:
                continue
            packets.append(srtp.unprotect(data))
    numbers = [int.from_bytes(packet[2:4]) for packet in packets]
    assert numbers == list(range(RTP_SEQ_STEP, RTP_SEQ_STEP + len(numbers)))
    # The last packet of each picture is marked, and says when it is shown.
    times = [int.from_bytes(each[4:8]) for each in packets if each[1] >> 7]
    assert {(b - a) % (1 << 32) for a, b in pairwise(times)} == {40 * 90}
    decoder: Any = av.CodecContext.create("h264", "r")
    stream = decoder.parse(unpacked(packets)) + decoder.parse(b"") + [None]
    shown = [frame for each in stream for frame in decoder.decode(each)]
    assert [each.height for each in shown] == [128] * FRAMES + [64] * FRAMES


def written(name: Path, count: int = 12) -> None:
    """Wait until somebody has everything: who leaves is stopped at once."""
    for _ in range(200):
        with contextlib.suppress(av.FFmpegError):
            if len(frames(name.read_bytes())) >= count:
                return
        time.sleep(0.05)


class Program:
    """The program with a pipe for messages, one step after the other."""

    def __init__(self, kernel: FakeKernel, *heights: int) -> None:
        said, self.says = os.pipe()
        self.source = os.fdopen(said, "rb", 0)
        self.kernel = kernel
        self.messages = chip.Messages(self.source)
        self.relay = making(heights, messages=self.messages, always=False)
        self.coded = pictures_of(video())

    def tell(self, *what: bytes) -> None:
        os.write(self.says, b"".join(what))
        while self.messages._data or not self.relay._told():
            pass

    def feed(self, first: int, last: int) -> None:
        for picture in self.coded[first:last]:
            self.relay._decode(picture)
            for _ in range(3):
                work(self.relay, self.kernel)
                self.relay._send(float("inf"))

    def end(self) -> None:
        for level in self.relay._levels.values():
            level.audience.end()
        os.close(self.says)
        self.source.close()


def test_somebody_who_goes_before_the_first_picture(
    kernel: FakeKernel, tmp_path: Path
) -> None:
    program = Program(kernel, 128)
    program.tell(chip.join_message(watcher(9, tmp_path / "out")))
    program.tell(chip.leave_message(9))
    program.feed(0, 3)
    assert "encoder" not in kernel.opened
    program.end()


def test_every_size_is_made_while_somebody_watches(
    kernel: FakeKernel, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """One decoder for all: the chip has no memory for a second one."""
    program = Program(kernel, 128, 64, 32)
    names = [tmp_path / name for name in ("one", "two", "small", "middle")]
    one, two, small, middle = (watcher(i + 1, n) for i, n in enumerate(names))
    small, middle = small._replace(height=32, kbps=500), middle._replace(height=64)
    program.tell(chip.join_message(one))
    program.feed(0, 6)
    program.tell(
        chip.for_level(128, chip.dial_message(64, 0, _turns())),
        chip.for_level(128, chip.cards_message([bitmap()])),
        chip.join_message(two),
        chip.for_level(32, chip.cards_message([bitmap(at=(0, 0))])),
        chip.join_message(small),
        chip.for_level(32, chip.bitrate_message(700)),
    )
    program.feed(6, 12)
    written(names[0])
    program.tell(chip.join_message(middle), chip.leave_message(1))
    program.feed(12, 18)
    written(names[1])
    encoders = kernel.opened["encoder"]
    rates = [each.controls[chip.BITRATE] for each in encoders]
    assert rates == [6_000_000, 700_000, 6_000_000]
    # The last one who watches a size takes it along.
    program.tell(chip.leave_message(2), chip.leave_message(3))
    gone = [each.fd not in kernel.devices for each in encoders]
    assert gone == [True, True, False]
    program.feed(18, 22)
    program.tell(chip.join_message(small._replace(number=5)))
    program.feed(22, 24)
    program.end()
    assert len(kernel.opened["decoder"]) == 1
    shown = [frames(name.read_bytes()) for name in names]
    assert [len(each) for each in shown[:2]] == [12, 12]
    assert {p.shape for _, p in shown[2]} == {(48, 24)}
    assert {p.shape for _, p in shown[3]} == {(96, 48)}
    assert len(shown[3]) == 12
    # Each size has its own cards.
    assert int(shown[0][-1][1][80, 40]) < 20
    assert int(shown[3][-1][1][40, 20]) > 190
    assert not [line for line in news(capfd) if "gone" in line]


def sizes(name: Path) -> list[tuple[int, int]]:
    """When somebody got which size: times and heights."""
    return [(ms, planes.shape[0] * 2 // 3) for ms, planes in frames(name.read_bytes())]


def test_somebody_gets_another_size_without_a_gap(
    kernel: FakeKernel, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    program = Program(kernel, 128, 64)
    names = [tmp_path / name for name in ("weak", "strong")]
    weak, strong = (watcher(i + 1, n) for i, n in enumerate(names))
    program.tell(chip.join_message(weak), chip.join_message(strong))
    program.feed(0, 6)
    program.tell(chip.move_message(chip.Move(1, 64, 540)))
    program.feed(6, 12)
    large, small = kernel.opened["encoder"]
    assert small.controls[chip.BITRATE] == 540_000
    assert large.fd in kernel.devices
    program.tell(chip.move_message(chip.Move(1, 128, 5000)))
    program.feed(12, 16)
    assert small.fd not in kernel.devices
    assert large.controls[chip.BITRATE] == 5_000_000
    # The last one of a size takes it along.
    program.tell(chip.leave_message(2), chip.move_message(chip.Move(1, 64, 540)))
    program.feed(16, 24)
    assert large.fd not in kernel.devices
    program.end()
    got = sizes(names[0])
    times = [ms for ms, _ in got]
    # The first one of a new size may show the same as the last of the old one.
    assert times[-1] == (FRAMES - 1) * 40
    assert {b - a for a, b in pairwise(times)} <= {40, 1, 39}
    changes = [height for height, _ in groupby(height for _, height in got)]
    assert changes == [128, 64, 128, 64]
    # Nobody else notices.
    others = sizes(names[1])
    assert others == [(i * 40, 128) for i in range(len(others))]
    assert len(others) >= 15
    assert not [line for line in news(capfd) if "gone" in line]


def test_who_waits_for_another_size_may_change_their_mind(
    kernel: FakeKernel, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    program = Program(kernel, 128, 64)
    stays, leaves = tmp_path / "stays", tmp_path / "leaves"
    program.tell(chip.join_message(watcher(1, stays)))
    program.tell(chip.join_message(watcher(2, leaves)))
    program.feed(0, 4)
    to_small = [chip.move_message(chip.Move(number, 64, 540)) for number in (1, 2)]
    back = chip.move_message(chip.Move(1, 128, 3000))
    program.tell(*to_small, back, chip.leave_message(2))
    # Nobody has that number.
    program.tell(chip.move_message(chip.Move(9, 64, 540)))
    assert len(kernel.opened["encoder"]) == 1
    assert kernel.opened["encoder"][0].controls[chip.BITRATE] == 3_000_000
    program.feed(4, 24)
    written(stays, FRAMES)
    # The chip has no room for the other size.
    kernel.odd = 16
    program.tell(to_small[0])
    program.end()
    assert sizes(stays) == [(i * 40, 128) for i in range(FRAMES)]
    (told,) = [line for line in news(capfd) if "gone" in line]
    assert (told["gone"], told["room"]) == (1, False)


def test_the_second_size_of_a_picture_processor_goes_on_without_the_first(
    kernel: FakeKernel,
) -> None:
    relay = making((128, 64, 32), always=False)
    coded = cycle(pictures_of(video()))
    times = count(400, 40)

    def play(*heights: int) -> dict[int, int]:
        """Return how many pictures of each size came."""
        for level in relay._levels.values():
            level.audience.always = level.height in heights
        relay._arrange()
        came: Counter[int] = Counter()
        for _ in range(12):
            relay._decode(next(coded)._replace(ms=next(times)))
            for _ in range(4):
                came.update({h: len(all_) for h, all_ in step(relay, kernel).items()})
        return dict(+came)

    # More than there is memory for, so it comes back all the time.
    assert play(32) == {32: 12}
    assert play(64, 32) == {64: 12, 32: 12}
    assert play(32) == {32: 12}
    assert play(128, 32) == {128: 12, 32: 12}
    assert play(128, 64, 32) == {128: 12, 64: 12, 32: 12}
    assert play(128, 64) == {128: 12, 64: 12}
    assert play(32) == {32: 12}
    # Nothing is made that nobody needs any more.
    made = [each for each in kernel.processors["1"] if each.on]
    assert [each.name for each in made] == ["in", "out0", "out1"]
    assert play(128) == {128: 12}
    made = [each for each in kernel.processors["1"] if each.on]
    assert [each.name for each in made] == ["in"]


def test_a_size_there_is_no_room_for_costs_nobody_else_the_video(
    kernel: FakeKernel, capfd: pytest.CaptureFixture[str]
) -> None:
    relay = making((128, 64))
    coded = pictures_of(video())
    relay._decode(coded[0])
    step(relay, kernel)
    kernel.odd = 16
    relay._levels[64].audience._viewers[7] = MagicMock()
    relay._arrange()
    (told,) = news(capfd)
    assert (told["gone"], told["room"]) == (7, False)
    assert "does not take" in told["why"]
    # The picture processor goes on as well, once it is wanted again.
    kernel.odd = 0
    relay._levels[64].audience._viewers[8] = MagicMock()
    relay._arrange()
    kernel.broken = chip.SET_RATE
    relay._levels[64].audience._viewers.clear()
    relay._arrange()
    relay._levels[64].audience._viewers[9] = MagicMock()
    relay._arrange()
    kernel.broken = None
    assert [line["gone"] for line in news(capfd)] == [9]
    relay._decode(coded[1])
    came = [step(relay, kernel) for _ in range(4)]
    assert [ms for each in came for ms in each[128]] == [400, 440]


MB = {128: 21, 64: 15, 32: 5}


@pytest.fixture
def tight(monkeypatch: pytest.MonkeyPatch) -> Callable[[chip.Relay], None]:
    """Give the chip as little memory as a Pi 4 has next to the decoder."""

    def on(relay: chip.Relay) -> None:
        monkeypatch.setattr(chip, "GIVE_BACK_S", 0)
        monkeypatch.setattr(chip, "_encoder_mb", lambda shape: MB[shape.height])
        monkeypatch.setattr(chip, "free_mb", lambda: 35 - sum(on_chip(relay).values()))

    return on


def on_chip(relay: chip.Relay) -> dict[int, int]:
    levels = [each for each in relay._levels.values() if each.encoder]
    return {
        each.height: MB[each.height]
        for each in levels
        if each.encoder and not each.encoder.soft
    }


def test_the_processor_makes_what_the_chip_has_no_room_for(
    kernel: FakeKernel,
    tight: Callable[[chip.Relay], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    relay = making((128, 64, 32), always=False)
    tight(relay)
    coded = cycle(pictures_of(video()))
    times = count(400, 60)  # so far apart that the processor takes them all
    shown: list[chip.Coded] = []

    def play(*heights: int, pictures: int = 3) -> None:
        for level in relay._levels.values():
            level.audience.always = level.height in heights
        relay._arrange()
        for _ in range(pictures):
            relay._decode(next(coded)._replace(ms=next(times)))
            end = time.monotonic() + 5
            while time.monotonic() < end:
                ready = {fd: d.ready() for fd, d in kernel.devices.items()}
                soft = [e for e in relay._encoders() if isinstance(e, chip.SoftEncoder)]
                relay._work(ready | {e._bell: 1 for e in soft if e._coded})
                shown.extend(c for *_, c in relay._levels[64].held)
                left = [e.inside for e in relay._encoders()]
                made = [each for each in relay._levels.values() if each.encoder]
                if all(each.held for each in made) and not any(left):
                    break
            for level in relay._levels.values():
                level.held.clear()

    play(64)
    assert on_chip(relay) == {64: 15}
    # The full size needs its place: the processor could not make that one.
    play(64, 128)
    assert on_chip(relay) == {128: 21}
    play(64, 128, 32)
    assert on_chip(relay) == {128: 21, 32: 5}
    relay._levels[64].told(chip.Refresh())
    relay._levels[64].told(chip.Bitrate(700))
    play(64, 128, 32, pictures=1)
    # Once the memory is free again, the chip does it all.
    play(64, 32)
    assert on_chip(relay) == {64: 15, 32: 5}
    relay._levels[64].stop()
    assert not [line for line in news(capfd) if "gone" in line]
    # One video, with a keyframe at each change and at the request.
    assert [c.key for c in shown].count(True) >= 4
    writer = chip.FlvWriter()
    flv = b"".join(
        bytes(part)
        for ms, each in enumerate(shown)
        for part in writer.wrap(each._replace(ms=ms * 40))
    )
    pictures = [picture for _, picture in frames(flv)]
    assert len(pictures) == len(shown) >= 12
    assert {each.shape for each in pictures} == {(96, 48)}
    assert all(190 < each[32, 24] < 210 for each in pictures)


def test_news_of_what_was_closed_is_not_taken_for_that_of_something_new(
    kernel: FakeKernel, tight: Callable[[chip.Relay], None]
) -> None:
    relay = making((128, 64, 32))
    tight(relay)
    coded = pictures_of(video())
    relay._levels[32].audience.always = True
    relay._decode(coded[0])
    step(relay, kernel)
    assert on_chip(relay) == {128: 21, 32: 5}
    # In one round everything has news, and somebody comes who wants 64. So the
    # processor takes over, and its parts get numbers that were just in use.
    relay._ready = dict.fromkeys(range(max(kernel.devices) + 50), select.POLLIN)
    relay._levels[32].audience.always = False
    relay._arrange()
    relay._levels[32].audience.always = relay._levels[64].audience.always = True
    relay._arrange()
    relay._work(relay._ready)
    (soft,) = [each for each in relay._encoders() if each.soft]
    soft.close()


def test_the_processor_only_gets_small_pictures(
    kernel: FakeKernel,
    tight: Callable[[chip.Relay], None],
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chip, "SOFT_PIXELS", 24 * 32)
    monkeypatch.setitem(MB, 64, 9)
    monkeypatch.setattr(chip.SoftEncoder, "_run", lambda _self: None)
    relay = making((128, 64, 32))
    tight(relay)
    wanted = {height: level.audience for height, level in relay._levels.items()}
    coded = pictures_of(video())
    relay._decode(coded[0])
    step(relay, kernel)
    wanted[32].always = True
    relay._arrange()
    assert on_chip(relay) == {128: 21, 32: 5}
    # Both large ones fit into the chip once the small one makes room.
    wanted[64].always = True
    relay._arrange()
    assert on_chip(relay) == {128: 21, 64: 9}
    small = relay._levels[32].encoder
    assert small
    assert small.soft
    # If they do not, that quality has to wait.
    wanted[64].always = False
    relay._arrange()
    monkeypatch.setitem(MB, 64, 15)
    wanted[64]._viewers[7] = MagicMock()
    relay._arrange()
    (told,) = news(capfd)
    assert (told["gone"], told["room"]) == (7, False)
    assert "has only" in told["why"]
    assert relay._levels[64].encoder is None


def test_a_processor_that_cannot_encode_costs_only_its_size(
    kernel: FakeKernel,
    tight: Callable[[chip.Relay], None],
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relay = making((128, 64))
    tight(relay)
    coded = pictures_of(video())
    relay._decode(coded[0])
    step(relay, kernel)
    assert on_chip(relay) == {128: 21}
    monkeypatch.setitem(sys.modules, "av", None)
    relay._levels[64].audience._viewers[7] = MagicMock()
    relay._arrange()
    soft = relay._levels[64].encoder
    assert isinstance(soft, chip.SoftEncoder)
    soft._thread.join(5)
    relay._work({soft._bell: 1})
    (told,) = news(capfd)
    assert (told["gone"], told["room"]) == (7, False)
    assert "the processor does not encode" in told["why"]
    assert relay._levels[64].encoder is None


def test_the_processor_leaves_out_what_it_cannot_do_in_time(
    kernel: FakeKernel,
    tight: Callable[[chip.Relay], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chip.SoftEncoder, "_run", lambda _self: None)
    relay = making((128, 64))
    tight(relay)
    relay._levels[64].audience.always = True
    # They are 40 ms apart, so it wants every second one.
    for each in pictures_of(video())[:8]:
        relay._decode(each)
        step(relay, kernel)
        step(relay, kernel)
    soft = relay._levels[64].encoder
    assert soft is not None
    assert (soft.taken, soft.inside, soft.left_out) == (2, 2, 2)


def test_the_sound_takes_its_own_way(
    run: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    heard: list[bytes] = []
    monkeypatch.setattr(
        chip.Audience, "hear", lambda _self, samples: heard.append(samples)
    )
    (tmp_path / "in.flv").write_bytes(video())
    says = (
        "import os, sys; os.write(int(sys.argv[1].split(':')[1]), b'samples');"
        "sys.stdout.buffer.write(open(sys.argv[2], 'rb').read())"
    )
    source, target = os.pipe()
    os.close(target)
    with os.fdopen(source, "rb") as stdin:
        monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": stdin}))
        camera = [
            sys.executable,
            "-I",
            "-c",
            says,
            chip.SOUND,
            str(tmp_path / "in.flv"),
        ]
        # Without anybody who watches: that is how the chip is tried.
        options = ("--fps", "30", "--heights", "128", "--always", "6000")
        assert chip.main([*options, "--", *camera]) == 0
    assert b"".join(heard) == b"samples"


def test_the_old_sound_of_a_buffer_is_left_out(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    del kernel
    heard: list[bytes] = []
    monkeypatch.setattr(
        chip.Audience, "hear", lambda _self, samples: heard.append(samples)
    )
    source, target = os.pipe()
    relay = making(source=chip.Filtered(chip.Shape(96, 128, 128), buffered=True))
    grey = bytes(96 * 128 * 3 // 2)
    with os.fdopen(source, "rb", 0) as sound, os.fdopen(target, "wb", 0) as ffmpeg:
        relay._sound = sound
        for sample in (b"5 s ago", b"4 s ago", b"now"):
            ffmpeg.write(sample)
            assert relay._heard_sound() == len(sample)
            relay._source.decode(chip.Coded(0, True, grey))
    assert heard == [b"now"]


# ------------------------------------------------ pictures for a filter ---


# Makes the brightness of finished pictures 20 more, like ffmpeg with a filter.
BRIGHTER = """
import sys, time
size = {size}
while len(picture := sys.stdin.buffer.read(size * 3 // 2)) > size:
    time.sleep({wait})
    more = bytes(min(255, each + 20) for each in picture[:size])
    sys.stdout.buffer.write(more + picture[size:])
    sys.stdout.buffer.flush()
"""


def with_filter(program: str = BRIGHTER, wait: float = 0) -> tuple[str, ...]:
    """Options for pictures of 192x256 that this Python program filters."""
    if program is BRIGHTER:
        program = program.format(size=192 * 256, wait=wait)
    command = [sys.executable, "-I", "-c", program]
    return ("--raw", "192x256", "--filter", json.dumps(command))


@pytest.mark.parametrize("height", [128, 64])
def test_the_chip_decodes_what_ffmpeg_filters(
    run: Any, kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch, height: int
) -> None:
    """The night picture of the high channel.

    The chip makes it smaller and brighter, once. Then come the filter and the cards.
    """
    monkeypatch.setattr(chip, "MOST_FILTERED", FRAMES)
    card = chip.cards_message([bitmap(at=(0, height // 2))])
    large = video((384, 512), grey=100)
    options = ("--tone", Look(brightness=30).tone_for_chip() or "")
    code, out = run(large, card, *with_filter(), *options, "--heights", str(height))
    assert code == 0
    pictures = frames(out)
    bright = 20 + 16 + 219 * Look(brightness=30).tone((100 - 16) / 219)
    # They keep the camera's own times.
    assert [ms for ms, _ in pictures] == [i * 40 for i in range(FRAMES)]
    for _, shown in pictures:
        assert shown.shape == (height * 3 // 2, height * 3 // 4)
        assert abs(int(shown[height // 4, 20]) - bright) < 4
        assert abs(int(shown[height // 2 + 10, 20]) - 16) < 4
    assert len(kernel.opened["decoder"]) == 1


def test_a_filtered_view_starts_with_the_buffer(
    run: Any, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chip, "BEHIND", 2 * FRAMES)  # show them all
    monkeypatch.setattr(chip, "MOST_FILTERED", FRAMES)
    source, target = os.pipe()
    camera = video((192, 256), grey=100)
    fcntl.fcntl(target, fcntl.F_SETPIPE_SZ, chip.PIPE_SIZE)
    os.write(target, stored(camera))
    os.close(target)
    code, out = run(camera, b"", *with_filter(), "--start", str(source))
    assert code == 0
    pictures = frames(out)
    assert len(pictures) == FRAMES
    assert all(abs(int(shown[20, 40]) - 120) < 4 for _, shown in pictures)
    assert [each["news"] for each in news(capfd)] == ["first", "live"]


def test_a_filter_that_does_not_keep_up_costs_pictures_but_no_time(
    run: Any, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(chip, "PACE_S", 0)
    code, out = run(video((192, 256)), b"", *with_filter(wait=0.05))
    assert code == 0
    # The camera's pictures come all at once here.
    count = len(frames(out))
    assert chip.MOST_FILTERED <= count < FRAMES
    lines = capfd.readouterr().err.splitlines()
    told = [json.loads(line.removeprefix(chip.PACE)) for line in lines]
    left_out = [each["left_out"] for each in told if "left_out" in each]
    assert sum(left_out) == FRAMES - count


def test_ffmpeg_gets_no_more_pictures_than_the_camera_takes_in_the_dark(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chip, "MOST_FILTERED", FRAMES)
    # They are 40 ms apart, and a picture is wanted every 66 ms at most.
    code, out = run(video((192, 256)), b"", *with_filter(), "--fps", "15")
    assert code == 0
    assert [ms for ms, _ in frames(out)] == list(range(0, FRAMES * 40, 80))


@pytest.mark.parametrize(
    ("program", "reason"),
    [
        ("raise SystemExit(1)", "ChipError: ffmpeg does not filter"),
        ("import time; time.sleep(9)", "ffmpeg does not filter: no answer"),
        ("import os, time; os.close(0); time.sleep(9)", "Broken pipe"),
    ],
)
def test_a_filter_that_fails_ends_the_program(
    run: Any,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    program: str,
    reason: str,
) -> None:
    monkeypatch.setattr(chip, "STALL_S", 1)
    monkeypatch.setattr(chip, "DRAIN_S", 2)
    monkeypatch.setattr(chip, "MOST_FILTERED", FRAMES)
    assert run(video((192, 256)), b"", *with_filter(program))[0] == 1
    assert reason in capfd.readouterr().err


def test_a_filtered_view_has_the_sound_of_the_camera(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    del kernel
    monkeypatch.setattr(chip, "BEHIND", 1)
    decoder = chip.Decoder("/dev/fake-decoder", catch_up=True)
    pipe = subprocess.PIPE
    with subprocess.Popen(["cat"], stdin=pipe, stdout=pipe) as ffmpeg:  # noqa: S607
        source = chip.Cleaned(decoder, chip.Shape(192, 256, 192), ffmpeg, 15)
        source.decode(pictures_of(video((192, 256)))[0])
        assert source.behind
        # The buffer has none, so all that comes is of now.
        assert not source.old_sound


def test_ffmpeg_filters_only_pictures_without_gaps(
    run: Any, capfd: pytest.CaptureFixture[str]
) -> None:
    options = ("--raw", "90x120", "--filter", '["true"]', "--heights", "120")
    assert run(video(), b"", *options)[0] == 1
    assert "ffmpeg cannot filter pictures 90 wide" in capfd.readouterr().err


# ------------------------------------------------- start from the buffer ---


def stored(flv: bytes) -> bytes:
    """The same video as the buffer has it, with other times."""
    out = io.BytesIO()
    with (
        av.open(io.BytesIO(flv), "r", format="flv") as source,
        av.open(out, "w", format="mpegts") as target,
    ):
        stream = target.add_stream_from_template(source.streams.video[0])
        for packet in source.demux(video=0):
            if packet.size:
                packet.stream = stream
                target.mux(packet)
    return out.getvalue()


def test_the_buffer_has_the_same_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = pictures_of(video())
    data = stored(video())
    reader = chip.TsReader()
    pieces: list[chip.Coded] = []
    for at in range(0, len(data), 1000):
        pieces += reader.feed(data[at : at + 1000])
    # The last one is complete only when another one follows.
    assert [(c.ms, c.key) for c in pieces] == [(c.ms - 400, c.key) for c in whole[:-1]]
    for piece, coded in zip(pieces, whole, strict=False):
        assert chip.Splice._mark(piece) == chip.Splice._mark(coded)
    # The clock starts over after 26 hours.
    monkeypatch.setattr(reader, "_first", 0x1FFFFFFFF - 89)
    assert reader._time(bytes((0x21, 0, 1, 0, 1))) == 1


def picture(number: int, *, key: bool = False, ms: int = 0) -> chip.Coded:
    """All of them have the same end, like those of something that does not move."""
    data = chip.START_CODE + bytes((number,)) + bytes((128,)) * 40
    return chip.Coded(ms or number * 40, key, data)


def spliced(steps: str) -> tuple[list[tuple[int, int]], chip.Splice]:
    """Feed pictures by number: b1 from the buffer, c1 from the camera, K keyframe."""
    splice = chip.Splice()
    out = []
    for step in steps.split():
        number = int(step[1:])
        if step[0] == "b":
            shown = splice.buffer(picture(number))
        else:
            # The camera's times are others.
            coded = picture(number, key=step[0] == "K", ms=number * 40 + 7000)
            shown = splice.camera(coded)
        out += [(c.data[len(chip.START_CODE)], c.ms) for c in shown]
    return out, splice


@pytest.mark.parametrize(
    "steps",
    [
        # The camera is ahead of the buffer, has the same, or is behind.
        "b1 b2 c4 c5 b3 b4 c6 c7 b5",
        "b1 b2 b3 c3 b4 c4 c5 c6 c7",
        "b1 b2 b3 b4 b5 c3 c4 c5 b6 c6 c7",
        # What it had before the buffer started is of no use.
        "c0 b1 c1 b2 c2 c3 c4 c5 c6 c7",
        "c0 c1 c2 c3 b1 c4 c5 c6 c7",
    ],
)
def test_the_camera_takes_over_without_a_gap(steps: str) -> None:
    out, splice = spliced(steps)
    assert out == [(i, i * 40) for i in range(1, 8)]
    assert splice.done


def test_a_camera_that_shows_something_else_takes_over_at_a_keyframe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chip, "UNMATCHED", 3)
    out, splice = spliced("b1 b2 c11 c12 c13 b3 c14")
    assert [number for number, _ in out] == [1, 2, 3]
    assert not splice.done
    out, splice = spliced("b1 b2 c11 K12 c13 b3 c14")
    assert [number for number, _ in out] == [1, 2, 12, 13, 14]
    assert [ms for _, ms in out] == [40, 80, 140, 180, 220]
    assert splice.done


@pytest.mark.parametrize("height", [128, 64])
def test_a_view_starts_with_the_buffer(
    run: Any,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    height: int,
) -> None:
    monkeypatch.setattr(chip, "BEHIND", 2 * FRAMES)  # show them all
    source, target = os.pipe()
    data = stored(video())
    # Ten pictures, then the camera has to be there.
    starts = [
        at
        for at in range(0, len(data), chip.TS_PACKET)
        if data[at + 1] & 0x5F == 0x41 and not data[at + 2]
    ]
    os.write(target, data[: starts[10]])
    code, out = run(
        video(),
        chip.bitrate_message(4000),
        *("--start", str(source), "--heights", str(height)),
    )
    # Nobody reads the buffer any more.
    with pytest.raises(BrokenPipeError):
        os.write(target, b"more")
    os.close(target)
    assert code == 0
    pictures = frames(out)
    assert len(pictures) == FRAMES
    times = [ms for ms, _ in pictures]
    assert times[0] == 0
    assert times == sorted(set(times))
    size = (height, height * 3 // 4)
    for _, shown in pictures:
        assert shown.shape == (size[0] * 3 // 2, size[1])
        assert np.abs(shown[: size[0], :32].astype(int) - 200).max() < 4
    assert '"live"' in capfd.readouterr().err


def test_a_buffer_that_ends_leaves_the_rest_to_the_camera(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chip, "UNMATCHED", FRAMES)
    monkeypatch.setattr(chip, "BEHIND", 3 * FRAMES)  # show them all
    source, target = os.pipe()
    os.write(target, stored(video(grey=80)))
    os.close(target)
    code, out = run(video(), b"", "--start", str(source))
    assert code == 0
    shown = [int(picture[20, 40]) for _, picture in frames(out)]
    assert abs(shown[0] - 80) < 4
    # From the camera's last keyframe on.
    assert [abs(level - 200) < 4 for level in shown[-13:]] == [False, *[True] * 12]


def test_says_so_if_the_camera_never_came(run: Any) -> None:
    source, target = os.pipe()
    os.write(target, stored(video()))
    os.close(target)
    assert run(b"", b"", "--start", str(source))[0] == chip.NO_CAMERA


# ------------------------------------------------------------------- chip ---


def making(
    heights: Sequence[int] = (128,),
    *,
    source: chip.Source | None = None,
    camera: Any = None,
    messages: chip.Messages | None = None,
    always: bool = True,
    catch_up: bool = False,
) -> chip.Relay:
    """Everything but the program around it."""
    places = [(0, 0), (1, 0), (1, 1)]
    levels = [
        chip.Level(height, place, fast=False)
        for height, place in zip(heights, places, strict=False)
    ]
    levels[0].audience.always = always
    levels[0].kbps = 6000
    relay = chip.Relay(
        source or chip.Decoder("/dev/fake-decoder", catch_up=catch_up),
        levels,
        camera or NOTHING,
        messages or chip.Messages(NOTHING),
        fps=30,
    )
    relay._arrange()
    return relay


def work(relay: chip.Relay, kernel: FakeKernel) -> None:
    ready = {fd: got for fd, d in kernel.devices.items() if (got := d.ready())}
    relay._work(ready)


def step(relay: chip.Relay, kernel: FakeKernel) -> dict[int, list[int]]:
    """Let every part of the chip do one thing; return the times that came out."""
    work(relay, kernel)
    out = {}
    for level in relay._levels.values():
        out[level.height] = [ms for _, ms, _ in level.held]
        level.held.clear()
    return out


def pictures_of(flv: bytes) -> list[chip.Coded]:
    reader = chip.FlvReader()
    reader.room[: len(flv)] = flv
    return [c._replace(data=bytes(c.data)) for c in reader.feed(len(flv))]


def test_reports_how_the_video_flows(
    run: Any, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(chip, "PACE_S", 0)
    assert run(video())[0] == 0
    lines = capfd.readouterr().err.splitlines()
    told = [json.loads(line.removeprefix(chip.PACE)) for line in lines]
    assert [line["news"] for line in told if "news" in line] == ["first", "live"]
    reports = [line for line in told if "news" not in line]
    assert reports
    # One less than there are pictures: these are the times between them.
    assert sum(report["in"][0] for report in reports) == FRAMES - 1
    assert sum(report["out"][0] for report in reports) == FRAMES - 1
    assert sum(report["took"][0] for report in reports) == FRAMES
    middle, most, longest = next(r["took"] for r in reports if r["took"][0])[1:]
    assert 0 <= middle <= most <= longest


def test_pictures_leave_as_evenly_as_they_were_taken() -> None:
    pacer = chip.Pacer()
    # The chip takes 30, 50 or 40 ms for a picture.
    ready = [i * 0.04 + (0.03, 0.05, 0.04)[i % 3] for i in range(60)]
    sent = [pacer.due(i * 40, at) for i, at in enumerate(ready)]
    assert all(at <= due for at, due in zip(ready, sent, strict=True))
    gaps = [b - a for a, b in pairwise(sent[2:])]
    assert max(gaps) - min(gaps) < 0.003
    # A long wait at the start is given up again, bit by bit.
    slow = chip.Pacer()
    slow.due(0, 1.0)
    assert slow.due(40, 0.1) == pytest.approx(0.1 + chip.MAX_HOLD_S)
    waits = [slow.due(i * 40, i * 0.04 + 0.06) - i * 0.04 for i in range(2, 300)]
    assert waits[-1] == pytest.approx(0.06)


def test_pictures_in_fast_motion_are_shown_when_they_are_sent() -> None:
    clock = chip.Clock()
    # Five that are 200 ms apart leave every 40 ms, then it is live.
    times = [(i * 200, 5 + i * 0.04) for i in range(5)]
    times += [(800 + i * 40, 5.16 + i * 0.04) for i in range(1, 5)]
    assert [clock.time(ms, due) for ms, due in times] == list(range(0, 360, 40))
    # One that is late has its own time, and none is shown before another.
    assert clock.time(1000, 6) == 360
    assert clock.time(1000, 6) == 361


def test_pictures_have_the_time_to_show_them() -> None:
    flv = bytearray(video())
    first = pictures_of(bytes(flv))[0]
    # The same picture, to be shown 40 ms after it is decoded.
    at = flv.index(bytes((0x17, 1, 0, 0, 0)))
    flv[at + 2 : at + 5] = (40).to_bytes(3)
    assert pictures_of(bytes(flv))[0].ms == first.ms + 40


def test_starts_with_a_keyframe(kernel: FakeKernel) -> None:
    unit = chip.Decoder("/dev/fake-decoder")
    coded = pictures_of(video())
    assert [i for i, c in enumerate(coded) if c.key] == [0, 12]
    for picture in coded[1:12]:
        unit.decode(picture)
    assert unit.taken == 0
    unit.decode(coded[12])
    assert unit.taken == 1


def test_limits(kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch) -> None:
    coded = pictures_of(video())
    kernel.silent = True
    monkeypatch.setattr(chip, "MAX_WAITING", 3)
    unit = chip.Decoder("/dev/fake-decoder")
    with pytest.raises(chip.ChipError, match="does not keep up"):
        deque(map(unit.decode, coded), maxlen=0)
    unit = chip.Decoder("/dev/fake-decoder")
    huge = chip.Coded(0, key=True, data=bytes(chip.CODED_SIZE + 1))
    with pytest.raises(chip.ChipError, match="too large"):
        unit.decode(huge)


def test_a_video_that_is_behind_catches_up(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    coded = pictures_of(video())
    relay = making(catch_up=True)
    unit: Any = relay._source
    now = [0.0]
    monkeypatch.setattr(chip, "BEHIND", 8)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    # The chip is busy, so they pile up.
    unit._put = lambda _coded: False
    for picture in coded[: chip.BEHIND - 1]:
        unit.decode(picture)
    assert not unit.behind
    unit.decode(coded[chip.BEHIND])
    assert unit.behind
    # A keyframe is a short cut.
    unit.decode(coded[12])
    assert [c.ms for c in unit._waiting] == [coded[12].ms]
    for picture in coded[13:]:
        unit.decode(picture)
    del unit._put
    unit._feed()
    came = []
    for _ in range(60):
        came += step(relay, kernel)[128]
        now[0] += chip.FAST_GAP_S / 2
    # First every other one, since they come out twice as fast as that. The
    # last ones are all shown.
    assert came[:3] == [coded[i].ms for i in (12, 14, 16)]
    assert came[-2:] == [coded[i].ms for i in (22, 23)]
    assert not unit.behind
    assert unit.done == unit.taken


@pytest.mark.parametrize("catch_up", [True, False])
def test_pictures_the_chip_took_in_at_once_count_as_well(
    kernel: FakeKernel, *, catch_up: bool
) -> None:
    relay = making(catch_up=catch_up)
    unit: Any = relay._source
    coded = pictures_of(video())
    for picture in coded[: chip.BEHIND - 1]:
        unit.decode(picture)
    assert not unit._waiting
    assert not unit.behind
    unit.decode(coded[chip.BEHIND - 1])
    assert not unit._waiting
    assert unit.behind is catch_up
    came = []
    for _ in range(60):
        came += step(relay, kernel)[128]
    assert (len(came) < chip.BEHIND) is catch_up
    assert not unit.behind


def test_the_bitrate_changes_while_it_runs(kernel: FakeKernel) -> None:
    relay = making()
    level = relay._levels[128]
    level.told(chip.Bitrate(1000))  # before anything is set up
    relay._decode(pictures_of(video())[0])
    step(relay, kernel)
    assert kernel.encoder.controls[chip.BITRATE] == 1_000_000
    level.told(chip.Bitrate(2500))
    assert kernel.encoder.controls[chip.BITRATE] == 2_500_000
    kernel.broken = chip.SET_CONTROL  # a driver that does not take it
    level.told(chip.Bitrate(3000))


def test_broken_pictures_are_left_out(kernel: FakeKernel) -> None:
    relay = making()
    coded = pictures_of(video())
    kernel.flags.append(chip.BROKEN)
    relay._decode(coded[0])
    relay._decode(coded[1])
    came = [step(relay, kernel)[128] for _ in range(5)]
    assert [ms for each in came for ms in each] == [440]
    assert relay._source.left_out == 1


def test_an_error_of_the_chip_ends_it(kernel: FakeKernel) -> None:
    relay = making()
    with pytest.raises(chip.ChipError, match="reports an error"):
        relay._work({kernel.decoder.fd: select.POLLERR})


def test_the_reader_takes_blocks_of_any_size(monkeypatch: pytest.MonkeyPatch) -> None:
    flv = video()
    whole = pictures_of(flv)
    # So little room that the rest of a block has to move to the front.
    monkeypatch.setattr(chip, "PIPE_SIZE", 4000)
    monkeypatch.setattr(chip, "CODED_SIZE", 3000)
    reader = chip.FlvReader()
    pieces: list[chip.Coded] = []
    at = 0
    for size in cycle((1, 700, 5, 2500)):
        block = flv[at : at + size]
        reader.room[: len(block)] = block
        pieces += [c._replace(data=bytes(c.data)) for c in reader.feed(len(block))]
        at += size
        if not block:
            break
    assert len(pieces) == FRAMES
    assert pieces == whole
    # A length that no picture has.
    reader.room[:11] = bytes((9, 255, 255, 255, 0, 0, 0, 0, 0, 0, 0))
    with pytest.raises(chip.ChipError, match="too large"):
        list(reader.feed(11))


def test_the_writer_waits_for_a_keyframe() -> None:
    writer = chip.FlvWriter()
    start = chip.START_CODE
    inter = chip.Coded(0, key=False, data=start + b"\x41abc")
    assert not writer.wrap(inter)
    assert not writer.wrap(chip.Coded(0, key=True, data=start + b"\x65abc"))
    head = start + b"\x67\x64\0\x28\xaa" + start + b"\x68\xee"
    first = b"".join(
        writer.wrap(chip.Coded(40, key=True, data=head + start + b"\x65k"))
    )
    assert first.startswith(b"FLV")
    assert b"".join(writer.wrap(inter)).endswith(b"\0\0\0\4\x41abc\0\0\0\x18")
    # One with short start codes is taken apart.
    short = chip.Coded(80, key=False, data=start[1:] + b"\x41a" + start[1:] + b"\x41b")
    assert b"\0\0\0\2\x41a\0\0\0\2\x41b" in b"".join(writer.wrap(short))


def test_another_size_ends_it(kernel: FakeKernel) -> None:
    relay = making()
    relay._decode(pictures_of(video())[0])
    step(relay, kernel)
    kernel.decoder.events.append(3)  # some other event is ignored
    step(relay, kernel)
    kernel.decoder.events.append(chip.SOURCE_CHANGE)
    with pytest.raises(chip.ChipError, match="changed the size"):
        step(relay, kernel)


def test_an_encoder_that_wants_other_lines(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    relay = making()
    monkeypatch.setattr(chip, "LINE_ALIGN", 32)
    relay._decode(pictures_of(video((90, 128)))[0])
    with pytest.raises(chip.ChipError, match="does not encode 90x128"):
        step(relay, kernel)


def test_structures_match_the_kernel() -> None:
    """Values printed by a C program from linux/videodev2.h (64 bit)."""
    sizes = {
        chip.Format: 208,
        chip.BufferPlane: 64,
        chip.Buffer: 88,
        chip.Request: 20,
        chip.Export: 64,
        chip.Rate: 204,
        chip.Event: 136,
        chip.Subscription: 32,
        chip.Selection: 64,
        chip.Control: 8,
    }
    for kind, size in sizes.items():
        assert ctypes.sizeof(kind) == size, kind
    assert chip.SET_FORMAT == 0xC0D05605
    assert chip.REQUEST_BUFFERS == 0xC0145608
    assert chip.QUEUE_BUFFER == 0xC058560F
    assert chip.EXPORT_BUFFER == 0xC0405610
    assert chip.TAKE_BUFFER == 0xC0585611
    assert chip.STREAM_ON == 0x40045612
    assert chip.SET_RATE == 0xC0CC5616
    assert chip.SET_CONTROL == 0xC008561C
    assert chip.TAKE_EVENT == 0x80885659
    assert chip.SUBSCRIBE == 0x4020565A
    assert chip.GET_SELECTION == 0xC040565E
    assert (chip.BITRATE, chip.KEY_PERIOD) == (0x9909CF, 0x990A66)


# ------------------------------------------------------------------ cards ---


def test_messages_for_a_size_may_come_in_pieces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chip, "PIPE_SIZE", 3)
    said, says = os.pipe()
    parts = [
        chip.for_level(1600, chip.bitrate_message(70_000)),
        chip.for_level(480, chip.cards_message([])),
        chip.leave_message(3),
        chip.for_level(480, chip.bitrate_message(500)),
        chip.for_level(1600, chip.KEYFRAME_MESSAGE),
        chip.join_message(chip.Join(4, 480, 540, *NOWHERE, ["a"], [])),
        chip.for_level(480, chip.cards_message([bitmap()])),
    ]
    os.write(says, b"".join(parts))
    os.close(says)
    with os.fdopen(said, "rb", 0) as cards:
        messages = chip.Messages(cards)
        while messages.read():
            pass
    assert list(messages) == [
        (1600, chip.Bitrate(70_000)),
        (480, []),
        (0, chip.Leave(3)),
        (480, chip.Bitrate(500)),
        (1600, chip.Refresh()),
        (0, chip.Join(4, 480, 540, *NOWHERE, ["a"], [])),
        (480, [bitmap()]),
    ]
    assert not list(messages)


def test_messages_may_come_in_pieces() -> None:
    cards = [bitmap(), bitmap((1, 2, 3, 4), (0, 0))]
    message = chip.cards_message(cards)
    data = bytearray()
    for i in range(0, len(message), 1000):
        assert chip.read_cards(data) is None
        data += message[i : i + 1000]
    data += chip.cards_message([])
    assert chip.read_cards(data) == cards
    assert chip.read_cards(data) == []
    assert not data


def _turns() -> list[Any]:
    return [np.full((8, 8, 3), grey, np.uint8) for grey in (0, 255)]


def test_a_dial_may_come_in_pieces() -> None:
    message = chip.dial_message(20, 40, _turns())
    data = bytearray()
    for byte in message:
        assert chip.read_dial(data) is None
        data.append(byte)
    data += chip.KEYFRAME_MESSAGE
    dial = chip.read_dial(data)
    assert dial is not None
    assert dial[:3] == (20, 40, 8)
    assert data == chip.KEYFRAME_MESSAGE
    assert [int(turn[0][0, 0]) for turn in dial.turns] == [16, 235]
    assert [turn[1].shape for turn in dial.turns] == [(4, 4)] * 2


def test_the_dial_goes_on_with_every_picture(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chip, "BEHIND", 3 * FRAMES)  # show them all
    x, y = 48, 16
    code, out = run(video(), chip.dial_message(x, y, _turns()))
    assert code == 0
    shown = [int(picture[y + 4, x + 4]) for _, picture in frames(out)]
    assert len(shown) == FRAMES
    # At 25 pictures a second a 30th of a second is left out now and then.
    assert min(shown) < 40
    assert max(shown) > 210


@pytest.mark.parametrize(
    ("times", "steps"),
    [
        # As even as a camera is, then one picture less.
        ((0, 33, 67, 98, 135, 166, 233, 267), [0, 1, 2, 3, 4, 5, 7, 8]),
        # With 15 a second every other step is seen.
        ((0, 67, 133, 200, 267), [0, 2, 4, 6, 8]),
    ],
)
def test_the_dial_jumps_where_a_picture_is_missing(
    times: Sequence[int], steps: list[int]
) -> None:
    beat = chip.Beat()
    assert [beat.next(5000 + ms) for ms in times] == steps


def test_a_dial_outside_of_the_picture_is_left_out() -> None:
    dial = chip.read_dial(bytearray(chip.dial_message(90, 20, _turns())))
    assert dial is not None
    painter = chip.Painter()
    painter.turn(dial)
    planes = _planes()
    painter.paint(planes, 0)
    assert planes[0].min() == planes[0].max() == 100


def test_counts_what_the_camera_did_not_send(monkeypatch: pytest.MonkeyPatch) -> None:
    pace = chip.Pace()
    monkeypatch.setattr(chip, "PACE_S", 0)
    taken = [i * 33 + i % 3 for i in range(60)]
    for ms in (*taken[:30], *taken[31:40], *taken[43:]):
        pace.came(ms)
    first, second = (pace.report(7) or {} for _ in range(2))
    assert (first["missing"], first["left_out"]) == (4, 7)
    assert (second["missing"], second["left_out"]) == (0, 0)


def _planes(grey: int = 100) -> tuple[Any, ...]:
    shapes = ((128, 96), (64, 48), (64, 48))
    values = (grey, 128, 128)
    return tuple(np.full(s, v, np.uint8) for s, v in zip(shapes, values, strict=True))


def test_colours_and_corners() -> None:
    painter = chip.Painter()
    painter.load([bitmap((255, 0, 0, 255))], *SIZE)
    luma, blue, red = planes = _planes()
    painter.paint(planes, 0)
    # Red in BT.709 with limited range.
    assert (luma[80, 40], blue[40, 20], red[40, 20]) == (63, 102, 240)
    assert luma[64, 16] == 100  # the corner shows the video
    assert luma[63, 40] == luma[96, 40] == 100


def test_the_video_shines_through() -> None:
    painter = chip.Painter()
    painter.load([bitmap((0, 0, 0, 128))], *SIZE)
    planes = _planes(200)
    painter.paint(planes, 0)
    assert planes[0][80, 40] == 108
    # Not worked out again for every picture.
    planes = _planes(16)
    painter.paint(planes, 0)
    assert planes[0][80, 40] == 108
    for _ in range(chip.BLEND_EVERY):
        planes = _planes(16)
        painter.paint(planes, 0)
    assert planes[0][80, 40] == 16


def test_cards_are_cut_at_the_edge() -> None:
    painter = chip.Painter()
    painter.load([bitmap(at=(80, 112)), bitmap(at=(96, 0))], *SIZE)
    planes = _planes()
    painter.paint(planes, 0)
    assert planes[0][127, 95] == 16
    painter.load([], *SIZE)
    planes = _planes()
    painter.paint(planes, 0)
    assert planes[0].min() == 100
