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
import contextlib
import json
import logging
import socket
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Self

import pylibsrtp
from pyhap.camera_talkback import is_allowed_sender, parse_rtp_packet

from .ffmpeg import tlv_int
from .night import Making

_LOGGER = logging.getLogger(__name__)

# A controller that was heard and is silent for this long is gone.
IDLE_S: Final = 30.0
# Some networks drop RTCP; such a live view ends at the latest after this.
UNHEARD_S: Final = 3600.0
CHECK_S: Final = 10.0
MAX_PACKET: Final = 2048
# Packets taken per wake-up, so a flood cannot hold the event loop.
MAX_BURST: Final = 32
RTCP_TYPES: Final = range(192, 224)
_REPORTS: Final = {200: 28, 201: 8}  # where their blocks start (RFC 3550)
_REPORT_BLOCK: Final = 24
_PICTURE_LOSS: Final = 206
_VIDEO_CLOCK_KHZ: Final = 90
# Reports of ``chip.py`` that are kept, one every 5 s.
PACES: Final = 12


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
        self.jitter_ms = 0
        self.worst_jitter_ms = 0
        # How often it could not go on without a new keyframe.
        self.keyframe_requests = 0

    @classmethod
    def of(cls, config: dict[str, Any]) -> Self | None:
        """Return one for a live view, which works without it too."""
        try:
            return cls(base64.b64decode(str(config["v_srtp_key"])))
        except (KeyError, ValueError, pylibsrtp.Error) as err:
            _LOGGER.debug("Cannot read the controller's reports: %s", type(err))
            return None

    def packet(self, data: bytes) -> None:
        """Take one packet with one or more reports."""
        try:
            data = self._session.unprotect_rtcp(data)
        except pylibsrtp.Error:
            self.unreadable += 1
            return
        while len(data) >= 4:  # noqa: PLR2004 - a header
            count, kind = data[0] & 0x1F, data[1]
            size = 4 + 4 * int.from_bytes(data[2:4])
            if kind == _PICTURE_LOSS:
                self.keyframe_requests += 1
            elif kind in _REPORTS and count:
                self._block(data[_REPORTS[kind] : size][:_REPORT_BLOCK])
            data = data[size:]

    def _block(self, block: bytes) -> None:
        if len(block) < _REPORT_BLOCK:
            return
        self.reports += 1
        self.lost = int.from_bytes(block[5:8], signed=True)
        self.worst_loss_percent = max(
            self.worst_loss_percent, round(block[4] * 100 / 256)
        )
        self.jitter_ms = round(int.from_bytes(block[12:16]) / _VIDEO_CLOCK_KHZ)
        self.worst_jitter_ms = max(self.worst_jitter_ms, self.jitter_ms)

    def facts(self) -> dict[str, int]:
        """For the diagnostics."""
        return {
            "reports": self.reports,
            "unreadable": self.unreadable,
            "packets_lost": self.lost,
            "worst_loss_percent": self.worst_loss_percent,
            "jitter_ms": self.jitter_ms,
            "worst_jitter_ms": self.worst_jitter_ms,
            "keyframe_requests": self.keyframe_requests,
        }


@dataclass(slots=True)
class LiveView:
    """One running live view."""

    source: str
    config: dict[str, Any]
    started: float
    process: asyncio.subprocess.Process | None = None
    restarts: int = 0
    making: Making = Making.COPY
    heard: float | None = None
    rtcp: UdpListener | None = None
    timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    channel: str = ""
    reception: Reception | None = None
    pace: deque[object] = field(default_factory=lambda: deque(maxlen=PACES))

    def take_pace(self, report: str) -> None:
        """Keep a report of ``chip.py``."""
        with contextlib.suppress(ValueError):
            self.pace.append(json.loads(report))

    def facts(self) -> dict[str, object]:
        """For the diagnostics: no address and no key."""
        config = self.config
        return {
            "asked_for": f"{config.get('width')}x{config.get('height')}"
            f"@{config.get('fps')}",
            "asked_for_kbps": tlv_int(config.get("v_max_bitrate"), 0),
            "channel": self.channel,
            "video": str(self.making),
            "restarts": self.restarts,
            "received": self.reception.facts() if self.reception else None,
            "chip": list(self.pace),
        }

    def silent_since(self, now: float) -> str | None:
        """Why nobody watches any more, None while someone does."""
        if self.heard is not None:
            silent = now - self.heard
            return f"no sign of it for {silent:.0f} s" if silent >= IDLE_S else None
        if now - self.started >= UNHEARD_S:
            return "it never reported back"
        return None

    def close(self) -> None:
        """Release the port and the timer."""
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.rtcp is not None:
            with contextlib.suppress(OSError):
                self.rtcp.close()
            self.rtcp = None
