"""The kernel's side of the Pi's video chip, with PyAV doing the work.

Stands in for ``ioctl``, ``mmap`` and ``poll`` on the two devices, so the real
program runs against it, from the camera's H.264 to the encoded picture.
"""

from __future__ import annotations

import ctypes
import fcntl
import mmap
import os
import select
import struct
from collections import deque
from collections.abc import Sequence
from fractions import Fraction
from typing import Any

import av
import numpy as np
import pytest
from av.video.frame import PictureType

from custom_components.unifi_access_intercom.hap import chip

# The real one: ``install`` replaces it.
MMAP = mmap.mmap
ALIGN = {chip.CAPTURE: 32, chip.OUTPUT: 64}


class Side:
    """One queue of a device."""

    def __init__(self) -> None:
        self.format = chip.Format()
        self.memories: list[Any] = []
        self.queued: deque[tuple[int, int, int]] = deque()
        self.done: deque[tuple[int, int, int, int]] = deque()
        self.on = False
        self.dmabufs: dict[int, int] = {}


class Device:
    """The decoder or the encoder."""

    def __init__(self, name: str, kernel: FakeKernel) -> None:
        self.name = name
        self.kernel = kernel
        self.fd = os.open(os.devnull, os.O_RDWR)
        self.sides = {chip.CAPTURE: Side(), chip.OUTPUT: Side()}
        self.controls: dict[int, int] = {}
        self.events: deque[int] = deque()
        self.rate = 0
        self.forced = False
        # Tests: it takes pictures, but nothing comes out.
        self.stuck = False
        self.codec: Any = None
        self.frames: deque[Any] = deque()

    # ------------------------------------------------------------ ioctls ---

    def ioctl(self, request: int, arg: Any) -> int:
        if self.kernel.broken == request:
            raise OSError(22, "Invalid argument")
        name = NAMES[request]
        getattr(self, name)(arg)
        if name in ("queue", "start"):
            self.work()
        return 0

    def get_format(self, fmt: chip.Format) -> None:
        ctypes.memmove(
            ctypes.byref(fmt),
            ctypes.byref(self.sides[fmt.queue].format),
            ctypes.sizeof(fmt),
        )

    def set_format(self, fmt: chip.Format) -> None:
        if fmt.fourcc == chip.YU12:
            step = ALIGN[fmt.queue]
            line = max(fmt.planes[0].line, fmt.width)
            fmt.planes[0].line = -(-line // step) * step
            if self.name == "decoder":
                fmt.height = -(-fmt.height // 16) * 16
            fmt.planes[0].size = fmt.planes[0].line * fmt.height * 3 // 2
        ctypes.memmove(
            ctypes.byref(self.sides[fmt.queue].format),
            ctypes.byref(fmt),
            ctypes.sizeof(fmt),
        )

    def request(self, request: chip.Request) -> None:
        side = self.sides[request.queue]
        if request.memory == chip.MMAP:
            size = side.format.planes[0].size
            side.memories = [MMAP(-1, size) for _ in range(request.count)]

    def query(self, buffer: chip.Buffer) -> None:
        side = self.sides[buffer.queue]
        plane = buffer.planes[0]
        plane.length = side.format.planes[0].size
        plane.place = buffer.index
        self.kernel.mapping = side.memories

    def export(self, export: chip.Export) -> None:
        memory = self.sides[export.queue].memories[export.index]
        export.fd = self.kernel.share(memory)

    def queue(self, buffer: chip.Buffer) -> None:
        plane = buffer.planes[0]
        side = self.sides[buffer.queue]
        if buffer.memory == chip.DMABUF:
            side.dmabufs[buffer.index] = plane.place
        ms = buffer.seconds * 1000 + buffer.micros // 1000
        side.queued.append((buffer.index, plane.used, ms))

    def take(self, buffer: chip.Buffer) -> None:
        side = self.sides[buffer.queue]
        if not side.done:
            raise BlockingIOError
        index, used, ms, flags = side.done.popleft()
        buffer.index, buffer.flags = index, flags
        buffer.planes[0].used = used
        buffer.seconds, buffer.micros = ms // 1000, ms % 1000 * 1000

    def start(self, kind: bytes) -> None:
        self.sides[struct.unpack("i", kind)[0]].on = True

    def stop(self, kind: bytes) -> None:
        side = self.sides[struct.unpack("i", kind)[0]]
        side.on = False
        side.queued.clear()
        side.done.clear()

    def set_rate(self, rate: chip.Rate) -> None:
        self.rate = rate.denominator

    def get_control(self, control: chip.Control) -> None:
        control.value = 2

    def set_control(self, control: chip.Control) -> None:
        self.controls[control.id] = control.value
        self.forced |= control.id == chip.FORCE_KEYFRAME

    def take_event(self, event: chip.Event) -> None:
        event.event = self.events.popleft()

    def subscribe(self, _subscription: chip.Subscription) -> None:
        pass

    def selection(self, selection: chip.Selection) -> None:
        selection.width, selection.height = self.kernel.size

    # -------------------------------------------------------------- video ---

    def work(self) -> None:
        if self.kernel.silent or self.stuck:
            return
        if self.name == "decoder":
            self._decode()
        else:
            self._encode()

    def _decode(self) -> None:
        coded, pictures = self.sides[chip.OUTPUT], self.sides[chip.CAPTURE]
        if self.codec is None:
            self.codec = av.CodecContext.create("h264", "r")
        while coded.queued:
            index, used, ms = coded.queued.popleft()
            packet = av.Packet(bytes(coded.memories[index][:used]))
            packet.pts = packet.dts = ms
            self.frames += self.codec.decode(packet)
            coded.done.append((index, 0, ms, 0))
        if self.frames and self.kernel.size == (0, 0):
            frame = self.frames[0]
            self.kernel.size = (frame.width, frame.height)
            fmt = pictures.format
            fmt.queue, fmt.num_planes, fmt.fourcc = chip.CAPTURE, 1, chip.YU12
            fmt.width, fmt.height = frame.width, frame.height
            fmt.planes[0].line = -(-frame.width // 32) * 32
            self.events.append(chip.SOURCE_CHANGE)
        while pictures.on and self.frames and pictures.queued:
            frame = self.frames.popleft()
            index, _, _ = pictures.queued.popleft()
            line = pictures.format.planes[0].line
            planes = chip._planes(pictures.memories[index], frame.height, line)
            for target, plane in zip(planes, frame.planes, strict=True):
                source = np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)
                target[: plane.height, : plane.width] = source[:, : plane.width]
            size = pictures.format.planes[0].size
            flags = self.kernel.flags.popleft() if self.kernel.flags else 0
            pictures.done.append((index, size, frame.pts, flags))

    def _encode(self) -> None:
        pictures, coded = self.sides[chip.OUTPUT], self.sides[chip.CAPTURE]
        while pictures.on and coded.on and pictures.queued and coded.queued:
            index, _, ms = pictures.queued.popleft()
            fmt = pictures.format
            if pictures.memories:
                memory = pictures.memories[index]
            else:
                memory = self.kernel.shared[pictures.dmabufs[index]]
            frame = av.VideoFrame(fmt.width, fmt.height, "yuv420p")
            planes = chip._planes(memory, fmt.height, fmt.planes[0].line)
            for source, plane in zip(planes, frame.planes, strict=True):
                rows = np.zeros((plane.height, plane.line_size), np.uint8)
                rows[:, : plane.width] = source[:, : plane.width]
                plane.update(rows.tobytes())
            frame.pts = ms
            if self.forced:
                frame.pict_type = PictureType.I
                self.forced = False
            pictures.done.append((index, 0, ms, 0))
            for packet in self._encoder(fmt).encode(frame):
                target, _, _ = coded.queued.popleft()
                data = bytes(packet)
                coded.memories[target][: len(data)] = data
                flags = chip.KEYFRAME if packet.is_keyframe else 0
                coded.done.append((target, len(data), ms, flags))

    def _encoder(self, fmt: chip.Format) -> Any:
        if self.codec is None:
            self.codec = av.CodecContext.create("libx264", "w")
            self.codec.width, self.codec.height = fmt.width, fmt.height
            self.codec.pix_fmt = "yuv420p"
            self.codec.time_base = Fraction(1, 1000)
            self.codec.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "forced-idr": "1",
            }
        return self.codec

    def ready(self) -> int:
        coming = 0
        if self.sides[chip.CAPTURE].done:
            coming |= select.POLLIN
        if self.sides[chip.OUTPUT].done:
            coming |= select.POLLOUT
        if self.events:
            coming |= select.POLLPRI
        return coming


class Toner:
    """One device of a picture processor: what goes in, or what comes out."""

    def __init__(self, kernel: FakeKernel, processor: list[Toner], name: str) -> None:
        self.kernel = kernel
        self.processor = processor
        processor.append(self)
        self.name = name
        self.fd = os.open(os.devnull, os.O_RDWR)
        self.size = 0
        self.width = self.line = self.height = 0
        self.memories: list[Any] = []
        self.queued: deque[Any] = deque()
        self.done: deque[int] = deque()
        self.controls: dict[int, bytes] = {}
        self.on = False

    def ioctl(self, request: int, arg: Any) -> int:
        if self.kernel.broken == request and request == chip.SET_LONG_CONTROLS:
            raise OSError(22, "Invalid argument")
        getattr(self, NAMES[request])(arg)
        if NAMES[request] in ("queue", "start"):
            self.kernel.tone(self.processor)
        return 0

    def set_format(self, fmt: chip.FlatFormat) -> None:
        fmt.width += self.kernel.odd
        self.width, self.line, self.height = fmt.width, fmt.line, fmt.height
        self.size = fmt.size = fmt.line * fmt.height * 3 // 2

    def request(self, request: chip.Request) -> None:
        if request.memory == chip.MMAP:
            self.memories = [MMAP(-1, self.size) for _ in range(request.count)]

    def query(self, buffer: chip.FlatBuffer) -> None:
        buffer.length, buffer.place = self.size, buffer.index
        self.kernel.mapping = self.memories

    def export(self, export: chip.Export) -> None:
        export.fd = self.kernel.share(self.memories[export.index])

    def queue(self, buffer: chip.FlatBuffer) -> None:
        shared = buffer.memory == chip.DMABUF
        memory = self.kernel.shared[buffer.place] if shared else None
        self.queued.append((buffer.index, memory))

    def take(self, buffer: chip.FlatBuffer) -> None:
        if not self.done:
            raise BlockingIOError
        buffer.index = self.done.popleft()

    def start(self, _kind: bytes) -> None:
        self.on = True

    def stop(self, _kind: bytes) -> None:
        self.on = False
        self.queued.clear()
        self.done.clear()

    def set_long(self, controls: chip.LongControls) -> None:
        control = controls.controls[0]
        self.controls[control.id] = ctypes.string_at(control.value, control.size)

    def ready(self) -> int:
        return select.POLLIN if self.done else 0

    def make(self, planes: Sequence[Any], raw: Toner) -> None:
        """Do what was measured on a Pi 4: matrix, rounded down, then curve.

        Before that, the picture gets the size of the result.
        """
        target, _ = self.queued.popleft()
        matrix = struct.unpack("=I18i3i", raw.controls[chip.MATRIX])
        curve = struct.unpack("=I33H33H", raw.controls[chip.CURVE])
        luma = planes[0]
        results = chip._planes(self.memories[target], self.height, self.line)
        for row, (old, new) in enumerate(zip(planes, results, strict=True)):
            rows, columns = (
                np.arange(there) * here // there
                for here, there in ((raw.height, self.height), (raw.width, self.width))
            )
            bright = 0
            if row:
                # What the colours get of the brightness.
                bright = matrix[1 + row * 6] / matrix[2 + row * 6] * 8
                bright = bright * luma[rows[::2, None], columns[::2]]
                rows, columns = rows[::2] // 2, columns[::2] // 2
            old = old[rows[:, None], columns]  # noqa: PLW2901
            share = matrix[1 + row * 8] / matrix[2 + row * 8]
            moved = np.floor(old * share * 8 + bright + matrix[19 + row] / 32)
            moved = moved.clip(0, 255)
            bent = np.interp(moved * 257, curve[1:34], curve[34:]) / 257
            new[:, : bent.shape[1]] = bent.astype(np.uint8)
        self.done.append(target)


class Firmware:
    """Says how much memory is free."""

    def __init__(self, kernel: FakeKernel) -> None:
        self.kernel = kernel
        self.fd = os.open(os.devnull, os.O_RDWR)

    def ioctl(self, request: int, message: bytearray) -> int:
        assert request == chip.FIRMWARE_CALL
        size, _, tag, room, *_ = struct.unpack_from("=6I", message)
        assert (size, tag, room) == (len(message), 0x30080, len(message) - 24)
        assert message[24:].startswith(b"get_mem reloc\0")
        message[24:] = self.kernel.free.ljust(room, b"\0")
        return 0


DEVICES = {
    chip.DECODER: ["/dev/fake-decoder"],
    chip.ENCODER: ["/dev/fake-encoder"],
    chip.TONER_IN: ["/dev/fake-0-in", "/dev/fake-1-in"],
    chip.TONER_OUTS[0]: ["/dev/fake-0-out0", "/dev/fake-1-out0"],
    chip.TONER_OUTS[1]: ["/dev/fake-0-out1", "/dev/fake-1-out1"],
}
NAMES = {
    chip.SET_LONG_CONTROLS: "set_long",
    chip.GET_FORMAT: "get_format",
    chip.SET_FORMAT: "set_format",
    chip.REQUEST_BUFFERS: "request",
    chip.QUERY_BUFFER: "query",
    chip.QUEUE_BUFFER: "queue",
    chip.EXPORT_BUFFER: "export",
    chip.TAKE_BUFFER: "take",
    chip.STREAM_ON: "start",
    chip.STREAM_OFF: "stop",
    chip.SET_RATE: "set_rate",
    chip.GET_CONTROL: "get_control",
    chip.SET_CONTROL: "set_control",
    chip.TAKE_EVENT: "take_event",
    chip.SUBSCRIBE: "subscribe",
    chip.GET_SELECTION: "selection",
}


class FakeKernel:
    """All devices; ``install`` puts them in place of the real calls."""

    def __init__(self) -> None:
        self.devices: dict[int, Any] = {}
        # Decoders and encoders in the order in which the program opened them.
        self.opened: dict[str, list[Device]] = {}
        self.processors: dict[str, list[Toner]] = {}
        # Tests: the picture processor wants another width.
        self.odd = 0
        self.size = (0, 0)
        self.shared: dict[int, Any] = {}
        self.mapping: list[Any] = []
        # Tests: flags of the next pictures; never answer; refuse this request.
        self.flags: deque[int] = deque()
        self.silent = False
        self.broken: int | None = None
        # Another of these programs runs; how much memory the firmware has left.
        self.locked = False
        self.free = b""

    @property
    def decoder(self) -> Device:
        """The one decoder."""
        (decoder,) = self.opened["decoder"]
        return decoder

    @property
    def encoder(self) -> Device:
        """The encoder that was opened last."""
        return self.opened["encoder"][-1]

    def share(self, memory: Any) -> int:
        """Return a number for a memory that others may use."""
        fd = 100_000 + len(self.shared)
        self.shared[fd] = memory
        return fd

    def tone(self, processor: list[Toner]) -> None:
        """Make all sizes of the pictures that are there.

        On a Pi 4, nothing comes if only the second size is wanted.
        """
        outs = [each for each in processor if each.name != "in" and each.on]
        if all(each.name != "out0" for each in outs):
            return
        raw = next(each for each in processor if each.name == "in")
        while raw.on and outs and raw.queued and all(out.queued for out in outs):
            source, memory = raw.queued.popleft()
            memory = raw.memories[source] if memory is None else memory
            planes = chip._planes(memory, raw.height, raw.line)
            for out in outs:
                out.make(planes, raw)
            raw.done.append(source)

    def open(self, name: str) -> int:
        """Open a device."""
        device: Any
        if name == "firmware":
            device = Firmware(self)
        elif name in ("decoder", "encoder"):
            device = Device(name, self)
            self.opened.setdefault(name, []).append(device)
        else:
            number, _, name = name.partition("-")
            processor = self.processors.setdefault(number, [])
            device = Toner(self, processor, name)
        self.devices[device.fd] = device
        return int(device.fd)

    def close(self, fd: int) -> None:
        """Close one."""
        if (device := self.devices.pop(fd, None)) and isinstance(device, Toner):
            device.processor.remove(device)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_open, real_close = os.open, os.close

        def open_(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if str(path) == chip.FIRMWARE and self.free:
                return self.open("firmware")
            if str(path).startswith("/dev/fake-"):
                return self.open(str(path).removeprefix("/dev/fake-"))
            return real_open(path, flags, *args, **kwargs)

        def close(fd: int) -> None:
            if fd not in self.shared:
                self.close(fd)
                real_close(fd)

        def lock(_fd: int, _how: int) -> None:
            if self.locked:
                raise BlockingIOError

        monkeypatch.setattr(os, "open", open_)
        monkeypatch.setattr(os, "close", close)
        monkeypatch.setattr(select, "poll", _poll(self, select.poll))
        monkeypatch.setattr(
            fcntl, "ioctl", lambda fd, r, arg: self.devices[fd].ioctl(r, arg)
        )
        monkeypatch.setattr(
            mmap, "mmap", lambda _fd, _length, offset: self.mapping[offset]
        )
        monkeypatch.setattr(fcntl, "flock", lock)
        monkeypatch.setattr(chip, "find_devices", DEVICES.__getitem__)


def _poll(kernel: FakeKernel, real: Any) -> type:
    class Poll:
        """Waits for the devices and for real files."""

        def __init__(self) -> None:
            self.real = real()
            self.fake: list[tuple[Any, int]] = []

        def register(self, fd: int, events: int) -> None:
            if fd in kernel.devices:
                self.fake.append((kernel.devices[fd], events))
            else:
                self.real.register(fd, events)

        def poll(self, timeout: float) -> list[tuple[int, int]]:
            fake = [(d.fd, got) for d, e in self.fake if (got := d.ready() & e)]
            ready: list[tuple[int, int]] = self.real.poll(0 if fake else timeout)
            return fake + ready

    return Poll
