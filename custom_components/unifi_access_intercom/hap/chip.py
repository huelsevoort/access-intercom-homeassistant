"""Info cards and the owner's look in the live view, on a Raspberry Pi's chip.

For either, the video has to be decoded and encoded again. On the processor
that takes more than a core of a Raspberry Pi 4. Its video chip does both, and
here the pictures never leave the chip's memory: this program tells the chip
what to do and writes just the pixels of the cards::

    ffmpeg (camera) -> decoder -> tone and size -> cards -> encoder -> ffmpeg
                                                                    -> ffmpeg
                                  tone and size -> cards -> encoder -> ffmpeg

Tone and size are work for the chip's picture processors, see ``Toner``. So the
video is decoded once and made in every size that somebody watches (``Level``).
It goes to everybody who does (``Audience``): one more costs only the sending.
They come and go while it runs.

The camera sends a keyframe only every 5 s or so. With ``--start`` the video
begins at once instead, with the last keyframe from the video buffer. The chip
then decodes what came since faster than it was taken, until the picture is the
one of now, and goes over to the camera's own video (``Splice``).

The night picture needs filters that the chip does not have. ffmpeg has them, and
gets the pictures from the chip, decoded, smaller and brighter (``--filter``)::

    ffmpeg (camera) -> decoder -> size, tone -> ffmpeg (filters) -> size -> ...

Without that, ffmpeg does all of it on the processor and hands over finished
pictures (``--raw`` alone). It then reads the buffer itself.

It runs as a process of its own (``python -I chip.py``), so it can neither
hold up nor crash Home Assistant, and imports nothing of the integration. The
cards come on stdin (``cards_message``), and so does who watches
(``join_message``). It ends with an error if the chip does not do its part; the
live views then go on without cards.

The chip has little memory of its own, and hangs when that is used up: then only
a restart of the whole computer helps. So there is never more than one decoder,
one of these programs at a time, and no encoder that may not fit. A smaller size
that does not is encoded by the processor instead (``SoftEncoder``).

The chip is driven through V4L2, see "Memory-to-Memory Stateful Video Decoder
Interface" and its encoder counterpart in the Linux kernel documentation.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import json
import math
import mmap
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from fractions import Fraction
from pathlib import Path
from queue import SimpleQueue
from typing import IO, Any, Final, NamedTuple

import numpy as np
from numpy.typing import NDArray

type Plane = NDArray[np.uint8]
type Values = NDArray[np.floating]

DEVICES: Final = Path("/sys/class/video4linux")
DECODER: Final = "bcm2835-codec-decode"
ENCODER: Final = "bcm2835-codec-encode"
# Where its firmware says how much of its own memory is free.
FIRMWARE: Final = "/dev/vcio"
TONER_IN: Final = "bcm2835-isp-output0"
TONER_OUTS: Final = ("bcm2835-isp-capture0", "bcm2835-isp-capture1")

# Pictures the camera may be ahead of the chip before this counts as failed.
# From the buffer come all since the last keyframe at once.
MAX_WAITING: Final = 60
MAX_STORED: Final = 900
# With this many that came but have not left, the video is behind. Then it is
# shown in fast motion: all are decoded, but for the time of a picture shown
# others are left out. On a Pi 4 that makes 74 pictures a second, where showing
# all makes 40. The chip itself takes in many pictures before it works on them,
# so those count as well. Otherwise it works on three or four.
BEHIND: Final = 15
CAUGHT_UP: Final = 3
FAST_GAP_S: Final = 0.06
# The buffer's video and the camera's are the same pictures. Should this many
# of the camera's match none, the next keyframe will do.
UNMATCHED: Final = 90
# The chip answers within a tenth of a second; silence for this long is a hang.
STALL_S: Final = 3.0
# So long a program waits for the one before it, which is just ending.
LOCK_S: Final = 3.0
# Megabytes of the chip's own memory, measured on a Pi 4 with 55 MB free: what
# the camera's decoder takes with a picture processor, what an encoder takes and
# what more for every million pixels (5 MB for 360x480, 9 for 720x960, 15 for
# 960x1280 and 21 for 1200x1600), and what has to be left for everything else.
DECODER_MB: Final = 20
ENCODER_MB: Final = 3
ENCODER_PIXELS_MB: Final = 9
SPARE_MB: Final = 4
# So long the chip may take to give back the memory of what was closed.
GIVE_BACK_S: Final = 0.5
# After the last picture of a video that ends (a test), wait this long for more.
DRAIN_S: Final = 0.5
# What shines through a card is taken from every n-th picture. It is hardly
# visible, and reading the chip's memory is the slow part.
BLEND_EVERY: Final = 15
# Compressed pictures: room for the largest keyframe, and how many at a time.
CODED_SIZE: Final = 1 << 20
CODED_BUFFERS: Final = 6
# Pictures with their new tone, until the encoder is done with them.
TONED_BUFFERS: Final = 6
# An encoder has one or two pictures inside. One that has this many does not keep
# up, so its next picture is left out: it would hold up the other sizes as well,
# and come late.
MOST_INSIDE: Final = 4
# The processor gets fewer, or it would be late all the time once it was slow.
MOST_WAITING: Final = 2
# It is only good for small pictures. Next to the chip's work for 1200x1600, a
# Pi 4 made 6 pictures a second of 960x1280. And it only makes 15 a second: so
# many milliseconds have to be between two of them.
SOFT_PIXELS: Final = 200_000
SOFT_FPS: Final = 15
SOFT_GAP_MS: Final = 50
# Pictures that ffmpeg may have for its filters. If it has more, it does not keep
# up, and the next one is left out instead of coming late.
MOST_FILTERED: Final = 3
# Decoded pictures on their way, on top of what the decoder itself needs.
SPARE_PICTURES: Final = 4
PIPE_SIZE: Final = 1 << 20
_OPEN: Final = os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC
# The chip takes longer for some pictures than for others. They are held back
# for as long as the slowest of the last seconds took, but no longer than this,
# so that they leave as evenly as they were taken.
MAX_HOLD_S: Final = 0.1
# How much of that is given up again with every picture.
HOLD_LESS_S: Final = 0.0005
# How often this program reports on stderr how the video flows, and what such
# a line starts with.
PACE_S: Final = 5.0
PACE: Final = "pace "
# The camera takes its pictures at a steady rate: so many tell which. If the
# next one takes twice as long, less this share, one is missing in between.
USUAL: Final = 15
EARLY: Final = 0.35
# The exit code if the camera's ffmpeg ended without any video.
NO_CAMERA: Final = 3
# Stands for the pipe to which the camera's ffmpeg writes its sound.
SOUND: Final = "pipe:sound"
# Stands for the port here to which a viewer's ffmpeg sends the video.
PORT: Final = "{port}"
HERE: Final = "127.0.0.1"
# The packets of a picture are spread over so many seconds, which is less than
# until the next one. So long is between two lots of them, and at least so many
# go at a time: most pictures are that small and should not wait.
SPREAD_S: Final = 0.025
LOT_S: Final = 0.003
LEAST_PACKETS: Final = 8
# Who sends them gets its turn after this long while the rest of the program is
# busy. Python's usual 5 ms is longer than from one lot to the next.
TURN_S: Final = 0.001
# No packet is larger, and there is room for those of the largest picture. The
# system's limit for that is low, but not for root (SO_RCVBUFFORCE).
PACKET_SIZE: Final = 2048
PACKET_ROOM: Final = 1 << 20
FORCE_ROOM: Final = 33


# ------------------------------------------------------------------ cards ---


class Bitmap(NamedTuple):
    """A drawn card to write into the video; all numbers are even."""

    x: int
    y: int
    width: int
    height: int
    rgba: bytes


_COUNT: Final = struct.Struct("<H")
_PLACE: Final = struct.Struct("<4H")
_NUMBER: Final = struct.Struct("<I")


# Sent instead of cards: the next picture is to be a keyframe.
KEYFRAME_MESSAGE: Final = _COUNT.pack(0xFFFF)
# And from now on, the video is to have this many kbit/s.
_BITRATE_MESSAGE: Final = _COUNT.pack(0xFFFE)
# And this is a dial: its place, its size, and as many pictures of it.
_DIAL_MESSAGE: Final = _COUNT.pack(0xFFFD)
# And somebody watches from now on, or does not any more.
_JOIN_MESSAGE: Final = _COUNT.pack(0xFFFC)
_LEAVE_MESSAGE: Final = _COUNT.pack(0xFFFB)
# The next message is for the pictures of this height.
_LEVEL_MESSAGE: Final = _COUNT.pack(0xFFFA)
# And somebody who watches gets another size.
_MOVE_MESSAGE: Final = _COUNT.pack(0xFFF9)
_MOVE: Final = struct.Struct("<3I")


class Refresh(NamedTuple):
    """The next picture is to be a keyframe."""


class Bitrate(NamedTuple):
    """The bitrate from now on."""

    kbps: int


class Leave(NamedTuple):
    """Somebody does not watch any more."""

    number: int


class Join(NamedTuple):
    """Somebody wants to watch."""

    number: int
    # Pictures of this height, and their bitrate until another one comes.
    height: int
    kbps: int
    # Where the packets of the video go.
    address: str
    port: int
    # The ffmpegs that make these packets (FLV on stdin) and send them to
    # ``PORT`` here, and that send the sound (samples).
    video: Sequence[str]
    sound: Sequence[str]


class Move(NamedTuple):
    """Somebody who watches is to get another size."""

    number: int
    # As in ``Join``.
    height: int
    kbps: int


def bitrate_message(kbps: int) -> bytes:
    """Change the bitrate."""
    return _BITRATE_MESSAGE + _NUMBER.pack(kbps)


def for_level(height: int, message: bytes) -> bytes:
    """Send cards, a dial, a bitrate or a keyframe to pictures of one height."""
    return _LEVEL_MESSAGE + _NUMBER.pack(height) + message


def join_message(join: Join) -> bytes:
    """Let somebody watch from the next picture on."""
    text = json.dumps(join).encode()
    return _JOIN_MESSAGE + _NUMBER.pack(len(text)) + text


def leave_message(number: int) -> bytes:
    """Send nothing more to somebody."""
    return _LEAVE_MESSAGE + _NUMBER.pack(number)


def move_message(move: Move) -> bytes:
    """Send somebody another size, from its next keyframe on."""
    return _MOVE_MESSAGE + _MOVE.pack(*move)


def _read_number(data: bytearray, message: bytes) -> int | None:
    """Take a message with a number off the front, None if it is not all there."""
    end = len(message) + _NUMBER.size
    if len(data) < end:
        return None
    number: int = _NUMBER.unpack_from(data, len(message))[0]
    del data[:end]
    return number


def read_join(data: bytearray) -> Join | None:
    """Take a ``join_message`` off the front, None if it is not all there."""
    start = len(_JOIN_MESSAGE) + _NUMBER.size
    if len(data) < start:
        return None
    (size,) = _NUMBER.unpack_from(data, len(_JOIN_MESSAGE))
    if len(data) < start + size:
        return None
    join = Join(*json.loads(data[start : start + size]))
    del data[: start + size]
    return join


def cards_message(cards: Sequence[Bitmap]) -> bytes:
    """Pack the cards that are shown from now on."""
    parts = [_COUNT.pack(len(cards))]
    for card in cards:
        parts += [_PLACE.pack(*card[:4]), card.rgba]
    return b"".join(parts)


def read_cards(data: bytearray) -> list[Bitmap] | None:
    """Take one message off the front of ``data``; None if it is not whole."""
    if len(data) < _COUNT.size:
        return None
    (count,) = _COUNT.unpack_from(data)
    at = _COUNT.size
    cards = []
    for _ in range(count):
        if len(data) < at + _PLACE.size:
            return None
        x, y, width, height = _PLACE.unpack_from(data, at)
        at += _PLACE.size
        end = at + width * height * 4
        if len(data) < end:
            return None
        cards.append(Bitmap(x, y, width, height, bytes(data[at:end])))
        at = end
    del data[:at]
    return cards


class Dial(NamedTuple):
    """Something that turns with every picture; all numbers are even."""

    x: int
    y: int
    size: int
    # What it looks like, one after the other: brightness and the two colours.
    turns: list[tuple[Plane, ...]]


def dial_message(x: int, y: int, turns: Sequence[NDArray[np.uint8]]) -> bytes:
    """Pack a dial that is shown from now on; ``turns`` are its RGB pictures.

    Working out their colours takes a while, so that is done here and not
    between two pictures of the video.
    """
    parts = [_DIAL_MESSAGE, _PLACE.pack(x, y, len(turns[0]), len(turns))]
    for turn in turns:
        for plane, (weights, black) in enumerate(_TO_YUV):
            value = turn.astype(np.float32) @ np.array(weights, np.float32) + black
            shown = np.rint(_halved(value) if plane else value)
            parts.append(shown.astype(np.uint8).tobytes())
    return b"".join(parts)


def read_dial(data: bytearray) -> Dial | None:
    """Take a dial off the front of ``data``; None if it is not whole."""
    at = len(_DIAL_MESSAGE) + _PLACE.size
    if len(data) < at:
        return None
    x, y, size, count = _PLACE.unpack_from(data, len(_DIAL_MESSAGE))
    end = at + count * size * size * 3 // 2
    if len(data) < end:
        return None
    one = size * size * 3 // 2
    shown = memoryview(bytes(data[at:end]))
    del data[:end]
    turns = [_planes(shown[i * one :][:one], size, size) for i in range(count)]
    return Dial(x, y, size, turns)


type Message = Join | Move | Leave | Refresh | Bitrate | Dial | list[Bitmap]


def _plain(
    start: bytes, layout: struct.Struct, kind: Callable[..., Message]
) -> Callable[[bytearray], Message | None]:
    """Return what takes a message of numbers off the front, as those above do."""

    def read(data: bytearray) -> Message | None:
        end = len(start) + layout.size
        if len(data) < end:
            return None
        message = kind(*layout.unpack_from(data, len(start)))
        del data[:end]
        return message

    return read


_READERS: Final[dict[bytes, Callable[[bytearray], Message | None]]] = {
    KEYFRAME_MESSAGE: _plain(KEYFRAME_MESSAGE, struct.Struct(""), Refresh),
    _BITRATE_MESSAGE: _plain(_BITRATE_MESSAGE, _NUMBER, Bitrate),
    _LEAVE_MESSAGE: _plain(_LEAVE_MESSAGE, _NUMBER, Leave),
    _MOVE_MESSAGE: _plain(_MOVE_MESSAGE, _MOVE, Move),
    _JOIN_MESSAGE: read_join,
    _DIAL_MESSAGE: read_dial,
}


class Messages:
    """What Home Assistant says while the video runs, and for which height."""

    def __init__(self, source: IO[bytes]) -> None:
        """Read nothing yet."""
        self.fileno = source.fileno()
        self._data = bytearray()
        self._waiting: deque[tuple[int, Message]] = deque()
        self._height: int | None = None

    def read(self) -> int:
        """Take what is there, or wait for it; return how much that was."""
        block = os.read(self.fileno, PIPE_SIZE)
        self._data += block
        while self._data:
            if self._height is None and self._data.startswith(_LEVEL_MESSAGE):
                self._height = _read_number(self._data, _LEVEL_MESSAGE)
                if self._height is None:
                    break
                continue
            if (message := self._next()) is None:
                break
            self._waiting.append((self._height or 0, message))
            self._height = None
        return len(block)

    def _next(self) -> Message | None:
        for start, read in _READERS.items():
            if self._data.startswith(start):
                return read(self._data)
        return read_cards(self._data)

    def __iter__(self) -> Iterator[tuple[int, Message]]:
        """Go through what was said, once."""
        while self._waiting:
            yield self._waiting.popleft()


# BT.709 with limited range, as the Intercom's video has it: weights of R, G
# and B, and the value of black.
_TO_YUV: Final = (
    ((0.1826, 0.6142, 0.0620), 16.0),
    ((-0.1006, -0.3386, 0.4392), 128.0),
    ((0.4392, -0.3989, -0.0403), 128.0),
)


class _Patch:
    """One card in one plane (brightness or a colour) of the video."""

    def __init__(self, at: tuple[slice, slice], value: Values, alpha: Values) -> None:
        self.at = at
        # Whole numbers, 256 for "all of it", take less than half the time of
        # fractions. What rounding does to the share of the video is made up for
        # at medium brightness, so the result is never off by a whole step.
        through = np.rint((1 - alpha) * 256)
        over = (value * alpha + 128 * (1 - alpha)) * 256 - 128 * through
        self._through = through.astype(np.uint16)
        self._over = np.rint(over + 128).astype(np.uint16)
        self._mixed = np.zeros(value.shape, np.uint16)
        self._drawn: Plane = np.zeros(value.shape, np.uint8)
        # Only the four rounded corners need a mask, everything else is copied.
        visible = alpha > 0
        top, bottom = _span(visible.all(axis=1))
        ends = np.concatenate((visible[:top], visible[bottom:]))
        left, right = _span(ends.all(axis=0))
        self._solid = [
            (slice(top, bottom), slice(None)),
            (slice(0, top), slice(left, right)),
            (slice(bottom, None), slice(left, right)),
        ]
        self._corners = [
            ((rows, columns), visible[rows, columns])
            for rows in (slice(0, top), slice(bottom, None))
            for columns in (slice(0, left), slice(right, None))
        ]

    def blend(self, plane: Plane) -> None:
        """Work out how the card looks over this picture."""
        drawn, mixed = self._drawn, self._mixed
        # In one go: reading the chip's memory byte by byte is slow.
        np.copyto(drawn, plane[self.at])
        np.multiply(drawn, self._through, out=mixed)
        mixed += self._over
        mixed >>= 8
        np.copyto(drawn, mixed, casting="unsafe")

    def write(self, plane: Plane) -> None:
        """Write the card as last worked out."""
        target, drawn = plane[self.at], self._drawn
        for part in self._solid:
            target[part] = drawn[part]
        for part, visible in self._corners:
            np.copyto(target[part], drawn[part], where=visible)


def _span(full: NDArray[np.bool] | np.bool) -> tuple[int, int]:
    """Return where the full rows or columns start and end."""
    at = np.flatnonzero(full)
    return (int(at[0]), int(at[-1]) + 1) if at.size else (0, 0)


class Beat:
    """Counts the time of a video in steps of a 30th of a second.

    With 30 pictures a second each one is a step further, also if the camera
    took it a little early or late. Where one is missing, it is two.
    """

    _STEP_MS: Final = 1000 / 30

    def __init__(self) -> None:
        """Start with the first picture."""
        self._at: float | None = None
        self._count = 0

    def next(self, ms: int) -> int:
        """Return how far the picture of this time is."""
        if self._at is None:
            self._at = ms
            return 0
        steps = max(1, round((ms - self._at) / self._STEP_MS))
        self._count += steps
        self._at += steps * self._STEP_MS
        # What is left over is half the camera's unrest, half a different rate.
        self._at += (ms - self._at) / 2
        return self._count


class Painter:
    """Writes the cards into pictures of one size."""

    def __init__(self) -> None:
        """Start without cards."""
        self._patches: list[tuple[int, _Patch]] = []
        self._count = 0
        self._dial: Dial | None = None
        self._beat = Beat()

    def turn(self, dial: Dial) -> None:
        """Show a dial from the next picture on."""
        self._dial = dial

    def load(self, cards: Iterable[Bitmap], width: int, height: int) -> None:
        """Take new cards; what is outside of the picture is left out."""
        self._patches = []
        self._count = 0
        for card in cards:
            shape = (card.height, card.width, 4)
            rgba = np.frombuffer(card.rgba, np.uint8).reshape(shape)
            rgba = rgba[: max(0, height - card.y), : max(0, width - card.x)]
            if rgba.size:
                self._add(card.x, card.y, rgba.astype(np.float32))

    def _add(self, x: int, y: int, rgba: Values) -> None:
        colour = rgba[..., :3]
        alpha: Values = rgba[..., 3] / 255
        share: Values
        for plane, (weights, black) in enumerate(_TO_YUV):
            value = colour @ np.array(weights, np.float32) + black
            left, top = x, y
            share = alpha
            if plane:  # colours have half the size
                left, top = x // 2, y // 2
                share = _halved(alpha)
                value = _halved(value * alpha) / np.maximum(share, 1e-6)
            rows = slice(top, top + share.shape[0])
            columns = slice(left, left + share.shape[1])
            self._patches.append((plane, _Patch((rows, columns), value, share)))

    def paint(self, planes: Sequence[Plane], ms: int) -> None:
        """Write the cards into the picture of a time."""
        blend = self._count % BLEND_EVERY == 0
        self._count += 1
        for plane, patch in self._patches:
            if blend:
                patch.blend(planes[plane])
            patch.write(planes[plane])
        position = self._beat.next(ms)
        if (dial := self._dial) is None:
            return
        x, y, size = dial[:3]
        if y + size > planes[0].shape[0] or x + size > planes[0].shape[1]:
            return
        for index, turn in enumerate(dial.turns[position % len(dial.turns)]):
            half = 2 if index else 1
            rows = slice(y // half, (y + size) // half)
            planes[index][rows, x // half : (x + size) // half] = turn


def _halved(values: Values) -> Values:
    height, width = values.shape
    mean: Values = values.reshape(height // 2, 2, width // 2, 2).mean(axis=(1, 3))
    return mean


# -------------------------------------------------------------- ffmpeg's end ---
#
# FLV between ffmpeg and here: every picture comes in one piece with its size
# and time in front. Raw H.264 would show the end of a picture only when the
# next one starts, and has no times.

START_CODE: Final = b"\0\0\0\1"
_FLV_HEADER: Final = b"FLV\1\1\0\0\0\x09\0\0\0\0"
_FLV_VIDEO: Final = 9
_FLV_TAG: Final = 11
_AVC_KEY: Final = 0x17
_AVC_INTER: Final = 0x27
_SPS: Final = 7
_PPS: Final = 8


class Coded(NamedTuple):
    """A compressed picture (Annex B)."""

    ms: int
    key: bool
    data: bytes | memoryview


class RawReader:
    """Takes finished pictures that ffmpeg writes one after the other."""

    def __init__(self, width: int, height: int, fps: int) -> None:
        """Expect the first one."""
        self._data = memoryview(bytearray(width * height * 3 // 2))
        self._end = 0
        self._count = 0
        self._fps = fps
        # When the first one was there.
        self._began: float | None = None

    @property
    def room(self) -> memoryview:
        """Where the next block goes."""
        return self._data[self._end :]

    def feed(self, count: int) -> Iterator[Coded]:
        """Take the bytes now in ``room`` and yield the picture if it is complete.

        It is only good until the next block. Nothing says when it was taken, but
        ffmpeg makes so many a second. Where some are missing, the time goes on.
        """
        self._end += count
        if self._end == len(self._data):
            self._end = 0
            now = time.monotonic()
            if self._began is None:
                self._began = now
            passed = int((now - self._began) * self._fps)
            if passed > self._count + 1:
                self._count = passed
            yield Coded(self._count * 1000 // self._fps, key=True, data=self._data)
            self._count += 1


class FlvReader:
    """Takes the pictures out of ffmpeg's FLV, without copying them."""

    def __init__(self) -> None:
        """Expect the file header first."""
        self._data = memoryview(bytearray(2 * CODED_SIZE + PIPE_SIZE))
        self._start = self._end = 0
        self._at_start = True
        self._headers = b""

    @property
    def room(self) -> memoryview:
        """Where the next block goes."""
        if self._start and len(self._data) - self._end < PIPE_SIZE:
            rest = bytes(self._data[self._start : self._end])
            self._data[: len(rest)] = rest
            self._start, self._end = 0, len(rest)
        return self._data[self._end :]

    def feed(self, count: int) -> Iterator[Coded]:
        """Take the bytes now in ``room`` and yield the pictures that are complete.

        A picture is only good until the next one is asked for.
        """
        self._end += count
        if self._at_start:
            if self._end < len(_FLV_HEADER):
                return
            if bytes(self._data[:3]) != b"FLV":
                msg = "ffmpeg sent no FLV"
                raise ValueError(msg)
            self._start = len(_FLV_HEADER)
            self._at_start = False
        while (at := self._start + _FLV_TAG) <= self._end:
            size = int.from_bytes(self._data[self._start + 1 : self._start + 4])
            if size > CODED_SIZE:
                msg = "a picture is too large for the video chip"
                raise ChipError(msg)
            if at + size + 4 > self._end:
                return
            tag, self._start = self._data[self._start : at + size], at + size + 4
            if (coded := self._picture(tag)) is not None:
                yield coded
        if self._start == self._end:
            self._start = self._end = 0

    def _picture(self, tag: memoryview) -> Coded | None:
        if tag[0] != _FLV_VIDEO:
            return None
        frame, kind = tag[_FLV_TAG], tag[_FLV_TAG + 1]
        body = tag[_FLV_TAG + 5 :]
        if kind == 0:
            self._headers = _headers(bytes(body))
        if kind != 1:
            return None
        # A length is in front of every part; a start code is as long.
        at = 0
        while at < len(body):
            size = int.from_bytes(body[at : at + 4])
            body[at : at + 4] = START_CODE
            at += 4 + size
        # When to decode it, and how much later to show it.
        ms = int.from_bytes(tag[4:7]) | tag[7] << 24
        ms += int.from_bytes(tag[_FLV_TAG + 2 : _FLV_TAG + 5], signed=True)
        if frame >> 4 == 1:
            return Coded(ms, key=True, data=self._headers + body)
        return Coded(ms, key=False, data=body)


