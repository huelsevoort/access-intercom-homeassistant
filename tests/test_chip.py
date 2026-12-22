"""Info cards on the Pi's video chip: ``hap/chip.py`` against a drawn kernel."""

from __future__ import annotations

import ctypes
import io
import json
import os
import select
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from fractions import Fraction
from itertools import cycle, pairwise
from pathlib import Path
from typing import Any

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
        cards, feed = os.pipe()
        ends.append(feed)
        threading.Thread(target=os.write, args=(feed, message)).start()
        python = (sys.executable, "-I", "-c")
        with os.fdopen(cards, "rb") as stdin:
            monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": stdin}))
            code = chip.main(
                [
                    *("--fps", "30", "--kbps", "6000", *more),
                    *("--", *python, source, "--", *python, target),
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
    # Every picture comes through, at its own time.
    assert [ms for ms, _ in pictures] == [400 + i * 40 for i in range(FRAMES)]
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
    assert np.abs(last[:128].astype(int) - 200).max() < 4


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
    assert [ms for ms, _ in shown] == [400 + index * 40 for index in range(FRAMES)]
    last = shown[-1][1].astype(int)
    assert abs(last[:60, :96] - (16 + 219 * look.tone(64 / 219))).max() < 4
    # Grey stays grey, and a black card black.
    assert abs(last[128:] - 128).max() < 3
    assert abs(last[70:90, 20:60] - 16).max() < 4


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
    find = chip.find_device
    monkeypatch.setattr(
        chip, "find_device", lambda name: None if name == chip.TONER_IN else find(name)
    )
    assert chip.present()
    assert not chip.can_tone()
    assert run(video(), b"", "--tone", tone(brightness=20))[0] == 1
    assert "ChipError: no picture processor" in capfd.readouterr().err


def test_no_video_is_a_failure(run: Any, capfd: pytest.CaptureFixture[str]) -> None:
    assert run(b"")[0] == 1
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
    (camera_out, camera_in), (sender_out, sender_in) = os.pipe(), os.pipe()
    cards_out, cards_in = os.pipe()
    unit = make_chip()
    # The chip keeps one picture until it gets the next.
    monkeypatch.setattr(chip.Chip, "busy", True)

    def camera() -> None:
        os.write(camera_in, flv[: len(flv) // 2])
        time.sleep(0.5)
        os.write(camera_in, flv[len(flv) // 2 :])
        os.close(camera_in)

    feeder = threading.Thread(target=camera)
    feeder.start()
    pipes = os.fdopen(camera_out, "rb"), os.fdopen(sender_in, "wb")
    with pipes[0], pipes[1], os.fdopen(cards_out, "rb") as cards:
        chip.Relay(unit, *pipes, cards).run()
    feeder.join()
    with os.fdopen(sender_out, "rb") as sent:
        assert len(pictures_of(sent.read())) == FRAMES
    os.close(cards_in)


def test_without_a_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "video10").mkdir()
    (tmp_path / "video10" / "name").write_text("a webcam\n")
    assert chip.find_device(chip.DECODER, tmp_path) is None
    (tmp_path / "video11").mkdir()
    (tmp_path / "video11" / "name").write_text(f"{chip.ENCODER}\n")
    assert chip.find_device(chip.ENCODER, tmp_path) == "/dev/video11"
    assert not chip.present()
    monkeypatch.setattr(chip, "find_device", lambda _name: None)
    assert chip.main(["--fps", "30", "--kbps", "1", "--", "a", "--", "b"]) == 1
    assert "no video chip" in capfd.readouterr().err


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
    reports = [json.loads(line.removeprefix(chip.PACE)) for line in lines]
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


def _planes(grey: int = 100) -> tuple[Any, ...]:
    shapes = ((128, 96), (64, 48), (64, 48))
    values = (grey, 128, 128)
    return tuple(np.full(s, v, np.uint8) for s, v in zip(shapes, values, strict=True))


def test_colours_and_corners() -> None:
    painter = chip.Painter()
    painter.load([bitmap((255, 0, 0, 255))], *SIZE)
    luma, blue, red = planes = _planes()
    painter.paint(planes)
    # Red in BT.709 with limited range.
    assert (luma[80, 40], blue[40, 20], red[40, 20]) == (63, 102, 240)
    assert luma[64, 16] == 100  # the corner shows the video
    assert luma[63, 40] == luma[96, 40] == 100


def test_the_video_shines_through() -> None:
    painter = chip.Painter()
    painter.load([bitmap((0, 0, 0, 128))], *SIZE)
    planes = _planes(200)
    painter.paint(planes)
    assert planes[0][80, 40] == 108
    # Not worked out again for every picture.
    planes = _planes(16)
    painter.paint(planes)
    assert planes[0][80, 40] == 108
    for _ in range(chip.BLEND_EVERY):
        planes = _planes(16)
        painter.paint(planes)
    assert planes[0][80, 40] == 16


def test_cards_are_cut_at_the_edge() -> None:
    painter = chip.Painter()
    painter.load([bitmap(at=(80, 112)), bitmap(at=(96, 0))], *SIZE)
    planes = _planes()
    painter.paint(planes)
    assert planes[0][127, 95] == 16
    painter.load([], *SIZE)
    planes = _planes()
    painter.paint(planes)
    assert planes[0].min() == 100
