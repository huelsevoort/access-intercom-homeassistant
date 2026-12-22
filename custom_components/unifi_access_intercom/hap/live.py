"""Hear the controller during a live view: signs of life and its voice.

An iPhone that leaves the network never says goodbye, and ffmpeg would send
to it for ever. While it watches, it reports how the stream arrives (RTCP)
about twice a second, so silence means it is gone. Its voice comes to a
second socket. Both sockets live on the event loop: HAP-python's receiver
needs a thread, and stopping that blocks the loop for up to half a second.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
import time
from collections import Counter
from collections.abc import Callable
from typing import Any, Final, Self

import pylibsrtp
from pyhap.camera_talkback import is_allowed_sender, parse_rtp_packet

_LOGGER = logging.getLogger(__name__)

MAX_PACKET: Final = 2048
# Packets taken per wake-up, so a flood cannot hold the event loop.
MAX_BURST: Final = 32
RTCP_TYPES: Final = range(192, 224)
_REPORTS: Final = {200: 28, 201: 8}  # where their blocks start (RFC 3550)
_REPORT_BLOCK: Final = 24
# ffmpeg's reports tell the time as in NTP: seconds since 1900.
_NTP_EPOCH: Final = 2208988800
# A longer way there and back is no measurement but nonsense in a report.
MAX_ROUND_TRIP_S: Final = 10
# What else it may ask for, by kind and format (RFC 4585 and 5104).
_FEEDBACK: Final = {205: "transport", 206: "picture"}
_KEYFRAME_REQUESTS: Final = {(206, 1), (206, 4)}  # PLI, FIR
_BITRATE_REQUEST: Final = (205, 3)  # TMMBR
_BITRATE_AT: Final = 16


class UdpListener:
    """Take the packets one controller sends to a UDP port."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        controller: str,
        on_packet: Callable[[bytes], None],
        port: int = 0,
    ) -> None:
        """Bind ``port`` (0: any free one); raises OSError if it is taken."""
        self._loop = loop
        self._controller = controller
        self._on_packet = on_packet
        ipv6 = ":" in controller
        self._sock = socket.socket(
            socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_DGRAM
        )
        try:
            self._sock.setblocking(False)  # noqa: FBT003
            # All interfaces, as HAP-python does; other senders are dropped.
            self._sock.bind(("::" if ipv6 else "0.0.0.0", port))  # noqa: S104
        except OSError:
            self._sock.close()
            raise

    @property
    def port(self) -> int:
        """The local port."""
        return int(self._sock.getsockname()[1])

    def start(self) -> None:
        """Take packets from now on."""
        self._loop.add_reader(self._sock, self._readable)

    def close(self) -> None:
        """Stop and release the port (idempotent)."""
        if self._sock.fileno() >= 0:
            self._loop.remove_reader(self._sock)
            self._sock.close()

    def _readable(self) -> None:
        for _ in range(MAX_BURST):
            try:
                data, sender = self._sock.recvfrom(MAX_PACKET)
            except OSError:  # nothing left (BlockingIOError) or an ICMP error
                return
            if is_allowed_sender(sender, self._controller):
                self._on_packet(data)