def _headers(avcc: bytes) -> bytes:
    """Return the SPS and PPS of an AVCDecoderConfigurationRecord as Annex B."""
    out = b""
    at = 5
    for mask in (0x1F, 0xFF):
        count = avcc[at] & mask
        at += 1
        for _ in range(count):
            size = int.from_bytes(avcc[at : at + 2])
            out += START_CODE + avcc[at + 2 : at + 2 + size]
            at += 2 + size
    return out


class FlvWriter:
    """Wraps the encoder's pictures for ffmpeg.

    Every keyframe keeps its SPS and PPS, because another encoder may take over in
    the middle of the video: ffmpeg would go on with those of the file header.
    """

    def __init__(self) -> None:
        """Start with the file header."""
        self._began = False

    def wrap(self, coded: Coded) -> list[bytes | memoryview]:
        """Return a picture as FLV, in parts; nothing before the first keyframe."""
        if not coded.key and coded.data[:4] == START_CODE:
            if not self._began:
                return []
            # The rest is one piece: ffmpeg finds further start codes itself.
            size = len(coded.data) - 4
            head = bytes((_AVC_INTER, 1, 0, 0, 0)) + size.to_bytes(4)
            return _tag(coded.ms, head, coded.data[4:])
        nals = [nal for nal in _split(bytes(coded.data)) if nal]
        headers = {nal[0] & 0x1F: nal for nal in nals if nal[0] & 0x1F in (_SPS, _PPS)}
        out: list[bytes | memoryview] = []
        if len(headers) == 2 and not self._began:  # noqa: PLR2004 - SPS and PPS
            sps, pps = headers[_SPS], headers[_PPS]
            config = b"\1" + sps[1:4] + b"\xff\xe1" + len(sps).to_bytes(2) + sps
            config += b"\1" + len(pps).to_bytes(2) + pps
            out = [_FLV_HEADER]
            out += _tag(coded.ms, bytes((_AVC_KEY, 0, 0, 0, 0)), config)
            self._began = True
        if not self._began:
            return []
        body = b"".join(len(nal).to_bytes(4) + nal for nal in nals)
        frame = _AVC_KEY if coded.key else _AVC_INTER
        return out + _tag(coded.ms, bytes((frame, 1, 0, 0, 0)), body)


