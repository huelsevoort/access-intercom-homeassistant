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
        export.fd = 1000 + export.index
        self.kernel.shared[export.fd] = self.sides[export.queue].memories[export.index]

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
        if self.kernel.silent:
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
            planes = chip._planes(pictures.memories[index], line, frame.height)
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
            planes = chip._planes(memory, fmt.planes[0].line, fmt.height)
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
    """The picture processor: a device for what goes in, one for what comes out."""

    def __init__(self, kernel: FakeKernel) -> None:
        self.kernel = kernel
        self.name = "toner"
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
            self.kernel.tone()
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
        export.fd = 2000 + export.index
        self.kernel.shared[export.fd] = self.memories[export.index]

    def queue(self, buffer: chip.FlatBuffer) -> None:
        self.queued.append((buffer.index, buffer.place))

    def take(self, buffer: chip.FlatBuffer) -> None:
        if not self.done:
            raise BlockingIOError
        buffer.index = self.done.popleft()

    def start(self, _kind: bytes) -> None:
        self.on = True

    def set_long(self, controls: chip.LongControls) -> None:
        control = controls.controls[0]
        self.controls[control.id] = ctypes.string_at(control.value, control.size)

    def ready(self) -> int:
        return select.POLLIN if self.done else 0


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
    chip.SET_RATE: "set_rate",
    chip.GET_CONTROL: "get_control",
    chip.SET_CONTROL: "set_control",
    chip.TAKE_EVENT: "take_event",
    chip.SUBSCRIBE: "subscribe",
    chip.GET_SELECTION: "selection",
}


class FakeKernel:
    """Both devices; ``install`` puts them in place of the real calls."""

    def __init__(self) -> None:
        self.decoder = Device("decoder", self)
        self.encoder = Device("encoder", self)
        self.toner_in, self.toner_out = Toner(self), Toner(self)
        self.devices: dict[int, Any] = {
            d.fd: d for d in (self.decoder, self.encoder, self.toner_in, self.toner_out)
        }
        # Tests: the picture processor wants another width.
        self.odd = 0
        self.size = (0, 0)
        self.shared: dict[int, Any] = {}
        self.mapping: list[Any] = []
        # Tests: flags of the next pictures; never answer; refuse this request.
        self.flags: deque[int] = deque()
        self.silent = False
        self.broken: int | None = None

    def tone(self) -> None:
        """Do what was measured on a Pi 4: matrix, rounded down, then curve.

        Before that, the picture gets the size of the result.
        """
        raw, toned = self.toner_in, self.toner_out
        while raw.on and toned.on and raw.queued and toned.queued:
            source, place = raw.queued.popleft()
            target, _ = toned.queued.popleft()
            matrix = struct.unpack("=I18i3i", raw.controls[chip.MATRIX])
            curve = struct.unpack("=I33H33H", raw.controls[chip.CURVE])
            luma = chip._planes(self.shared[place], raw.line, raw.height)[0]
            for row, (old, new) in enumerate(
                zip(
                    chip._planes(self.shared[place], raw.line, raw.height),
                    chip._planes(toned.memories[target], toned.line, toned.height),
                    strict=True,
                )
            ):
                rows, columns = (
                    np.arange(there) * here // there
                    for here, there in (
                        (raw.height, toned.height),
                        (raw.width, toned.width),
                    )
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
            raw.done.append(source)
            toned.done.append(target)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_open, real_poll, kernel = os.open, select.poll, self
        paths = {"/dev/decoder": self.decoder.fd, "/dev/encoder": self.encoder.fd}
        paths["/dev/in"], paths["/dev/out"] = self.toner_in.fd, self.toner_out.fd
        paths["/dev/busy"] = real_open(os.devnull, os.O_RDWR)

        class Poll:
            def __init__(self) -> None:
                self.real = real_poll()
                self.fake: list[tuple[Any, int]] = []

            def register(self, fd: int, events: int) -> None:
                if fd in kernel.devices:
                    self.fake.append((kernel.devices[fd], events))
                else:
                    self.real.register(fd, events)

            def poll(self, timeout: float) -> list[tuple[int, int]]:
                fake = [(d.fd, got) for d, e in self.fake if (got := d.ready() & e)]
                return fake + self.real.poll(0 if fake else timeout)

        def open_(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if path in paths:
                return paths[path]
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_)
        monkeypatch.setattr(select, "poll", Poll)
        monkeypatch.setattr(
            fcntl, "ioctl", lambda fd, r, arg: self.devices[fd].ioctl(r, arg)
        )
        monkeypatch.setattr(
            mmap, "mmap", lambda _fd, _length, offset: self.mapping[offset]
        )
        monkeypatch.setattr(fcntl, "flock", self._lock)
        devices = {
            chip.DECODER: ["/dev/decoder"],
            chip.ENCODER: ["/dev/encoder"],
            chip.TONER_IN: ["/dev/busy", "/dev/in"],
            chip.TONER_OUT: ["/dev/nobody", "/dev/out"],
        }
        monkeypatch.setattr(chip, "find_devices", devices.__getitem__)

    def _lock(self, fd: int, _how: int) -> None:
        """Another live view has the first of the picture processors."""
        if fd != self.toner_in.fd:
            raise BlockingIOError