class TalkbackReceiver:
    """The controller's voice: SRTP to Opus payloads, on the event loop.

    Implements ``pyhap.camera_talkback.TalkbackReceiverProtocol``.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        srtp_key_and_salt: bytes,
        controller: str,
        on_payload: Callable[[bytes], None],
    ) -> None:
        """Bind a free port; HAP-python tells it to the controller."""
        self._session = pylibsrtp.Session(
            pylibsrtp.Policy(
                key=srtp_key_and_salt, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND
            )
        )
        self._on_payload = on_payload
        self._listener = UdpListener(loop, controller, self._packet)
        self.opened_at = loop.time()
        self.on_heard: Callable[[], None] = lambda: None
        self.rejected = 0

    @property
    def local_port(self) -> int:
        """The port the controller sends to."""
        return self._listener.port

    def start(self, audio_config: dict[str, Any]) -> None:  # noqa: ARG002
        """Start receiving."""
        self._listener.start()

    def stop(self) -> None:
        """Stop receiving and release the port."""
        self._listener.close()

    def _packet(self, data: bytes) -> None:
        self.on_heard()
        if len(data) > 1 and data[1] in RTCP_TYPES:
            return
        try:
            payload = parse_rtp_packet(self._session.unprotect(data)).payload
        except (pylibsrtp.Error, ValueError) as err:
            if self.rejected == 0:
                _LOGGER.debug("Talkback: dropping a packet: %s", err)
            self.rejected += 1
            return
        self._on_payload(payload)


class Reception:
    """How the video arrives, from the controller's reports about it (RTCP)."""

    def __init__(self, srtp_key_and_salt: bytes) -> None:
        """Take the key of the video: the controller encrypts its reports with it."""
        self._session = pylibsrtp.Session(
            pylibsrtp.Policy(
                key=srtp_key_and_salt, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND
            )
        )
        self.reports = 0
        self.unreadable = 0
        # Packets that never arrived, and the worst share between two reports.
        self.lost = 0
        self.worst_loss_percent = 0
        self._loss: float | None = None
        # The way there and back, if the reports tell; last, shortest, longest.
        self.round_trip_ms: tuple[int, int, int] | None = None
        # As reported. By RFC 3550 the unit is 1/90000 s, but then the Home app on
        # a Mac reported ten times what ping measured on the same way.
        self.jitter = 0
        self.worst_jitter = 0
        # How often it asked for a new keyframe, because it cannot go on.
        self.keyframe_requests = 0
        # The bitrate it asked for last, and how often it said anything else.
        self.wanted_kbps: int | None = None
        self.other_feedback: Counter[str] = Counter()

    @classmethod
    def of(cls, config: dict[str, Any]) -> Self | None:
        """Return one for a live view, which works without it too."""
        try:
            return cls(base64.b64decode(str(config["v_srtp_key"])))
        except (KeyError, ValueError, pylibsrtp.Error) as err:
            _LOGGER.debug("Cannot read the controller's reports: %s", type(err))
            return None

    def take_loss(self) -> float | None:
        """Return the worst share lost since the last call; None without a report.

        In percent. A single packet can be a small part of one.
        """
        loss, self._loss = self._loss, None
        return loss

    def packet(self, data: bytes) -> bool:
        """Take one packet with one or more reports.

        True if the controller asks for a new keyframe.
        """
        try:
            data = self._session.unprotect_rtcp(data)
        except pylibsrtp.Error:
            self.unreadable += 1
            return False
        before = self.keyframe_requests
        while len(data) >= 4:  # noqa: PLR2004 - a header
            count, kind = data[0] & 0x1F, data[1]
            size = 4 + 4 * int.from_bytes(data[2:4])
            if kind in _FEEDBACK:
                self._feedback(kind, count, data[:size])
            elif kind in _REPORTS and count:
                self._block(data[_REPORTS[kind] : size][:_REPORT_BLOCK])
            data = data[size:]
        return self.keyframe_requests > before

    def _feedback(self, kind: int, form: int, data: bytes) -> None:
        if (kind, form) in _KEYFRAME_REQUESTS:
            self.keyframe_requests += 1
        elif (kind, form) == _BITRATE_REQUEST and len(data) >= _BITRATE_AT + 4:
            # 6 bits of exponent, 17 of mantissa, 9 of overhead per packet.
            entry = int.from_bytes(data[_BITRATE_AT : _BITRATE_AT + 4])
            self.wanted_kbps = ((entry >> 9 & 0x1FFFF) << (entry >> 26)) // 1000
        else:
            self.other_feedback[f"{_FEEDBACK[kind]} {form}"] += 1

    def _block(self, block: bytes) -> None:
        if len(block) < _REPORT_BLOCK:
            return
        self.reports += 1
        self.lost = int.from_bytes(block[5:8], signed=True)
        loss = block[4] * 100 / 256
        self._loss = max(self._loss or 0, loss)
        self.worst_loss_percent = max(self.worst_loss_percent, round(loss))
        self.jitter = int.from_bytes(block[12:16])
        self.worst_jitter = max(self.worst_jitter, self.jitter)
        self._round_trip(int.from_bytes(block[16:20]), int.from_bytes(block[20:24]))

    def _round_trip(self, sent: int, waited: int) -> None:
        """Work out how long ffmpeg's last report was on its way, and this one.

        In 1/65536 s: when it was sent, and how long this one came after it.
        """
        now = round((time.time() + _NTP_EPOCH) * 65536)
        took = (now - sent - waited) % (1 << 32) / 65536
        if sent and took < MAX_ROUND_TRIP_S:
            ms = round(took * 1000)
            _, least, most = self.round_trip_ms or (ms, ms, ms)
            self.round_trip_ms = (ms, min(least, ms), max(most, ms))

    def facts(self) -> dict[str, object]:
        """For the diagnostics."""
        return {
            "reports": self.reports,
            "unreadable": self.unreadable,
            "packets_lost": self.lost,
            "worst_loss_percent": self.worst_loss_percent,
            "jitter": self.jitter,
            "worst_jitter": self.worst_jitter,
            "round_trip_ms": self.round_trip_ms,
            "keyframe_requests": self.keyframe_requests,
            "wanted_kbps": self.wanted_kbps,
            "other_feedback": dict(self.other_feedback),
        }