def _split(data: bytes) -> list[bytes]:
    """Split Annex B at its start codes (three or four bytes)."""
    return [nal.removesuffix(b"\0") for nal in data.split(START_CODE[1:])]


def _tag(ms: int, head: bytes, body: bytes | memoryview) -> list[bytes | memoryview]:
    size = len(head) + len(body)
    tag = bytes((_FLV_VIDEO,)) + size.to_bytes(3)
    tag += (ms & 0xFFFFFF).to_bytes(3) + bytes((ms >> 24 & 0xFF, 0, 0, 0))
    return [tag + head, body, (_FLV_TAG + size).to_bytes(4)]


# ------------------------------------------------- start from the buffer ---

TS_PACKET: Final = 188
_TS_HEADER: Final = 4
_TS_CLOCK: Final = 90  # per millisecond
_TS_TIMES: Final = 1 << 33


class TsReader:
    """Takes the pictures out of the video buffer's MPEG-TS (``prebuffer.py``)."""

    def __init__(self) -> None:
        """Expect a packet boundary."""
        self._rest = b""
        self._parts: list[bytes] = []
        self._ms = 0
        self._key = False
        self._first: int | None = None

    def feed(self, block: bytes) -> Iterator[Coded]:
        """Yield the pictures that are complete: another one started after them."""
        data = self._rest + block
        whole = len(data) - len(data) % TS_PACKET
        self._rest = data[whole:]
        for at in range(0, whole, TS_PACKET):
            if data[at + 1] & 0x1F != 1 or data[at + 2]:
                continue  # sound or a table; the video is 0x100
            start = at + _TS_HEADER
            extra = data[at + 3] & 0x20
            if extra:
                start += 1 + data[start]
            if data[at + 1] & 0x40:
                if self._parts:
                    yield Coded(self._ms, self._key, b"".join(self._parts))
                self._parts = []
                self._key = bool(extra and data[at + 5] & 0x40)
                self._ms = self._time(data[start + 9 : start + 14])
                start += 9 + data[start + 8]
            self._parts.append(data[start : at + TS_PACKET])

    def _time(self, pts: bytes) -> int:
        """Return the milliseconds since the first picture."""
        at = (pts[0] >> 1 & 7) << 30 | pts[1] << 22 | pts[2] >> 1 << 15
        at |= pts[3] << 7 | pts[4] >> 1
        if self._first is None:
            self._first = at
        return (at - self._first) % _TS_TIMES // _TS_CLOCK


class Splice:
    """Goes from the buffer's video over to the camera's, picture by picture.

    Home Assistant hands on what is in the buffer, a few times a second and
    only when it is not busy. So the camera's own video takes over as soon as
    it is there. Both are the same stream, so there is a picture that is in
    both: from there on nothing is missing and nothing comes twice.
    """

    def __init__(self) -> None:
        """Start with the buffer."""
        self.done = False
        # Pictures of the buffer, and pictures of the camera without a match.
        self._shown: dict[int, int] = {}
        self._camera: dict[int, Coded] = {}
        self._last = 0
        # From the camera's times to the buffer's.
        self._shift = 0

    def buffer(self, coded: Coded) -> Iterator[Coded]:
        """Take a picture of the buffer, yield what is to be shown."""
        if self.done:
            return
        yield coded
        mark = self._mark(coded)
        self._shown[mark] = self._last = coded.ms
        if other := self._camera.get(mark):
            after = list(self._camera).index(mark) + 1
            yield from self._go_over(after, coded.ms - other.ms)

    def camera(self, coded: Coded) -> Iterator[Coded]:
        """Take a picture of the camera, yield what is to be shown."""
        if self._shown and (shown := self._shown.get(self._mark(coded))) is not None:
            self._shift = shown - coded.ms
            self.done = True
            self._camera.clear()
            return
        if self.done:
            self._shown.clear()
            yield coded._replace(ms=coded.ms + self._shift)
            return
        self._camera[self._mark(coded)] = coded._replace(data=bytes(coded.data))
        if len(self._camera) >= UNMATCHED:
            keys = [(i, c.ms) for i, c in enumerate(self._camera.values()) if c.key]
            if keys:
                index, ms = keys[-1]
                after = self._last + round(1000 * FAST_GAP_S)
                yield from self._go_over(index, after - ms)

    @staticmethod
    def _mark(coded: Coded) -> int:
        """Return what a picture is known by: its last part, which has its number.

        What comes before that is not the same on both ways, and the end alone is
        the same for many pictures of something that hardly moves.
        """
        data = bytes(coded.data)
        return hash(data[data.rfind(START_CODE[1:]) :])

    def _go_over(self, index: int, shift: int) -> Iterator[Coded]:
        """Go on with the camera's pictures from this one on."""
        self._shift = shift
        self.done = True
        self._shown.clear()
        for coded in list(self._camera.values())[index:]:
            yield coded._replace(ms=coded.ms + shift)
        self._camera.clear()


# ------------------------------------------------------------------- V4L2 ---

# Coded data goes into the decoder's OUTPUT queue and pictures come out of its
# CAPTURE queue; the encoder takes and gives them the other way round.
CAPTURE: Final = 9
OUTPUT: Final = 10
# The picture processor has the older kind of queues, one device for each.
FLAT_CAPTURE: Final = 1
FLAT_OUTPUT: Final = 2
MMAP: Final = 1
DMABUF: Final = 4
H264: Final = int.from_bytes(b"H264", "little")
YU12: Final = int.from_bytes(b"YU12", "little")
KEYFRAME: Final = 0x8
BROKEN: Final = 0x40
SOURCE_CHANGE: Final = 5
REC709: Final = 3
# The encoder wants lines of a multiple of this many bytes.
LINE_ALIGN: Final = 64

_CONTROL: Final = 0x990900
BITRATE: Final = _CONTROL + 207
REPEAT_HEADERS: Final = _CONTROL + 226
FORCE_KEYFRAME: Final = _CONTROL + 229
KEY_PERIOD: Final = _CONTROL + 358
LEVEL: Final = _CONTROL + 359
LEVEL_4: Final = 11
PROFILE: Final = _CONTROL + 363
HIGH: Final = 4
MIN_PICTURES: Final = 0x980927
_TONER_CONTROL: Final = 0x980900 + 0x10E0
MATRIX: Final = _TONER_CONTROL + 1
CURVE: Final = _TONER_CONTROL + 5


class PlaneFormat(ctypes.Structure):
    """``v4l2_plane_pix_format``."""

    _fields_ = (
        ("size", ctypes.c_uint32),
        ("line", ctypes.c_uint32),
        ("reserved", ctypes.c_uint16 * 6),
    )


