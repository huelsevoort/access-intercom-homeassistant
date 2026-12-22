"""Info cards on the Pi's video chip: ``hap/chip.py`` against a drawn kernel."""

from __future__ import annotations

import contextlib
import ctypes
import io
import json
import os
import select
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from fractions import Fraction
from itertools import cycle, pairwise
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import av
import numpy as np
import pytest

from custom_components.unifi_access_intercom.hap import chip
from custom_components.unifi_access_intercom.hap.look import Look

from .fake_chip import FakeKernel

SIZE = (96, 128)
FRAMES = 24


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

    def run_(flv: bytes, message: bytes = b"", *more: str) -> tuple[int, bytes]:
        (tmp_path / "in.flv").write_bytes(flv)
        copy = "import shutil, sys; shutil.copyfileobj({}, {})"
        source = copy.format(
            f"open({str(tmp_path / 'in.flv')!r}, 'rb')", "sys.stdout.buffer"
        )
        target = copy.format(
            "sys.stdin.buffer", f"open({str(tmp_path / 'out')!r}, 'wb')"
        )
        python = (sys.executable, "-I", "-c")
        watches = chip.join_message(chip.Join(1, [*python, target], []))
        cards, feed = os.pipe()
        ends.append(feed)
        threading.Thread(target=os.write, args=(feed, watches + message)).start()
        with os.fdopen(cards, "rb") as stdin:
            monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": stdin}))
            code = chip.main(
                [
                    *("--fps", "30", "--kbps", "6000", *more),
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


def test_keyframes_are_asked_for_between_cards(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    monkeypatch.setattr(chip.Chip, "refresh", lambda _self: asked.append(1))
    message = chip.KEYFRAME_MESSAGE + chip.cards_message([bitmap()])
    code, out = run(video(), message + chip.KEYFRAME_MESSAGE)
    assert code == 0
    assert asked == [1, 1]
    assert abs(int(frames(out)[-1][1][80, 40]) - 16) < 4


def test_a_keyframe_on_request(kernel: FakeKernel) -> None:
    encoder = make_chip()
    encoder.refresh()  # the first picture is one anyway
    assert kernel.encoder.controls == {}
    encoder.made = 1
    encoder.refresh()
    assert kernel.encoder.controls == {chip.FORCE_KEYFRAME: 1}
    kernel.broken = chip.SET_CONTROL  # a driver that does not know it
    encoder.refresh()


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
    code, out = run(grey * FRAMES, message, "--raw", f"{width}x{height}")
    assert code == 0
    pictures = frames(out)
    # Nobody says when they were taken, only that they are 30 a second.
    assert [ms for ms, _ in pictures] == [i * 1000 // 30 for i in range(FRAMES)]
    last = pictures[-1][1]
    assert last.shape == (height * 3 // 2, width)
    assert abs(int(last[20, width - 1]) - 90) < 4
    assert abs(int(last[80, 20]) - 16) < 4
    assert not kernel.decoder.controls


def test_a_finished_picture_is_left_out_if_the_encoder_does_not_keep_up(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel.encoder, "work", lambda: None)
    size = chip.Shape(96, 128, 128)
    unit = chip.Finished("/dev/encoder", fps=15, kbps=1000, size=size)
    reader = chip.RawReader(96, 128, 15)
    for _ in range(chip.TONED_BUFFERS + 2):
        for coded in reader.feed(len(reader.room)):
            unit.decode(coded)
    assert unit.busy
    assert unit.left_out == 2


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


def test_without_a_picture_processor(
    run: Any,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert chip.can_tone()
    find = chip.find_devices
    monkeypatch.setattr(
        chip, "find_devices", lambda name: find(name)[: name != chip.TONER_IN]
    )
    assert chip.present()
    assert not chip.can_tone()
    assert run(video(), b"", "--tone", tone(brightness=20))[0] == 1
    assert "ChipError: no picture processor" in capfd.readouterr().err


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
    monkeypatch.setattr(chip, "STALL_S", 0.1)
    assert run(video())[0] == 1
    assert "does not answer" in capfd.readouterr().err


def test_a_pause_of_the_camera_is_no_failure(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chip, "STALL_S", 0.1)
    flv = video()
    camera_out, camera_in = os.pipe()
    cards_out, cards_in = os.pipe()
    unit = make_chip()
    audience = MagicMock()
    # The chip keeps one picture until it gets the next.
    monkeypatch.setattr(chip.Chip, "busy", True)

    def camera() -> None:
        os.write(camera_in, flv[: len(flv) // 2])
        time.sleep(0.5)
        os.write(camera_in, flv[len(flv) // 2 :])
        os.close(camera_in)

    feeder = threading.Thread(target=camera)
    feeder.start()
    with os.fdopen(camera_out, "rb") as source, os.fdopen(cards_out, "rb") as cards:
        chip.Relay(unit, audience, source, chip.Messages(cards)).run()
    feeder.join()
    assert audience.show.call_count == FRAMES
    os.close(cards_in)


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
    assert chip.main(["--fps", "30", "--kbps", "1", "--", "a"]) == 1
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
    return chip.Join(number, video_, sound[0] if sound else [])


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
    audience.show(pictures[0], live=False)
    audience.hear(b"ab")
    audience.show(pictures[1], live=True)
    audience.join(watcher(2, second, other))
    for coded in pictures[2:14]:
        audience.show(coded, live=True)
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
    audience.join(chip.Join(1, ["/nonexistent/ffmpeg"], []))
    audience.join(watcher(2, tmp_path / "leaves"))
    audience.join(watcher(3, tmp_path / "stays"))
    # These two take nothing: the one is stuck, the other ends at once.
    sleeps = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    audience.join(chip.Join(4, sleeps, []))
    audience.join(chip.Join(5, sleeps, [sys.executable, "-I", "-c", ""]))
    programs = [p for v in audience._viewers.values() for p in v._programs]
    programs[-1].wait()
    audience.hear(b"sound")
    audience.show(pictures[0], live=True)
    audience.leave(2)
    audience.leave(2)
    with contextlib.suppress(BlockingIOError):
        while True:
            os.write(audience._viewers[4]._pipes[0].fileno(), bytes(1 << 16))
    for coded in pictures[1:]:
        audience.show(coded, live=True)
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


def test_watching_starts_and_ends_while_the_video_runs(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    monkeypatch.setattr(chip.Chip, "refresh", lambda _self: asked.append(1))
    source, target = os.pipe()
    audience = MagicMock()
    early, late = chip.Join(1, ["a"], ["b"]), chip.Join(2, ["c"], [])
    os.write(target, chip.bitrate_message(500) + chip.join_message(early))
    with os.fdopen(source, "rb", 0) as cards:
        messages = chip.Messages(cards)
        messages.read()
        # Those that are there from the start come first.
        assert list(messages.joins()) == [early]
        relay = chip.Relay(make_chip(), audience, cards, messages)
        assert not asked
        text = chip.join_message(late) + chip.leave_message(1)
        monkeypatch.setattr(chip, "PIPE_SIZE", 7)
        os.write(target, text)
        os.close(target)
        while relay._told():
            pass
    audience.join.assert_called_once_with(late)
    audience.leave.assert_called_once_with(1)
    assert asked == [1]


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
        assert chip.main(["--fps", "30", "--kbps", "6000", "--", *camera]) == 0
    assert b"".join(heard) == b"samples"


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
        assert piece.data[-chip.Splice._END :] == coded.data[-chip.Splice._END :]
    # The clock starts over after 26 hours.
    monkeypatch.setattr(reader, "_first", 0x1FFFFFFFF - 89)
    assert reader._time(bytes((0x21, 0, 1, 0, 1))) == 1


def picture(number: int, *, key: bool = False, ms: int = 0) -> chip.Coded:
    return chip.Coded(ms or number * 40, key, bytes((number,)) * 40)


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
        out += [(c.data[0], c.ms) for c in shown]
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


@pytest.mark.parametrize("height", [0, 64])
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
        *("--start", str(source), "--height", str(height)),
    )
    os.close(target)
    assert code == 0
    pictures = frames(out)
    assert len(pictures) == FRAMES
    times = [ms for ms, _ in pictures]
    assert times[0] == 0
    assert times == sorted(set(times))
    size = (64, 48) if height else SIZE[::-1]
    for _, shown in pictures:
        assert shown.shape == (size[0] * 3 // 2, size[1])
        assert np.abs(shown[: size[0], :32].astype(int) - 200).max() < 4
    assert '"live"' in capfd.readouterr().err
    with pytest.raises(OSError, match="Bad file"):
        os.fstat(source)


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


def make_chip() -> chip.Chip:
    return chip.Chip("/dev/decoder", "/dev/encoder", fps=30, kbps=6000)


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
    unit = make_chip()
    coded = pictures_of(video())
    assert [i for i, c in enumerate(coded) if c.key] == [0, 12]
    for picture in coded[1:12]:
        unit.decode(picture)
    assert not unit.busy
    unit.decode(coded[12])
    assert unit.busy


def test_limits(kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch) -> None:
    coded = pictures_of(video())
    kernel.silent = True
    monkeypatch.setattr(chip, "MAX_WAITING", 3)
    unit = make_chip()
    with pytest.raises(chip.ChipError, match="does not keep up"):
        deque(map(unit.decode, coded), maxlen=0)
    unit = make_chip()
    huge = chip.Coded(0, key=True, data=bytes(chip.CODED_SIZE + 1))
    with pytest.raises(chip.ChipError, match="too large"):
        unit.decode(huge)


def test_a_video_that_is_behind_catches_up(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    coded = pictures_of(video())
    unit = chip.Chip("/dev/decoder", "/dev/encoder", fps=30, kbps=1, catch_up=True)
    now = [0.0]
    monkeypatch.setattr(chip, "BEHIND", 8)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    # The chip is busy, so they pile up.
    monkeypatch.setattr(unit, "_put", lambda _coded: False)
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
    monkeypatch.undo()
    kernel.install(monkeypatch)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    unit._feed()
    came = []
    for _ in range(60):
        came += [c.ms for c in _work(unit, kernel)]
        now[0] += chip.FAST_GAP_S / 2
    # First every other one, since they come out twice as fast as that. The
    # last ones are all shown.
    assert came[:3] == [coded[i].ms for i in (12, 14, 16)]
    assert came[-2:] == [coded[i].ms for i in (22, 23)]
    assert not unit.behind
    assert not unit.busy


@pytest.mark.parametrize("catch_up", [True, False])
def test_pictures_the_chip_took_in_at_once_count_as_well(
    kernel: FakeKernel, *, catch_up: bool
) -> None:
    unit = chip.Chip("/dev/decoder", "/dev/encoder", fps=30, kbps=1, catch_up=catch_up)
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
        came += _work(unit, kernel)
    assert (len(came) < chip.BEHIND) is catch_up
    assert not unit.behind


def test_the_bitrate_changes_while_it_runs(kernel: FakeKernel) -> None:
    unit = make_chip()
    unit.set_bitrate(1000)  # before anything is set up
    assert kernel.encoder.controls == {}
    unit.decode(pictures_of(video())[0])
    _work(unit, kernel)
    assert kernel.encoder.controls[chip.BITRATE] == 1_000_000
    unit.set_bitrate(2500)
    assert kernel.encoder.controls[chip.BITRATE] == 2_500_000
    kernel.broken = chip.SET_CONTROL  # a driver that does not take it
    unit.set_bitrate(3000)


def _work(unit: chip.Chip, kernel: FakeKernel) -> list[chip.Coded]:
    devices = (kernel.decoder, kernel.encoder)
    ready = {d.fd: d.ready() for d in devices if d.ready()}
    return [c._replace(data=bytes(c.data)) for c in unit.work(ready)]


def test_broken_pictures_are_left_out(kernel: FakeKernel) -> None:
    unit = make_chip()
    coded = pictures_of(video())
    kernel.flags.append(chip.BROKEN)
    unit.decode(coded[0])
    assert not _work(unit, kernel)  # now it knows the size
    assert unit.busy
    assert not _work(unit, kernel)
    assert not unit.busy
    unit.decode(coded[1])
    assert not _work(unit, kernel)
    assert unit.busy
    assert [c.ms for c in _work(unit, kernel)] == [440]


def test_an_error_of_the_chip_ends_it(kernel: FakeKernel) -> None:
    unit = make_chip()
    with pytest.raises(chip.ChipError, match="reports an error"):
        list(unit.work({kernel.encoder.fd: select.POLLERR}))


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
    unit = make_chip()
    unit.decode(pictures_of(video())[0])
    _work(unit, kernel)
    kernel.decoder.events.append(3)  # some other event is ignored
    _work(unit, kernel)
    kernel.decoder.events.append(chip.SOURCE_CHANGE)
    with pytest.raises(chip.ChipError, match="changed the size"):
        _work(unit, kernel)


def test_an_encoder_that_wants_other_lines(
    kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = make_chip()
    monkeypatch.setattr(chip, "LINE_ALIGN", 32)
    unit.decode(pictures_of(video((90, 128)))[0])
    with pytest.raises(chip.ChipError, match="does not encode 90x128"):
        _work(unit, kernel)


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


def test_a_bitrate_may_come_in_pieces(
    run: Any, monkeypatch: pytest.MonkeyPatch, kernel: FakeKernel
) -> None:
    monkeypatch.setattr(chip, "PIPE_SIZE", 3)
    monkeypatch.setattr(chip.FlvReader, "room", property(lambda _self: memoryview(b"")))
    got: list[int] = []
    monkeypatch.setattr(chip.Chip, "set_bitrate", lambda _self, kbps: got.append(kbps))
    source, target = os.pipe()
    message = chip.bitrate_message(70_000) + chip.cards_message([])
    os.write(target, message + chip.bitrate_message(500))
    os.close(target)
    with os.fdopen(source, "rb", 0) as cards:
        messages = chip.Messages(cards)
        relay = chip.Relay(make_chip(), chip.Audience(), cards, messages)
        while relay._told():
            pass
    assert got == [70_000, 500]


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
    first, second = (
        json.loads((pace.report(7) or "").removeprefix(chip.PACE)) for _ in range(2)
    )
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