class Format(ctypes.Structure):
    """``v4l2_format`` with ``v4l2_pix_format_mplane``."""

    _fields_ = (
        ("queue", ctypes.c_uint32),
        ("pad", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("fourcc", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("planes", PlaneFormat * 8),
        ("num_planes", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 19),
    )


class FlatFormat(ctypes.Structure):
    """``v4l2_format`` with ``v4l2_pix_format``."""

    _fields_ = (
        ("queue", ctypes.c_uint32),
        ("pad", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("fourcc", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("line", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("reserved", ctypes.c_uint8 * 172),
    )


class Request(ctypes.Structure):
    """``v4l2_requestbuffers``."""

    _fields_ = (
        ("count", ctypes.c_uint32),
        ("queue", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 2),
    )


class BufferPlane(ctypes.Structure):
    """``v4l2_plane``."""

    _fields_ = (
        ("used", ctypes.c_uint32),
        ("length", ctypes.c_uint32),
        # An offset for mmap or a dmabuf, by the kind of memory.
        ("place", ctypes.c_uint64),
        ("reserved", ctypes.c_uint32 * 12),
    )


class Buffer(ctypes.Structure):
    """``v4l2_buffer``."""

    _fields_ = (
        ("index", ctypes.c_uint32),
        ("queue", ctypes.c_uint32),
        ("used", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("pad", ctypes.c_uint32),
        ("seconds", ctypes.c_int64),
        ("micros", ctypes.c_int64),
        ("timecode", ctypes.c_uint32 * 4),
        ("sequence", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("planes", ctypes.POINTER(BufferPlane)),
        ("length", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    )


class FlatBuffer(ctypes.Structure):
    """``v4l2_buffer`` of a queue without planes: it has their fields itself."""

    _fields_ = tuple(
        ("place", ctypes.c_uint64) if name == "planes" else (name, kind)
        for name, kind in Buffer._fields_
    )


class Export(ctypes.Structure):
    """``v4l2_exportbuffer``."""

    _fields_ = (
        ("queue", ctypes.c_uint32),
        ("index", ctypes.c_uint32),
        ("plane", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("fd", ctypes.c_int32),
        ("reserved", ctypes.c_uint32 * 11),
    )


class Rate(ctypes.Structure):
    """``v4l2_streamparm``: the time per picture as a fraction."""

    _fields_ = (
        ("queue", ctypes.c_uint32),
        ("capability", ctypes.c_uint32),
        ("mode", ctypes.c_uint32),
        ("numerator", ctypes.c_uint32),
        ("denominator", ctypes.c_uint32),
        ("reserved", ctypes.c_uint8 * 184),
    )


class Control(ctypes.Structure):
    """``v4l2_control``."""

    _fields_ = (("id", ctypes.c_uint32), ("value", ctypes.c_int32))


class LongControl(ctypes.Structure):
    """``v4l2_ext_control`` with a value that is a structure."""

    _layout_ = "ms"
    _pack_ = 1
    _fields_ = (
        ("id", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("value", ctypes.c_uint64),
    )


class LongControls(ctypes.Structure):
    """``v4l2_ext_controls``."""

    _fields_ = (
        ("which", ctypes.c_uint32),
        ("count", ctypes.c_uint32),
        ("error", ctypes.c_uint32),
        ("fd", ctypes.c_int32),
        ("reserved", ctypes.c_uint32),
        ("controls", ctypes.POINTER(LongControl)),
    )


class Selection(ctypes.Structure):
    """``v4l2_selection``."""

    _fields_ = (
        ("queue", ctypes.c_uint32),
        ("target", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 9),
    )


class Subscription(ctypes.Structure):
    """``v4l2_event_subscription``."""

    _fields_ = (
        ("event", ctypes.c_uint32),
        ("id", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 5),
    )


class Event(ctypes.Structure):
    """``v4l2_event``."""

    _fields_ = (
        ("event", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("rest", ctypes.c_uint64 * 16),
    )


def _iowr(number: int, kind: type[ctypes._CData], direction: int = 3) -> int:
    return direction << 30 | ctypes.sizeof(kind) << 16 | ord("V") << 8 | number


GET_FORMAT: Final = _iowr(4, Format)
SET_FORMAT: Final = _iowr(5, Format)
REQUEST_BUFFERS: Final = _iowr(8, Request)
QUERY_BUFFER: Final = _iowr(9, Buffer)
QUEUE_BUFFER: Final = _iowr(15, Buffer)
EXPORT_BUFFER: Final = _iowr(16, Export)
TAKE_BUFFER: Final = _iowr(17, Buffer)
STREAM_ON: Final = _iowr(18, ctypes.c_int, 1)
STREAM_OFF: Final = _iowr(19, ctypes.c_int, 1)
SET_RATE: Final = _iowr(22, Rate)
GET_CONTROL: Final = _iowr(27, Control)
SET_CONTROL: Final = _iowr(28, Control)
SET_LONG_CONTROLS: Final = _iowr(72, LongControls)
TAKE_EVENT: Final = _iowr(89, Event, 2)
SUBSCRIBE: Final = _iowr(90, Subscription, 1)
GET_SELECTION: Final = _iowr(94, Selection)
# What the firmware is asked through its own device, and the tag for a command.
FIRMWARE_CALL: Final = 3 << 30 | ctypes.sizeof(ctypes.c_void_p) << 16 | 100 << 8
_COMMAND: Final = 0x00030080
VISIBLE: Final = 0x100  # V4L2_SEL_TGT_COMPOSE


class Done(NamedTuple):
    """A buffer the chip has finished with."""

    buffer: int
    used: int
    ms: int
    flags: int


class Queue:
    """One side of a decoder or encoder: buffers go in and come back."""

    def __init__(self, fd: int, kind: int, memory: int = MMAP) -> None:
        """``kind`` is ``CAPTURE`` or ``OUTPUT``, or the flat one of either."""
        self._fd = fd
        self._kind = kind
        self._memory = memory
        self.count = 0
        self.queued = 0
        self.maps: list[memoryview] = []
        # One for all calls: they are many, and the chip copies it.
        self._plane: BufferPlane | FlatBuffer
        self._buffer: Buffer | FlatBuffer
        if kind in (FLAT_CAPTURE, FLAT_OUTPUT):
            self._plane = self._buffer = FlatBuffer(queue=kind, memory=memory)
        else:
            self._plane = plane = BufferPlane()
            self._buffer = Buffer(
                queue=kind, memory=memory, planes=ctypes.pointer(plane), length=1
            )

    def format(self) -> Format:
        """Return the current format."""
        fmt = Format(queue=self._kind)
        fcntl.ioctl(self._fd, GET_FORMAT, fmt)
        return fmt

    def set_format(
        self,
        fourcc: int,
        *,
        width: int = 0,
        height: int = 0,
        line: int = 0,
        size: int = 0,
    ) -> Format:
        """Ask for a format; return what the chip makes of it."""
        fmt = Format(
            queue=self._kind, width=width, height=height, fourcc=fourcc, num_planes=1
        )
        fmt.field = 1  # progressive
        fmt.planes[0].line = line
        fmt.planes[0].size = size
        fcntl.ioctl(self._fd, SET_FORMAT, fmt)
        return fmt

    def set_flat_format(self, width: int, height: int, line: int) -> int:
        """Ask for pictures of this size; return how many bytes they have."""
        fmt = FlatFormat(
            queue=self._kind, width=width, height=height, fourcc=YU12, line=line
        )
        fmt.field, fmt.colorspace = 1, REC709
        fcntl.ioctl(self._fd, SET_FORMAT, fmt)
        if (fmt.fourcc, fmt.width, fmt.height, fmt.line) != (YU12, width, height, line):
            msg = f"the picture processor does not take {width}x{height}"
            raise ChipError(msg)
        return int(fmt.size)

    def allocate(self, count: int) -> None:
        """Get buffers and map them, unless they are another queue's."""
        request = Request(count=count, queue=self._kind, memory=self._memory)
        fcntl.ioctl(self._fd, REQUEST_BUFFERS, request)
        self.count = request.count
        if self._memory != MMAP:
            return
        for index in range(self.count):
            self._buffer.index = index
            fcntl.ioctl(self._fd, QUERY_BUFFER, self._buffer)
            size, offset = self._plane.length, self._plane.place & 0xFFFFFFFF
            self.maps.append(memoryview(mmap.mmap(self._fd, size, offset=offset)))

    def export(self, index: int) -> int:
        """Return a dmabuf of a buffer, for the other half of the chip."""
        export = Export(queue=self._kind, index=index, flags=os.O_CLOEXEC | os.O_RDWR)
        fcntl.ioctl(self._fd, EXPORT_BUFFER, export)
        return int(export.fd)

    def start(self) -> None:
        """Let the chip use the queue."""
        fcntl.ioctl(self._fd, STREAM_ON, struct.pack("i", self._kind))

    def stop(self) -> None:
        """Take the queue back from the chip, with all its buffers."""
        fcntl.ioctl(self._fd, STREAM_OFF, struct.pack("i", self._kind))
        self.queued = 0

    def put(
        self, index: int, used: int = 0, ms: int = 0, *, dmabuf: int = 0, size: int = 0
    ) -> None:
        """Hand a buffer to the chip."""
        plane, buffer = self._plane, self._buffer
        plane.used, plane.length, plane.place = used, size, dmabuf
        buffer.index, buffer.flags, buffer.field = index, 0, 1
        buffer.seconds, buffer.micros = ms // 1000, ms % 1000 * 1000
        fcntl.ioctl(self._fd, QUEUE_BUFFER, buffer)
        self.queued += 1

    def take(self) -> Done | None:
        """Take back a buffer that the chip has finished with, None without one."""
        buffer = self._buffer
        try:
            fcntl.ioctl(self._fd, TAKE_BUFFER, buffer)
        except BlockingIOError:
            return None
        self.queued -= 1
        ms = buffer.seconds * 1000 + (buffer.micros + 500) // 1000
        return Done(buffer.index, self._plane.used, ms, buffer.flags)


def find_devices(name: str, root: Path = DEVICES) -> list[str]:
    """Return the device files of a part of the chip, none without the chip."""
    entries = [path.parent.name for path in root.glob("video*/name")]
    return [
        f"/dev/{entry}"
        for entry in sorted(entries, key=lambda entry: int(entry[len("video") :]))
        if (root / entry / "name").read_text().strip() == name
    ]


def toners() -> list[tuple[str, ...]]:
    """Return the devices of each of the chip's picture processors.

    One takes the pictures and two give results; the second may not be larger
    than the first. A Pi 4 has two such processors.
    """
    parts = (find_devices(name) for name in (TONER_IN, *TONER_OUTS))
    return list(zip(*parts, strict=False))


def free_mb() -> int | None:
    """Return how much of the chip's own memory is free, None if it won't say."""
    command = b"get_mem reloc"
    room = 64
    message = bytearray(
        struct.pack("=6I", 28 + room, 0, _COMMAND, room + 4, 0, 0)
        + command.ljust(room, b"\0")
        + bytes(4)
    )
    try:
        fd = os.open(FIRMWARE, os.O_RDWR | os.O_CLOEXEC)
        try:
            fcntl.ioctl(fd, FIRMWARE_CALL, message)
        finally:
            os.close(fd)
        # Such as "reloc=37M".
        answer = message[24 : 24 + room].split(b"\0")[0]
        return int(answer.removeprefix(b"reloc=").rstrip(b"M\n"))
    except OSError, ValueError:
        return None


def _need(megabytes: float) -> None:
    """Raise if the chip has not so much memory left for another part."""
    needed = megabytes + SPARE_MB
    end = time.monotonic() + GIVE_BACK_S
    while (free := free_mb()) is not None and free < needed:
        if time.monotonic() > end:
            msg = f"the video chip has only {free} MB left, of {needed:.0f} needed"
            raise ChipError(msg)
        time.sleep(0.02)


def _small(shape: Shape) -> bool:
    """Whether the processor can encode this size in time."""
    return shape.width * shape.height <= SOFT_PIXELS


def _encoder_mb(shape: Shape) -> float:
    """Return how much of the chip's memory an encoder for this size takes."""
    return ENCODER_MB + ENCODER_PIXELS_MB * shape.width * shape.height / 1e6


def present() -> bool:
    """Say whether this machine has the video chip of a Raspberry Pi."""
    return bool(find_devices(DECODER) and find_devices(ENCODER) and toners())


class Tone(NamedTuple):
    """What the picture processor does to a picture (``Look.tone_for_chip``)."""

    # What becomes of 0, 2048, 4096, ... 65535.
    curve: list[int]
    # Before that: how much wider the colours get, and where their middle goes.
    gain: float
    middle: float
    # What each colour gets of the brightness, and on top: the white balance.
    cast: Sequence[Sequence[float]] = ((0, 0), (0, 0))


# Leaves everything as it is.
AS_IT_IS: Final = Tone([min(0xFFFF, index * 2048) for index in range(33)], 1, 128)


class Shape(NamedTuple):
    """The size of a picture, and how many bytes a line of it takes."""

    width: int
    height: int
    line: int


class Toned:
    """One size that a picture processor makes."""

    def __init__(self, path: str, shape: Shape) -> None:
        """Get memory for the results, and let it work."""
        self.shape = shape
        self.fd = os.open(path, _OPEN)
        self._queue = Queue(self.fd, FLAT_CAPTURE)
        self._queue.set_flat_format(*shape)
        self._queue.allocate(TONED_BUFFERS)
        self.maps = self._queue.maps
        self.dmabufs = [self._queue.export(i) for i in range(self._queue.count)]
        for index in range(self._queue.count):
            self._queue.put(index)
        self._queue.start()
        # When to show the pictures inside; they come out in this order.
        self._times: deque[int] = deque()
        # Results that somebody works with.
        self._away: set[int] = set()

    @property
    def busy(self) -> bool:
        """Whether a picture may come out."""
        return bool(self._times)

    @property
    def spare(self) -> bool:
        """Whether there is room for the result of one more."""
        return self._queue.queued > len(self._times)

    def expect(self, ms: int) -> None:
        """Note that a picture of this time was handed in."""
        self._times.append(ms)

    def take(self) -> tuple[int, int] | None:
        """Return buffer and time of a finished picture."""
        if (done := self._queue.take()) is None:
            return None
        self._away.add(done.buffer)
        return done.buffer, self._times.popleft()

    def free(self, index: int) -> None:
        """Take back the memory of a result."""
        self._away.discard(index)
        self._queue.put(index)

    def ignore(self) -> None:
        """Take back all results: nobody wants this size, or not any more."""
        while self.busy and self.take():
            pass
        for index in sorted(self._away):
            self.free(index)

    def close(self) -> None:
        """Give all memory back; nobody may use it any more."""
        self._queue.stop()
        self.maps.clear()
        for fd in (*self.dmabufs, self.fd):
            os.close(fd)


class Picture(NamedTuple):
    """One before it gets its tone."""

    number: int
    ms: int
    # Where it is, unless that is the picture processor's own memory.
    dmabuf: int = 0
    size: int = 0


class Toner:
    """One of the chip's picture processors, between decoder and encoders.

    It is made for a camera's raw picture. Given a finished one it treats
    brightness and the two colours as if they were red, green and blue: first
    comes a matrix, then one curve for all three. The curve is meant for the
    brightness, so the matrix moves the colours to where it leaves grey grey.
    Measured on a Pi 4: 6 ms per picture of the full size, hardly any work for
    the processor, and it knows neither sharpening nor denoising here. In the
    same time it also makes the picture smaller, and that in two sizes. The
    second one never comes without the first, so that is made as well then.
    """

    # The matrix works in steps of 1/8, its offsets in 1/32 of a brightness.
    # It rounds down, so half a brightness is added.
    _UNIT: Final = 8
    _STEPS: Final = 32
    _FRACTION: Final = 1 << 16

    def __init__(
        self,
        paths: Sequence[str],
        tone: Tone,
        raw: Shape,
        source: Source,
        shapes: Sequence[Shape],
    ) -> None:
        """Get ready for the ``raw`` pictures; ``shapes`` are of its results."""
        self._in = os.open(paths[0], _OPEN)
        self._paths = paths[1:]
        self._shapes = shapes
        self._tone = tone
        self._raw = Queue(self._in, FLAT_OUTPUT, source.memory)
        self._size = self._raw.set_flat_format(*raw)
        # They would stay from the last time, so always both.
        self._control(MATRIX, self._matrix())
        self._control(CURVE, self._curve())
        self._raw.allocate(source.count)
        self.maps = self._raw.maps
        self.outs: dict[int, Toned] = {}
        self._wanted: set[int] = set()
        self._waiting: deque[Picture] = deque()
        self._used: list[int] = []
        self._runs = False

    def open(self, out: int) -> Toned:
        """Make another size from the next picture on."""
        if out not in self.outs:
            self._settle()
        for each in range(out + 1):
            if each not in self.outs:
                self.outs[each] = Toned(self._paths[each], self._shapes[each])
        if not self._runs:
            self._raw.start()
            self._runs = True
        self._wanted.add(out)
        return self.outs[out]

    def close(self, out: int) -> None:
        """Do not make this size any more, unless the second one needs it."""
        self._wanted.discard(out)
        last = max(self._wanted, default=-1)
        if out < last:
            self.outs[out].ignore()
            return
        self._settle()
        for each in [each for each in self.outs if each > last]:
            self.outs.pop(each).close()
        self._push()

    def _settle(self) -> None:
        """Finish what is inside: no picture may be missing one of its sizes."""
        end = time.monotonic() + STALL_S
        while self._raw.queued:
            self._used += self._taken()
            if time.monotonic() > end:
                msg = "the picture processor does not answer"
                raise ChipError(msg)
            time.sleep(0.001)

    def _matrix(self) -> bytes:
        gain, middle = self._tone.gain, self._tone.middle
        (blue, more_blue), (red, more_red) = self._tone.cast
        out = struct.pack("=I", 1)
        for share in (1, 0, 0, blue, gain, 0, red, 0, gain):
            part = round(share / self._UNIT * self._FRACTION)
            out += struct.pack("=iI", part, self._FRACTION)
        shifts = (0, *(middle - 128 * gain + more for more in (more_blue, more_red)))
        return out + struct.pack(
            "=3i", *(round((shift + 0.5) * self._STEPS) for shift in shifts)
        )

    def _curve(self) -> bytes:
        curve = self._tone.curve
        at = [min(0xFFFF, index * 2048) for index in range(len(curve))]
        return struct.pack("=I33H33H", 1, *at, *curve)

    def _control(self, number: int, value: bytes) -> None:
        memory = ctypes.create_string_buffer(value, len(value))
        control = LongControl(number, len(value), 0, ctypes.addressof(memory))
        controls = LongControls(count=1, controls=ctypes.pointer(control))
        fcntl.ioctl(self._in, SET_LONG_CONTROLS, controls)

    def put(self, picture: Picture) -> None:
        """Take a picture; it waits here until there is room for its results."""
        self._waiting.append(picture)
        self._push()

    def _push(self) -> None:
        while self._waiting and all(toned.spare for toned in self.outs.values()):
            number, ms, dmabuf, size = self._waiting.popleft()
            if not self.outs:
                self._used.append(number)
                continue
            self._raw.put(number, self._size, ms, dmabuf=dmabuf, size=size)
            for toned in self.outs.values():
                toned.expect(ms)

    def _taken(self) -> Iterator[int]:
        while old := self._raw.take():
            yield old.buffer

    def used(self) -> list[int]:
        """Return the pictures that are not needed any more."""
        for out in self.outs.keys() - self._wanted:
            self.outs[out].ignore()
        self._push()
        used, self._used = [*self._used, *self._taken()], []
        return used


class ChipError(Exception):
    """The chip does not do what it should."""


class Encoding:
    """What encodes one size, with the painter before it."""

    # Whether that is the processor, not the chip.
    soft = False

    def __init__(self, toned: Toned) -> None:
        """Get ready for the pictures of a picture processor."""
        self._toned = toned
        self._planes = [_planes(m, *toned.shape[1:]) for m in toned.maps]
        self._painter = Painter()
        # Pictures that went in, that came out again, and that were left out.
        self.taken = self._made = self.left_out = 0

    def show(self, cards: list[Bitmap]) -> None:
        """Show these cards from the next picture on."""
        self._painter.load(cards, *self._toned.shape[:2])

    def turn(self, dial: Dial) -> None:
        """Show a dial from the next picture on."""
        self._painter.turn(dial)

    @property
    def inside(self) -> int:
        """How many pictures went in and have not come out yet."""
        return self.taken - self._made

    def refresh(self) -> None:
        """Make the next picture a keyframe; the first one is always one."""
        raise NotImplementedError

    def set_bitrate(self, kbps: int) -> None:
        """Change the bitrate."""
        raise NotImplementedError

    def watch(self, poll: select.poll) -> None:
        """Say what there may be news about."""
        raise NotImplementedError

    def work(self, ready: dict[int, int]) -> Iterator[Coded]:
        """Move on what is finished; yield what is encoded."""
        raise NotImplementedError

    def close(self) -> None:
        """Give all memory back."""
        raise NotImplementedError


class Encoder(Encoding):
    """The chip's encoder."""

    def __init__(self, path: str, toned: Toned, *, fps: int, kbps: int) -> None:
        """Get ready for the pictures of a picture processor."""
        _need(_encoder_mb(toned.shape))
        super().__init__(toned)
        self._fd = os.open(path, _OPEN)
        self._result = Queue(self._fd, CAPTURE)
        self._painted = Queue(self._fd, OUTPUT, DMABUF)
        self._size = self._set_up(toned.shape, fps, kbps)
        self._result.allocate(CODED_BUFFERS)
        self._painted.allocate(len(toned.maps))
        for index in range(self._result.count):
            self._result.put(index)
        self._painted.start()
        self._result.start()

    def _set_up(self, shape: Shape, fps: int, kbps: int) -> int:
        """Ask for this video; return how many bytes a picture has."""
        width, height, line = shape
        self._result.set_format(H264, width=width, height=height, size=CODED_SIZE)
        fmt = self._painted.set_format(YU12, width=width, height=height, line=line)
        if fmt.planes[0].line != line or fmt.width != width or fmt.height != height:
            msg = f"the video chip does not encode {width}x{height}"
            raise ChipError(msg)
        rate = Rate(queue=OUTPUT, numerator=1, denominator=fps)
        fcntl.ioctl(self._fd, SET_RATE, rate)
        for control, value in (
            (BITRATE, kbps * 1000),
            (PROFILE, HIGH),
            (LEVEL, LEVEL_4),
            (KEY_PERIOD, 2 * fps),
            (REPEAT_HEADERS, 1),
        ):
            fcntl.ioctl(self._fd, SET_CONTROL, Control(id=control, value=value))
        return int(fmt.planes[0].size)

    def refresh(self) -> None:
        """Make the next picture a keyframe; the first one is always one."""
        if self._made:
            # Without it the next one comes by itself, after 2 s at most.
            with contextlib.suppress(OSError):
                control = Control(id=FORCE_KEYFRAME, value=1)
                fcntl.ioctl(self._fd, SET_CONTROL, control)

    def set_bitrate(self, kbps: int) -> None:
        """Change the bitrate; the chip takes half a second to get there."""
        # Without it the video goes on as it was.
        with contextlib.suppress(OSError):
            control = Control(id=BITRATE, value=kbps * 1000)
            fcntl.ioctl(self._fd, SET_CONTROL, control)

    def paint(self, index: int, ms: int) -> None:
        """Write the cards into a picture and encode it."""
        self._painter.paint(self._planes[index], ms)
        size, dmabuf = self._size, self._toned.dmabufs[index]
        self._painted.put(index, size, ms, dmabuf=dmabuf, size=size)
        self.taken += 1

    def watch(self, poll: select.poll) -> None:
        """Say what the chip may have news about.

        Only pictures that come out: buffers that went in are taken back when
        they are needed. That halves the work here.
        """
        if self._toned.busy:
            poll.register(self._toned.fd, select.POLLIN)
        if self._result.queued:
            poll.register(self._fd, select.POLLIN)

    def work(self, ready: dict[int, int]) -> Iterator[Coded]:
        """Move on what is finished; yield an encoded picture if there is one.

        It is only good until the iterator goes on.
        """
        if _news(ready, self._toned.fd) and (toned := self._toned.take()):
            if self.inside < MOST_INSIDE:
                self.paint(*toned)
            else:
                self._toned.free(toned[0])
                self.left_out += 1
        if _news(ready, self._fd) and (done := self._result.take()):
            # The encoder works in order: only the last one can still be in use.
            while self._painted.queued > 1 and (old := self._painted.take()):
                self._toned.free(old.buffer)
            self._made += 1
            data = self._result.maps[done.buffer][: done.used]
            yield Coded(done.ms, bool(done.flags & KEYFRAME), data)
            self._result.put(done.buffer)

    def close(self) -> None:
        """Give all memory back."""
        self._painted.stop()
        self._result.stop()
        self._planes.clear()
        self._result.maps.clear()
        os.close(self._fd)


class SoftEncoder(Encoding):
    """The processor as an encoder, for a size the chip has no memory for.

    That is the smallest one, if the chip makes both others. For 360x480 it
    takes 1 ms to read a picture out of the chip's memory and 6.5 to encode it,
    and up to twice as long next to all the rest. With 30 pictures per second
    that was 11 % of a Pi 4, so it only makes 15. A thread does both, so the
    other sizes do not wait for it.
    """

    soft = True

    def __init__(self, toned: Toned, *, fps: int, kbps: int) -> None:
        """Start the thread."""
        super().__init__(toned)
        self._fps, self._kbps = min(fps, SOFT_FPS), kbps
        self._last_ms = -SOFT_GAP_MS
        self._fresh = False
        self._jobs: SimpleQueue[tuple[int, int] | None] = SimpleQueue()
        # Pictures that are read, videos that are ready, and what went wrong.
        self._read: deque[int] = deque()
        self._coded: deque[Coded] = deque()
        self._failed: Exception | None = None
        self._bell = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def refresh(self) -> None:
        """Make the next picture a keyframe; the first one is always one."""
        self._fresh = True

    def set_bitrate(self, kbps: int) -> None:
        """Change the bitrate from the next picture on."""
        self._kbps = kbps

    def watch(self, poll: select.poll) -> None:
        """Say what there may be news about."""
        if self._toned.busy:
            poll.register(self._toned.fd, select.POLLIN)
        poll.register(self._bell, select.POLLIN)

    def work(self, ready: dict[int, int]) -> Iterator[Coded]:
        """Move on what is finished; yield what is encoded."""
        if _news(ready, self._toned.fd) and (toned := self._toned.take()):
            index, ms = toned
            wanted = ms - self._last_ms >= SOFT_GAP_MS
            if wanted:
                self._last_ms = ms
            if wanted and self.inside < MOST_WAITING:
                self._painter.paint(self._planes[index], ms)
                self.taken += 1
                self._jobs.put(toned)
            else:
                self._toned.free(index)
                self.left_out += wanted
        if ready.get(self._bell):
            os.eventfd_read(self._bell)
        while self._read:
            self._toned.free(self._read.popleft())
        while self._coded:
            self._made += 1
            yield self._coded.popleft()
        if self._failed:
            msg = f"the processor does not encode: {self._failed}"
            raise ChipError(msg)

    def close(self) -> None:
        """End the thread, which may be in the middle of a picture."""
        self._jobs.put(None)
        self._thread.join(STALL_S)
        self._planes.clear()
        # A thread that still runs must not write to whatever gets this number.
        bell, self._bell = self._bell, -1
        os.close(bell)

    # ------------------------------------------------------------- thread ---

    def _run(self) -> None:
        try:
            self._encode()
        except Exception as err:  # noqa: BLE001 - whatever PyAV says
            self._failed = err
            os.eventfd_write(self._bell, 1)

    def _encode(self) -> None:
        # Home Assistant has it for its own streams. It takes a while to load.
        import av  # noqa: PLC0415

        width, height, _ = self._toned.shape
        codec: Any = av.CodecContext.create("libx264", "w")
        codec.width, codec.height, codec.pix_fmt = width, height, "yuv420p"
        codec.time_base = Fraction(1, self._fps)
        codec.framerate = Fraction(self._fps)
        codec.thread_count = 1
        codec.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "forced-idr": "1",
            "g": str(2 * self._fps),
        }
        kbps = number = 0
        while job := self._jobs.get():
            index, ms = job
            frame = av.VideoFrame(width, height, "yuv420p")
            frame.pts = number
            number += 1
            for plane, new in zip(frame.planes, self._planes[index], strict=True):
                lines = np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)
                shown = min(plane.width, new.shape[1])
                lines[: len(new), :shown] = new[:, :shown]
            self._read.append(index)
            if self._fresh:
                self._fresh = False
                frame.pict_type = av.video.frame.PictureType.I
            if self._kbps != kbps:
                kbps = self._kbps
                # It follows only together with the upper limit.
                codec.bit_rate = codec.max_bit_rate = kbps * 1000
                codec.rc_buffer_size = kbps * 1000 // 2
            for packet in codec.encode(frame):
                self._coded.append(Coded(ms, packet.is_keyframe, bytes(packet)))
            os.eventfd_write(self._bell, 1)


def _news(ready: dict[int, int], part: int) -> int:
    """Return what a part of the chip has news about."""
    news = ready.get(part, 0)
    if news & select.POLLERR:
        msg = "the video chip reports an error"
        raise ChipError(msg)
    return news


class Source:
    """Where the pictures come from, before any of them is shown."""

    # What they are like, once that is known, and whose memory they are in.
    shape: Shape | None = None
    count = 0
    memory = MMAP
    # Whether the video is behind the camera and is shown in fast motion.
    behind = False
    # Pictures that went in and came out again, and those of them that did not
    # go on, because the video was behind or they were broken.
    taken = done = 0
    left_out = 0
    # Pictures that are neither shown nor left out yet, but already went on.
    waiting: Callable[[], int] = staticmethod(lambda: 0)

    @property
    def old_sound(self) -> bool:
        """Whether the sound that comes now is older than the camera's."""
        return False

    def decode(self, coded: Coded) -> None:
        """Take a picture that comes in."""
        raise NotImplementedError

    def watch(self, poll: select.poll) -> None:
        """Say what the chip may have news about."""

    def work(self, ready: dict[int, int]) -> Iterator[Picture]:
        """Move on what is finished; yield what is to be shown."""
        raise NotImplementedError

    def free(self, index: int) -> None:
        """Take back the memory of a picture."""
        raise NotImplementedError

    def close(self) -> None:
        """End what works on the side."""


class Filtered(Source):
    """Pictures that ffmpeg has decoded and filtered.

    The night picture needs filters the chip does not have, so the processor
    does that.
    """

    count = TONED_BUFFERS

    def __init__(self, shape: Shape, *, buffered: bool = False) -> None:
        """Get ready for pictures of this size.

        ``buffered``: the first one is older, those after it are of now.
        """
        self.shape = shape
        self.behind = buffered
        self._first = True
        # The memory of the picture processor that takes them.
        self.maps: list[memoryview] = []
        self._unused = list(range(self.count))
        self._new: list[Picture] = []

    @property
    def old_sound(self) -> bool:
        """Finished pictures of a buffer come with its sound."""
        return self.behind

    def decode(self, coded: Coded) -> None:
        """Take a picture, or leave it out if the encoder does not keep up."""
        self.behind, self._first = self.behind and self._first, False
        self.left_out += not self._keep(coded)

    def _keep(self, coded: Coded) -> bool:
        """Copy a picture to the chip; False if there is no room."""
        if not self._unused or not self.maps:
            return False
        assert self.shape is not None  # noqa: S101 - maps come later
        width, height, line = self.shape
        index = self._unused.pop()
        for plane, new in zip(
            _planes(self.maps[index], height, line),
            _planes(coded.data, height, width),
            strict=True,
        ):
            plane[:, : new.shape[1]] = new
        self._new.append(Picture(index, coded.ms))
        return True

    def work(self, ready: dict[int, int]) -> Iterator[Picture]:  # noqa: ARG002
        """Yield what came."""
        while self._new:
            yield self._new.pop(0)

    def free(self, index: int) -> None:
        """Take back the memory of a picture."""
        self._unused.append(index)


class Decoder(Source):
    """The decoder, for the camera's own video.

    There is never more than one: the chip's own memory (76 MB, unless the
    owner changes that) has no room for a second one with pictures this high.
    It would never answer, and end only with a restart of the whole Pi.
    """

    memory = DMABUF

    def __init__(self, path: str, *, catch_up: bool = False) -> None:
        """Get ready for coded pictures; the rest waits for their size.

        ``catch_up`` shows the video in fast motion while it is behind.
        """
        _need(DECODER_MB)
        self._catch_up = catch_up
        self._most = MAX_STORED if catch_up else MAX_WAITING
        self._fd = os.open(path, _OPEN)
        self._dmabufs: list[int] = []
        self._waiting: deque[Coded] = deque()
        self._synced = False
        # When the video last showed a picture while it was behind.
        self._shown_at = float("-inf")

        fcntl.ioctl(self._fd, SUBSCRIBE, Subscription(event=SOURCE_CHANGE))
        self._coded = Queue(self._fd, OUTPUT)
        self._coded.set_format(H264, size=CODED_SIZE)
        self._coded.allocate(CODED_BUFFERS)
        self._coded.start()
        self._unused = list(range(self._coded.count))
        self._pictures = Queue(self._fd, CAPTURE)

    @property
    def _late(self) -> int:
        """How many pictures came and have not left yet."""
        return len(self._waiting) + self.taken - self.done + self.waiting()

    def decode(self, coded: Coded) -> None:
        """Take a picture of the camera; the video starts at a keyframe."""
        self._synced = self._synced or coded.key
        if not self._synced:
            return
        if self.behind and coded.key:
            # A short cut: nothing before it is needed any more.
            self._waiting.clear()
        self._feed()
        if self._waiting or not self._put(coded):
            self._waiting.append(coded._replace(data=bytes(coded.data)))
            if len(self._waiting) > self._most:
                msg = "the video chip does not keep up"
                raise ChipError(msg)
        self.behind |= self._catch_up and self._late >= BEHIND

    def _feed(self) -> None:
        while self._waiting and self._put(self._waiting[0]):
            self._waiting.popleft()
        self.behind &= self._late > CAUGHT_UP

    def _put(self, coded: Coded) -> bool:
        """Give a picture to the decoder, unless all buffers are in use."""
        if not self._unused:
            if (done := self._coded.take()) is None:
                return False
            self._unused.append(done.buffer)
        size = len(coded.data)
        if size > CODED_SIZE:
            msg = "a picture is too large for the video chip"
            raise ChipError(msg)
        index = self._unused.pop()
        self._coded.maps[index][:size] = coded.data
        self._coded.put(index, size, coded.ms)
        self.taken += 1
        return True

    def watch(self, poll: select.poll) -> None:
        """Say what the chip may have news about."""
        # A side without any buffer reports an error for ever: leave it out.
        if self._coded.queued or self._pictures.queued:
            poll.register(self._fd, select.POLLIN | select.POLLPRI)

    def work(self, ready: dict[int, int]) -> Iterator[Picture]:
        """Move on what is finished; yield a picture if there is one."""
        if not (news := _news(ready, self._fd)):
            return
        if news & select.POLLPRI:
            event = Event()
            fcntl.ioctl(self._fd, TAKE_EVENT, event)
            if event.event == SOURCE_CHANGE:
                self._size_known()
        self._feed()
        if not news & select.POLLIN or (done := self._pictures.take()) is None:
            return
        self.done += 1
        if done.flags & BROKEN or not done.used or self._passed_over():
            self._pictures.put(done.buffer)
            self.left_out += 1
            return
        size = len(self._pictures.maps[done.buffer])
        yield Picture(done.buffer, done.ms, self._dmabufs[done.buffer], size)

    def _passed_over(self) -> bool:
        """Whether a picture was only decoded because later ones build on it."""
        now = time.monotonic()
        if self.behind and now - self._shown_at < FAST_GAP_S:
            return True
        self._shown_at = now
        return False

    def free(self, index: int) -> None:
        """Take back the memory of a picture."""
        self._pictures.put(index)

    def _size_known(self) -> None:
        """Get memory for the pictures."""
        if self._pictures.count:
            msg = "the camera changed the size of its pictures"
            raise ChipError(msg)
        coded = self._pictures.format()
        shown = Selection(queue=CAPTURE - 8, target=VISIBLE)
        fcntl.ioctl(self._fd, GET_SELECTION, shown)
        width, height = shown.width or coded.width, shown.height or coded.height
        line = -(-coded.planes[0].line // LINE_ALIGN) * LINE_ALIGN
        fmt = self._pictures.set_format(
            YU12, width=coded.width, height=coded.height, line=line
        )
        if fmt.height != height:
            msg = f"the video chip cannot pass on pictures of {width}x{height}"
            raise ChipError(msg)
        needed = Control(id=MIN_PICTURES)
        fcntl.ioctl(self._fd, GET_CONTROL, needed)
        self._pictures.allocate(needed.value + SPARE_PICTURES)
        self.count = self._pictures.count
        self._dmabufs = [self._pictures.export(i) for i in range(self.count)]
        for index in range(self.count):
            self._pictures.put(index)
        self._pictures.start()
        self.shape = Shape(width, height, fmt.planes[0].line)


class Cleaned(Filtered):
    """The camera's own video, filtered by ffmpeg but decoded by the chip.

    To decode the full size, make it smaller and lift the shadows takes the
    processor of a Pi 4 more than a core. The chip does all of that on the side,
    so ffmpeg only denoises. A thread writes to it, because no pipe takes a whole
    picture.
    """

    def __init__(
        self,
        decoder: Decoder,
        small: Shape,
        ffmpeg: subprocess.Popen[bytes],
        fps: int,
        tone: Tone = AS_IT_IS,
    ) -> None:
        """``ffmpeg`` takes and gives pictures of the size ``small``.

        They get their ``tone`` before that.
        """
        super().__init__(small)
        if small.line != small.width:
            msg = f"ffmpeg cannot filter pictures {small.width} wide here"
            raise ChipError(msg)
        # Encoders may only take what memory the decoder has left.
        self.shape = None
        self._small = small
        self._tone = tone
        self._decoder = decoder
        self._scaler: Toner | None = None
        self._scaled: Toned | None = None
        assert ffmpeg.stdin is not None  # noqa: S101 - pipes, both
        assert ffmpeg.stdout is not None  # noqa: S101
        self._to, self._from = ffmpeg.stdin.fileno(), ffmpeg.stdout.fileno()
        self._reader = RawReader(small.width, small.height, fps)
        # In the dark the camera takes 15 a second, and no filter can do more.
        self._gap_ms = 750 // fps
        self._last_ms = -self._gap_ms
        # Times of the pictures that ffmpeg has, and since when it has them.
        self._inside: deque[tuple[int, float]] = deque()
        self._skipped = 0
        self._jobs: SimpleQueue[tuple[int, memoryview] | None] = SimpleQueue()
        self._written: deque[int] = deque()
        self._failed: OSError | None = None
        self._bell = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        self._thread = threading.Thread(target=self._write, daemon=True)
        self._thread.start()

    @property
    def old_sound(self) -> bool:
        """The sound comes from the camera itself."""
        return False

    def decode(self, coded: Coded) -> None:
        """Take a picture of the camera; the video starts at a keyframe."""
        self._decoder.decode(coded)
        self._follow()

    def _follow(self) -> None:
        """Be as far as the decoder is."""
        decoder = self._decoder
        self.taken, self.done, self.behind = decoder.taken, decoder.done, decoder.behind
        self.left_out = decoder.left_out + self._skipped

    def watch(self, poll: select.poll) -> None:
        """Say what there may be news about."""
        self._decoder.watch(poll)
        if self._scaled and self._scaled.busy:
            poll.register(self._scaled.fd, select.POLLIN)
        poll.register(self._bell, select.POLLIN)
        poll.register(self._from, select.POLLIN)

    def work(self, ready: dict[int, int]) -> Iterator[Picture]:
        """Move on what is finished; yield what is filtered."""
        pictures = list(self._decoder.work(ready))
        if self._scaler is None and self._decoder.shape:
            self._scaler = Toner(
                *(toners()[1], self._tone, self._decoder.shape, self._decoder),
                [self._small],
            )
            self._scaled = self._scaler.open(0)
            self.shape = self._small
        if self._scaler and self._scaled:
            for picture in pictures:
                self._scaler.put(picture)
            if _news(ready, self._scaled.fd) and (scaled := self._scaled.take()):
                self._filter(self._scaled, *scaled)
            if ready.get(self._bell):
                os.eventfd_read(self._bell)
            while self._written:
                self._scaled.free(self._written.popleft())
            for number in self._scaler.used():
                self._decoder.free(number)
        if ready.get(self._from):
            self._filtered()
        slow = self._inside and time.monotonic() - self._inside[0][1] >= STALL_S
        if self._failed or slow:
            msg = f"ffmpeg does not filter: {self._failed or 'no answer'}"
            raise ChipError(msg)
        self._follow()
        yield from super().work(ready)

    def _filter(self, scaled: Toned, index: int, ms: int) -> None:
        """Hand a picture to ffmpeg, if that keeps up."""
        wanted = ms - self._last_ms >= self._gap_ms
        if not wanted or len(self._inside) >= MOST_FILTERED:
            scaled.free(index)
            self._skipped += wanted
            return
        self._last_ms = ms
        self._inside.append((ms, time.monotonic()))
        size = self._small.width * self._small.height * 3 // 2
        self._jobs.put((index, scaled.maps[index][:size]))

    def _filtered(self) -> None:
        """Take what ffmpeg has ready."""
        if not (count := os.readinto(self._from, self._reader.room)):
            msg = "ffmpeg does not filter any more"
            raise ChipError(msg)
        for coded in self._reader.feed(count):
            ms, _ = self._inside.popleft()
            self._skipped += not self._keep(coded._replace(ms=ms))

    def close(self) -> None:
        """End the thread."""
        self._jobs.put(None)
        self._thread.join(STALL_S)

    # ------------------------------------------------------------- thread ---

    def _write(self) -> None:
        try:
            while job := self._jobs.get():
                index, left = job
                while left:
                    left = left[os.write(self._to, left) :]
                self._written.append(index)
                os.eventfd_write(self._bell, 1)
        except OSError as err:
            self._failed = err
            os.eventfd_write(self._bell, 1)


def _planes(memory: bytes | memoryview, height: int, line: int) -> tuple[Plane, ...]:
    """Return brightness and the two colours of a picture in memory."""
    data = np.frombuffer(memory, np.uint8)
    luma, chroma = line * height, line // 2 * (height // 2)
    half = (height // 2, line // 2)
    return (
        data[:luma].reshape(height, line),
        data[luma : luma + chroma].reshape(half),
        data[luma + chroma : luma + 2 * chroma].reshape(half),
    )


# ---------------------------------------------------------------- program ---


def _die_with_parent() -> None:
    """Have Linux end ffmpeg with this program, however that ends."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)


def _spawn(
    command: Sequence[str], stdin: int, stdout: int | None = None, keep: int = -1
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603
        command,
        pass_fds=() if keep < 0 else (keep,),
        preexec_fn=_die_with_parent,  # noqa: PLW1509
        # Room for a whole keyframe, so that neither side waits for the other.
        pipesize=PIPE_SIZE,
        stdin=stdin,
        stdout=stdout,
    )


def _tell(what: dict[str, object]) -> None:
    """Report something to who runs this program."""
    print(PACE + json.dumps(what), file=sys.stderr, flush=True)  # noqa: T201


class Way:
    """Takes the packets of a video from ffmpeg and sends them evenly.

    ffmpeg sends all packets of a picture at once, more than a hundred for a
    keyframe. Everybody who watches from outside gets the video through the same
    home hub, and two keyframes at the same time were more than it could take: it
    lost packets of the second one, whose viewer then asked for one more.
    """

    def __init__(self, address: str, port: int) -> None:
        """Send there what comes to ``port`` here."""
        info = socket.getaddrinfo(address, port, type=socket.SOCK_DGRAM)[0]
        self._to = info[4]
        self._out = socket.socket(info[0], socket.SOCK_DGRAM)
        self._in = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._in.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, PACKET_ROOM)
        with contextlib.suppress(OSError):
            self._in.setsockopt(socket.SOL_SOCKET, FORCE_ROOM, PACKET_ROOM)
        self._in.bind((HERE, 0))
        self.port: int = self._in.getsockname()[1]
        self._waiting: deque[bytes] = deque()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def end(self) -> None:
        """Send what came until now, and nothing more."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as last:
            # An empty packet is the last one; ffmpeg sends none.
            last.sendto(b"", (HERE, self.port))

    def wait(self) -> None:
        """Wait until all is sent."""
        self._thread.join()

    def _run(self) -> None:
        lot = 0
        with self._in, self._out:
            while True:
                if self._waiting:
                    time.sleep(LOT_S)
                else:
                    self._waiting.append(self._in.recv(PACKET_SIZE))
                    lot = LEAST_PACKETS
                if self._take():
                    # It stays at that, also if this thread had to wait: to make up
                    # for the time would be a rush again.
                    share = math.ceil(len(self._waiting) * LOT_S / SPREAD_S)
                    lot = max(LEAST_PACKETS, share)
                if not self._send(lot):
                    return

    def _take(self) -> bool:
        """Take all that came; False if nothing did."""
        before = len(self._waiting)
        with contextlib.suppress(BlockingIOError):
            while True:
                packet = self._in.recv(PACKET_SIZE, socket.MSG_DONTWAIT)
                self._waiting.append(packet)
        return len(self._waiting) > before

    def _send(self, lot: int) -> bool:
        """Send so many; False after the last one."""
        for _ in range(min(lot, len(self._waiting))):
            if not (packet := self._waiting.popleft()):
                return False
            # A viewer who is gone ends the live view by saying nothing more.
            with contextlib.suppress(OSError):
                self._out.sendto(packet, self._to)
        return True


class Viewer:
    """Somebody who watches: one ffmpeg sends the video, another the sound."""

    def __init__(self, join: Join) -> None:
        """Start both; the video begins with the next keyframe."""
        self._way = Way(join.address, join.port)
        port = str(self._way.port)
        video = [each.replace(PORT, port) for each in join.video]
        try:
            self._programs = [
                _spawn(command, subprocess.PIPE)
                for command in (video, join.sound)
                if command
            ]
        except OSError:
            self._way.end()
            raise
        self._pipes = []
        for program in self._programs:
            assert program.stdin is not None  # noqa: S101
            # Nobody may hold up the others. There is room for more than a second.
            os.set_blocking(program.stdin.fileno(), False)
            self._pipes.append(program.stdin)
        self._writer = FlvWriter()
        self._start: int | None = None
        # The last picture: when the camera took it, and the time it was given.
        self._last = 0, -1
        # Whether the next one is the first of another size.
        self._moved = False
        # What is still to be told: that a picture was sent, and one of now.
        self._news = ["first", "live"]

    def move(self) -> None:
        """Get ready for pictures of another size; the first is a keyframe."""
        self._moved = True

    def show(self, coded: Coded, taken: int, *, live: bool) -> str | None:
        """Send a picture ``taken`` at that time; return news if there are any."""
        if self._start is None:
            if not coded.key:
                return None
            self._start = coded.ms
        elif self._moved:
            # Each size has a clock of its own, so go by that of the camera.
            before, shown = self._last
            self._start = coded.ms - shown - (taken - before)
        self._moved = False
        # A smaller size is made faster, so its first ones may be older.
        ms = max(self._last[1] + 1, coded.ms - self._start)
        parts = self._writer.wrap(coded._replace(ms=ms))
        if not parts:
            return None
        self._last = taken, ms
        self._write(0, b"".join(parts))
        if self._news and (live or self._news[0] == "first"):
            return self._news.pop(0)
        return None

    def hear(self, samples: bytes) -> None:
        """Send sound."""
        if len(self._pipes) > 1:
            self._write(1, samples)

    def _write(self, pipe: int, data: bytes) -> None:
        if os.write(self._pipes[pipe].fileno(), data) < len(data):
            msg = "does not keep up"
            raise BlockingIOError(msg)

    def end(self) -> None:
        """Send what is on its way, and nothing more."""
        for pipe in self._pipes:
            pipe.close()

    def stop(self) -> None:
        """Send nothing more, at once."""
        self.end()
        for program in self._programs:
            program.terminate()
        self._way.end()

    def wait(self) -> None:
        """Wait until all is sent."""
        for program in self._programs:
            program.wait()
        self._way.end()
        self._way.wait()


class Audience:
    """Everybody who watches the video."""

    def __init__(self) -> None:
        """Start with nobody."""
        self._viewers: dict[int, Viewer] = {}
        # Those who get the video from its next keyframe on, and who sends them
        # another one until then.
        self._coming: dict[int, Audience] = {}
        # Whether the video is made for nobody as well: to try the chip.
        self.always = False

    @property
    def wanted(self) -> bool:
        """Whether the video is needed."""
        return self.always or bool(self._viewers or self._coming)

    def __contains__(self, number: int) -> bool:
        """Whether somebody gets this video now."""
        return number in self._viewers

    def join(self, join: Join) -> None:
        """Send the video to one more."""
        try:
            self._viewers[join.number] = Viewer(join)
        except OSError as err:
            self._lost(join.number, err)

    def expect(self, number: int, other: Audience) -> None:
        """Take somebody over from another audience at the next keyframe."""
        self._coming[number] = other

    def forget(self, number: int) -> None:
        """Do not take somebody over any more."""
        self._coming.pop(number, None)

    def _take_over(self) -> bool:
        """Send the video to those who waited for it; False if nobody did."""
        coming, self._coming = self._coming, {}
        for number, other in coming.items():
            if viewer := other._viewers.pop(number, None):  # noqa: SLF001
                viewer.move()
                self._viewers[number] = viewer
        return bool(coming)

    def leave(self, number: int) -> None:
        """Send it to one less."""
        self.forget(number)
        if viewer := self._viewers.pop(number, None):
            viewer.stop()

    def show(self, coded: Coded, taken: int, *, live: bool) -> bool:
        """Send everybody a picture; ``live`` if it is the one of now.

        ``taken`` is the camera's time. True if it is the first one for somebody
        who had another size before.
        """
        moved = coded.key and self._take_over()
        for number, viewer in list(self._viewers.items()):
            try:
                news = viewer.show(coded, taken, live=live)
            except OSError as err:
                self._lost(number, err)
                continue
            if news:
                _tell({"news": news, "to": number})
        return moved

    def hear(self, samples: bytes) -> None:
        """Send everybody the sound."""
        for number, viewer in list(self._viewers.items()):
            try:
                viewer.hear(samples)
            except OSError as err:
                self._lost(number, err)

    def _lost(self, number: int, err: OSError) -> None:
        """Go on for the others when a viewer's ffmpeg failed."""
        self.leave(number)
        _tell({"gone": number, "why": f"{type(err).__name__}: {err.strerror or err}"})

    def disappoint(self, err: Exception) -> None:
        """Send everybody away: the chip cannot make this size as well."""
        for number, audience in {
            **dict.fromkeys(self._viewers, self),
            **self._coming,
        }.items():
            audience.leave(number)
            _tell({"gone": number, "why": str(err), "room": False})
        self._coming.clear()

    def end(self) -> None:
        """Let everybody see the last pictures."""
        for viewer in self._viewers.values():
            viewer.end()
        for viewer in self._viewers.values():
            viewer.wait()


class Pacer:
    """Says when a picture is to be sent."""

    def __init__(self) -> None:
        """Send the first picture at once."""
        self._behind: float | None = None

    def due(self, ms: int, now: float) -> float:
        """Return when to send a picture that is ready now."""
        behind = now - ms / 1000
        if self._behind is None or behind > self._behind:
            self._behind = behind
        else:
            less = self._behind - HOLD_LESS_S
            self._behind = min(max(less, behind), behind + MAX_HOLD_S)
        return ms / 1000 + self._behind


class Clock:
    """Says when pictures are to be shown, if some came in fast motion.

    The camera's times would tell the iPhone to show them at their old speed.
    So these follow the time they are sent at. Once the video has caught up,
    they are as even as the camera's again.
    """

    def __init__(self) -> None:
        """Start at 0 with the first picture."""
        self._first: float | None = None
        self._ahead = float("inf")
        self._last = -1

    def time(self, ms: int, due: float) -> int:
        """Return the time of a picture that is sent at ``due``."""
        if self._first is None:
            self._first = due
        self._ahead = min(self._ahead, (due - self._first) * 1000 - ms)
        self._last = max(self._last + 1, round(ms + self._ahead))
        return self._last


class Pace:
    """How evenly pictures come in and go out, and how long they take.

    An iPhone leaves out what comes too late, so a video can jerk although no
    picture is lost here.
    """

    def __init__(self) -> None:
        """Start the first report."""
        self._came: dict[int, float] = {}
        self._last: dict[str, float] = {}
        # The time of the last picture, and between the ones before it.
        self._at: int | None = None
        self._gaps: deque[int] = deque(maxlen=USUAL)
        self._left_out = 0
        self._begin(time.monotonic())

    def _begin(self, now: float) -> None:
        self._start = now
        self._times: dict[str, list[float]] = {"in": [], "out": [], "took": []}
        self._missing = 0

    def _next(self, way: str, now: float) -> None:
        if way in self._last:
            self._times[way].append(now - self._last[way])
        self._last[way] = now

    def came(self, ms: int) -> None:
        """Note a picture of the camera."""
        now = time.monotonic()
        self._next("in", now)
        self._came[ms] = now
        if self._at is not None:
            gap = ms - self._at
            if len(self._gaps) == USUAL:
                usual = sorted(self._gaps)[USUAL // 2]
                self._missing += max(0, int(gap / max(1, usual) + EARLY) - 1)
            self._gaps.append(gap)
        self._at = ms

    def went(self, ms: int) -> None:
        """Note a picture that was sent on."""
        now = time.monotonic()
        self._next("out", now)
        if (came := self._came.pop(ms, None)) is not None:
            self._times["took"].append(now - came)

    def report(self, left_out: int) -> dict[str, object] | None:
        """Return the report if it is time for one.

        Each way has the number of pictures and the milliseconds between two
        of them, ``took`` those inside: the middle, the 95th percentile and
        the longest. By the camera's times so many pictures are ``missing``.
        ``left_out`` is how many were left out here, up to now.
        """
        now = time.monotonic()
        if (seconds := now - self._start) < PACE_S:
            return None
        out: dict[str, object] = {"seconds": round(seconds, 1)}
        for way, times in self._times.items():
            times.sort()
            marks = (len(times) // 2, len(times) * 95 // 100, -1) if times else ()
            out[way] = [len(times), *(round(times[at] * 1000) for at in marks)]
        out["missing"] = self._missing
        out["left_out"] = left_out - self._left_out
        self._left_out = left_out
        # Pictures that never came out would stay for ever.
        self._came = {ms: at for ms, at in self._came.items() if now - at < STALL_S}
        self._begin(now)
        return out


class Level:
    """The video in one size, for those who watch it."""

    def __init__(self, height: int, place: tuple[int, int], *, fast: bool) -> None:
        """``place`` is the picture processor and which of its two results.

        ``fast``: the video may be in fast motion.
        """
        self.height = height
        self.place = place
        self.audience = Audience()
        self.encoder: Encoding | None = None
        self.kbps = 0
        self._cards: list[Bitmap] = []
        self._dial: Dial | None = None
        self._fast = fast
        self._begin()

    def _begin(self) -> None:
        self.pace = Pace()
        self._pacer = Pacer()
        self._clock = Clock() if self._fast else None
        # Pictures that wait for their time, with the camera's own time.
        self.held: deque[tuple[float, int, Coded]] = deque()
        # When a picture went in, if none came out since. The chip may keep one
        # until it gets the next: only silence after new ones is a hang, a pause
        # of the camera is none.
        self._asked: float | None = None

    def join(self, new: Join | Move, other: Level | None = None) -> None:
        """Send this size to one more, or to one who gets that of ``other``."""
        if not self.audience.wanted:
            self._begin()
        self.told(Bitrate(new.kbps))
        if isinstance(new, Join):
            self.audience.join(new)
        elif other:
            self.audience.expect(new.number, other.audience)
        # It starts with a keyframe: now, not in two seconds.
        self.told(Refresh())

    def start(self, encoder: Encoding) -> None:
        """Make this size from now on."""
        self.encoder = encoder
        encoder.show(self._cards)
        if self._dial:
            encoder.turn(self._dial)

    def stop(self) -> None:
        """Do not make it any more."""
        if self.encoder:
            self.encoder.close()
            self.encoder = None
        self.held.clear()
        self._asked = None

    def told(self, message: Message) -> None:
        """Do what a message says, now or once it is made."""
        encoder = self.encoder
        match message:
            case Refresh():
                if encoder:
                    encoder.refresh()
            case Bitrate():
                self.kbps = message.kbps
                if encoder:
                    encoder.set_bitrate(message.kbps)
            case Dial():
                self._dial = message
                if encoder:
                    encoder.turn(message)
            case list():
                self._cards = message
                if encoder:
                    encoder.show(message)

    def work(self, ready: dict[int, int], *, behind: bool) -> int:
        """Move on what is finished; return how many pictures that makes."""
        if self.encoder is None:
            return 0
        already = len(self.held)
        now = time.monotonic()
        before = self.encoder.taken
        for coded in self.encoder.work(ready):
            self._asked = None
            if behind:
                # At once, and none of these says how long the chip takes.
                self._pacer, due = Pacer(), now
            else:
                due = self._pacer.due(coded.ms, now)
            ms = self._clock.time(coded.ms, due) if self._clock else coded.ms
            shown = Coded(ms, coded.key, bytes(coded.data))
            self.held.append((due, coded.ms, shown))
        new = self.encoder.taken > before and self.encoder.inside
        if self._asked is None and new:
            self._asked = now
        if self._asked is not None and now - self._asked >= STALL_S:
            msg = "the video chip does not answer"
            raise ChipError(msg)
        return len(self.held) - already

    def send(self, now: float, *, live: bool) -> bool:
        """Send what is due; True if somebody had another size before."""
        moved = False
        while self.held and self.held[0][0] <= now:
            _, ms, coded = self.held.popleft()
            moved |= self.audience.show(coded, ms, live=live)
            self.pace.went(ms)
        return moved

    def report(self, left_out: int) -> None:
        """Say how the video flows, every few seconds."""
        if self.encoder is None:
            return
        if report := self.pace.report(left_out + self.encoder.left_out):
            soft = self.encoder.soft
            _tell({"height": self.height, **report, "by_processor": soft})


class Relay:
    """Carries video from the camera's ffmpeg through the chip to who watches."""

    def __init__(  # noqa: PLR0913
        self,
        source: Source,
        levels: Sequence[Level],
        camera: IO[bytes],
        messages: Messages,
        *,
        fps: int,
        tone: Tone = AS_IT_IS,
        reader: FlvReader | RawReader | None = None,
        sound: IO[bytes] | None = None,
        start: IO[bytes] | None = None,
    ) -> None:
        """``messages`` come while it runs, and ``start`` brings the buffer."""
        self._source = source
        self._levels = {level.height: level for level in levels}
        self._fps = fps
        self._tone = tone
        self._toners: dict[int, Toner] = {}
        # How many picture processors still need a picture.
        self._needed: dict[int, int] = {}
        source.waiting = self._waiting
        self._start = start
        self._stored = TsReader()
        self._splice = Splice() if start else None
        self.camera_came = self.shown = False
        self._reader = reader or FlvReader()
        self._messages = messages
        # What still comes in, and who takes it.
        self._camera, self._sound = camera.fileno(), sound
        # The buffer comes first: it is older than what the camera sends.
        self._inputs = {start.fileno(): self._buffered} if start else {}
        self._inputs |= {self._camera: self._video, messages.fileno: self._told}
        if sound:
            self._inputs[sound.fileno()] = self._heard_sound
        # When the last picture came out, and when one went into the decoder, if
        # none came out since (see ``Level``).
        self._heard = time.monotonic()
        self._asked: float | None = None
        # What has news in this round, by the number of its device.
        self._ready: dict[int, int] = {}
        self._follow()

    def _waiting(self) -> int:
        """Return how many pictures the slowest of the encoders has."""
        return max((e.inside for e in self._encoders()), default=0)

    def _encoders(self) -> list[Encoding]:
        return [each.encoder for each in self._levels.values() if each.encoder]

    def run(self) -> None:
        """Run until the camera's video ends."""
        while True:
            ended = self._camera not in self._inputs
            poll = select.poll()
            self._source.watch(poll)
            for encoder in self._encoders():
                encoder.watch(poll)
            for source in self._inputs:
                poll.register(source, select.POLLIN)
            wait = DRAIN_S if ended else STALL_S
            due = [level.held[0][0] for level in self._levels.values() if level.held]
            if due:
                wait = max(0.0, min(due) - time.monotonic())
            ready = self._ready = dict(poll.poll(wait * 1000))
            for source in [each for each in self._inputs if each in ready]:
                if source in self._inputs and not self._inputs[source]():
                    self._inputs.pop(source, None)
            self._work(ready)
            now = time.monotonic()
            self._send(now)
            if self._asked is not None and now - self._asked >= STALL_S:
                msg = "the video chip does not answer"
                raise ChipError(msg)
            if ended and not due and now - self._heard >= DRAIN_S:
                return

    def _send(self, now: float) -> None:
        """Send what is due."""
        live, moved = not self._source.behind, False
        for level in self._levels.values():
            moved |= level.send(now, live=live)
            level.report(self._source.left_out)
        if moved:  # perhaps nobody watches the other size any more
            self._arrange()

    # ------------------------------------------------- what is to be made ---

    def _told(self) -> int:
        count = self._messages.read()
        self._follow()
        return count

    def _follow(self) -> None:
        """Do what the messages say."""
        for height, message in self._messages:
            match message:
                case Join():
                    self._levels[message.height].join(message)
                case Move():
                    self._move(message)
                case Leave():
                    for level in self._levels.values():
                        level.audience.leave(message.number)
                case _:
                    self._levels[height].told(message)
        self._arrange()

    def _move(self, move: Move) -> None:
        """Send somebody another size, once that has a keyframe."""
        new = self._levels[move.height]
        for level in self._levels.values():
            level.audience.forget(move.number)
        for level in self._levels.values():
            if move.number not in level.audience:
                continue
            if level is new:  # it was to get another one, but has not yet
                level.told(Bitrate(move.kbps))
            else:
                new.join(move, level)

    def _arrange(self) -> None:
        """Make the sizes that somebody watches, and no others."""
        raw = self._source.shape
        if raw is None:
            return
        for level in self._levels.values():
            if level.encoder and not level.audience.wanted:
                self._stop(level)
        for level in self._levels.values():
            if not level.audience.wanted:
                continue
            try:
                if level.encoder is None:
                    self._make(level, raw, soft=not self._on_chip(level, raw))
                elif level.encoder.soft and self._free_for(level, raw) >= 0:
                    # Whoever needed the chip's memory is gone.
                    self._stop(level)
                    self._make(level, raw)
            except (ChipError, OSError) as err:
                if not self._encoders():
                    raise
                # The others go on.
                level.audience.disappoint(err)

    @staticmethod
    def _free_for(level: Level, raw: Shape) -> float:
        """Return what is left of the chip's memory if it makes this size too."""
        free = free_mb()
        needed = _encoder_mb(_smaller(raw, level.height)) + SPARE_MB
        return 0 if free is None else free - needed

    def _on_chip(self, level: Level, raw: Shape) -> bool:
        """Whether the chip encodes this size as well; make room if that helps.

        The processor could not keep up with a large one, but it can take over
        a small one from the chip.
        """
        if (left := self._free_for(level, raw)) >= 0:
            return True
        on_chip = [
            each
            for each in self._levels.values()
            if each.encoder and not each.encoder.soft
        ]
        smaller = []
        for each in on_chip:
            shape = _smaller(raw, each.height)
            if left < 0 and each.height < level.height and _small(shape):
                smaller.append(each)
                left += _encoder_mb(shape)
        if left < 0:
            # A large one is left to the chip, which says why it cannot be made.
            return not (on_chip and _small(_smaller(raw, level.height)))
        for each in smaller:
            self._stop(each)
            self._make(each, raw, soft=True)
        return True

    def _stop(self, level: Level) -> None:
        # What opens next may get the number of what closes here, and has no news
        # yet. Whatever else has some says so again in the next round.
        self._ready.clear()
        processor, out = level.place
        level.stop()
        self._toners[processor].close(out)

    def _make(self, level: Level, raw: Shape, *, soft: bool = False) -> None:
        processor, out = level.place
        if (toner := self._toners.get(processor)) is None:
            source = self._source
            shapes = [
                _smaller(raw, each.height)
                for each in self._levels.values()
                if each.place[0] == processor
            ]
            toner = Toner(toners()[processor], self._tone, raw, source, shapes)
            self._toners[processor] = toner
            if isinstance(source, Filtered):
                source.maps = toner.maps
        toned = toner.open(out)
        try:
            encoder: Encoding
            if soft:
                encoder = SoftEncoder(toned, fps=self._fps, kbps=level.kbps)
            else:
                path = find_devices(ENCODER)[0]
                encoder = Encoder(path, toned, fps=self._fps, kbps=level.kbps)
        except BaseException:
            toner.close(out)
            raise
        level.start(encoder)

    # ------------------------------------------------------ what comes in ---

    def _heard_sound(self) -> int:
        assert self._sound is not None  # noqa: S101
        samples = os.read(self._sound.fileno(), PIPE_SIZE)
        if samples and not self._source.old_sound:
            for level in self._levels.values():
                level.audience.hear(samples)
        return len(samples)

    def _video(self) -> int:
        count = os.readinto(self._camera, self._reader.room)
        for coded in self._reader.feed(count):
            self.camera_came = True
            if self._splice is None:
                self._decode(coded)
                continue
            for picture in self._splice.camera(coded):
                self._decode(picture)
        if self._start and (not count or (self._splice and self._splice.done)):
            self._leave_buffer()
        return count

    def _decode(self, coded: Coded) -> None:
        for level in self._levels.values():
            if level.audience.wanted:
                level.pace.came(coded.ms)
        before = self._source.taken
        self._source.decode(coded)
        if self._asked is None and self._source.taken > before:
            self._asked = time.monotonic()

    def _buffered(self) -> int:
        """Take what is in the video buffer, until the camera is there."""
        assert self._start is not None  # noqa: S101
        assert self._splice is not None  # noqa: S101 - they come together
        block = os.read(self._start.fileno(), PIPE_SIZE)
        for coded in self._stored.feed(block):
            for picture in self._splice.buffer(coded):
                self._decode(picture)
        if self._splice.done or not block:
            self._leave_buffer()
        return len(block)

    def _leave_buffer(self) -> None:
        """Tell Home Assistant that no more is needed."""
        if self._start:
            self._inputs.pop(self._start.fileno(), None)
            self._start.close()
            self._start = None

    # ------------------------------------------------- what the chip does ---

    def _work(self, ready: dict[int, int]) -> None:
        """Move on what is finished in each part of the chip."""
        self._ready = ready
        source = self._source
        known, done = source.shape, source.done
        for picture in source.work(ready):
            self._needed[picture.number] = len(self._toners)
            for toner in self._toners.values():
                toner.put(picture)
            if not self._toners:
                source.free(picture.number)
        if source.done > done:
            self._heard, self._asked = time.monotonic(), None
        if source.shape is not known:
            self._arrange()
        for level in self._levels.values():
            try:
                came = level.work(ready, behind=source.behind)
            except ChipError as err:
                self._go_on_without(level, err)
                continue
            if came:
                self._heard, self.shown = time.monotonic(), True
        self._give_back()

    def _go_on_without(self, level: Level, err: ChipError) -> None:
        """Give up one size if there are others; raise if it is the last one."""
        if level.audience.always or len(self._encoders()) == 1:
            raise err
        level.audience.disappoint(err)
        self._arrange()

    def _give_back(self) -> None:
        """Free the pictures that every picture processor is done with."""
        for toner in self._toners.values():
            for number in toner.used():
                self._needed[number] -= 1
                if not self._needed[number]:
                    self._source.free(number)


def _smaller(raw: Shape, height: int) -> Shape:
    """Return what a picture of this height is like; never a larger one."""
    height = min(height, raw.height)
    width = round(raw.width * height / raw.height / 2) * 2
    return Shape(width, height, -(-width // LINE_ALIGN) * LINE_ALIGN)


def _start_camera(
    command: Sequence[str], stdin: int = subprocess.DEVNULL
) -> tuple[subprocess.Popen[bytes], IO[bytes] | None]:
    """Start the camera's ffmpeg; return it and where its sound comes out."""
    if SOUND not in command:
        return _spawn(command, stdin, subprocess.PIPE), None
    ears, mouth = os.pipe()
    command = [f"pipe:{mouth}" if part == SOUND else part for part in command]
    try:
        camera = _spawn(command, stdin, subprocess.PIPE, keep=mouth)
    finally:
        os.close(mouth)
    return camera, os.fdopen(ears, "rb", 0)


def _start_ffmpegs(
    options: argparse.Namespace, command: Sequence[str]
) -> tuple[subprocess.Popen[bytes], IO[bytes] | None, subprocess.Popen[bytes] | None]:
    """Start what brings the camera's video, and what filters it if that is more."""
    cleaner = None
    options.buffered = bool(options.raw and options.start and not options.filter)
    if options.buffered:
        with options.start as buffer:
            camera, sound = _start_camera(command, buffer.fileno())
        options.start = None
    else:
        camera, sound = _start_camera(command)
    if options.filter:
        cleaner = _spawn(options.filter, subprocess.PIPE, subprocess.PIPE)
    return camera, sound, cleaner


def _set_up(
    options: argparse.Namespace, cleaner: subprocess.Popen[bytes] | None
) -> tuple[Source, list[Level], FlvReader | RawReader]:
    """Return what the pictures come from, what is made of them, and who reads."""
    # Where each size is made. At night there is one picture processor for all,
    # because the pictures are in its memory.
    places = [(0, 0), (0, 1)] if options.raw else [(0, 0), (1, 0), (1, 1)]
    levels = [
        Level(height, place, fast=bool(options.start))
        for height, place in zip(options.heights, places, strict=False)
    ]
    if options.always:
        levels[0].audience.always = True
        levels[0].kbps = options.always
    source: Source
    if options.raw:
        width, height = options.raw
        line = -(-width // LINE_ALIGN) * LINE_ALIGN
        shape = Shape(width, height, line)
        if cleaner is None:
            source = Filtered(shape, buffered=options.buffered)
            return source, levels, RawReader(width, height, options.fps)
    source = decoder = Decoder(find_devices(DECODER)[0], catch_up=bool(options.start))
    if cleaner:
        source = Cleaned(decoder, shape, cleaner, options.fps, options.tone)
        options.tone = AS_IT_IS  # once is enough
    return source, levels, FlvReader()


def _alone() -> None:
    """Wait until no other of these programs runs; this lasts until the end."""
    lock = os.open(__file__, os.O_RDONLY | os.O_CLOEXEC)
    end = time.monotonic() + LOCK_S
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() > end:
                msg = "the video chip already makes another video"
                raise ChipError(msg) from None
            time.sleep(0.05)
        else:
            return


def main(argv: Sequence[str]) -> int:
    """Run the ffmpegs and the chip between them."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--fps", type=int, required=True)
    # What can be made, the largest first.
    parser.add_argument("--heights", type=_numbers, required=True)
    # Make the largest with this bitrate also if nobody watches: a test.
    parser.add_argument("--always", type=int, default=0)
    parser.add_argument(
        "--tone", type=lambda text: Tone(**json.loads(text)), default=AS_IT_IS
    )
    # A pipe with the video buffer from its last keyframe on.
    parser.add_argument("--start", type=lambda fd: os.fdopen(int(fd), "rb", 0))
    # ffmpeg hands over finished pictures of this size.
    parser.add_argument("--raw", type=_numbers)
    # It is this one, and it gets them from the chip; not the camera's ffmpeg.
    parser.add_argument("--filter", type=json.loads)
    options, command = parser.parse_known_args(argv)
    command = command[command.index("--") + 1 :]
    if not present():
        print("no video chip", file=sys.stderr)  # noqa: T201
        return 1
    sys.setswitchinterval(TURN_S)
    # ffmpeg takes a second to connect: start it before anything else.
    camera, sound, cleaner = _start_ffmpegs(options, command)
    assert camera.stdout is not None  # noqa: S101
    messages = Messages(sys.stdin.buffer)
    try:
        # And then those for who watches.
        messages.read()
        _alone()
        source, levels, reader = _set_up(options, cleaner)
        relay = Relay(
            *(source, levels, camera.stdout, messages),
            fps=options.fps,
            tone=options.tone,
            reader=reader,
            sound=sound,
            start=options.start,
        )
        relay.run()
        source.close()
        for level in levels:
            level.audience.end()
            if level.encoder and level.encoder.soft:
                level.stop()  # Python must not end in the middle of its work
    except BaseException as err:
        # What ffmpeg says about the closed pipes would hide the reason.
        for ffmpeg in filter(None, (camera, cleaner)):
            ffmpeg.kill()
            ffmpeg.wait()
        if not isinstance(err, (ChipError, OSError, ValueError)):
            raise
        at = traceback.extract_tb(err.__traceback__)[-1]
        where = "" if isinstance(err, ChipError) else f" ({at.name}, line {at.lineno})"
        print(f"{type(err).__name__}: {err}{where}", file=sys.stderr)  # noqa: T201
        return 1
    if not relay.camera_came:
        print("no video came", file=sys.stderr)  # noqa: T201
        return NO_CAMERA
    if not relay.shown:
        print("no video came out", file=sys.stderr)  # noqa: T201
        return 1
    return 0


def _numbers(text: str) -> list[int]:
    """Read numbers with an x between them."""
    return [int(part) for part in text.split("x")]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
