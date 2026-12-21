"""Talkback: HomeKit's Opus payloads re-packetized into Protect's session.

iOS sends Opus (24 kHz) over SRTP; HAP-python decrypts it and hands over
each payload. Protect's talkback session takes plain RTP with Opus at the
Intercom's own IP, UDP 8181 (#21, live test 1). Opus RTP always runs on a
48 kHz clock (RFC 7587), so the payloads pass through unchanged: new
header, timestamps stepped by 48 per millisecond of audio. Packets go out
as they arrive, never in bursts.
"""

from __future__ import annotations

import asyncio
import logging
import random
import socket
import struct
from collections.abc import Awaitable, Callable
from typing import Final

_LOGGER = logging.getLogger(__name__)

OPUS_PAYLOAD_TYPE: Final = 111
RTP_VERSION: Final = 0x80
# After a failure the next words try again, but not every packet.
RETRY_S: Final = 5.0

type SessionOpener = Callable[[], Awaitable[tuple[str, int]]]


def rtp_header(seq: int, timestamp: int, ssrc: int) -> bytes:
    """Build a minimal RTP header for one Opus packet."""
    return struct.pack(
        "!BBHII",
        RTP_VERSION,
        OPUS_PAYLOAD_TYPE,
        seq & 0xFFFF,
        timestamp & 0xFFFFFFFF,
        ssrc,
    )


class TalkbackForwarder:
    """Forward one live session's return audio to the Intercom.

    The Protect session is opened on the first packet, so a live view
    nobody talks in costs nothing. Packets that arrive while it opens are
    dropped (a few tens of milliseconds of speech).
    """

    def __init__(self, open_session: SessionOpener, packet_ms: int) -> None:
        """Forward with ``packet_ms`` of audio per packet."""
        self._open_session = open_session
        self._step = 48 * packet_ms
        self._seq = random.randint(0, 0xFFFF)  # noqa: S311 - not crypto
        self._ts = random.randint(0, 0xFFFFFFFF)  # noqa: S311
        self._ssrc = random.randint(1, 0xFFFFFFFF)  # noqa: S311
        self._sock: socket.socket | None = None
        self._target: tuple[str, int] | None = None
        self._opening: asyncio.Task[None] | None = None
        self._retry_at: float | None = None
        self.packets = 0

    @property
    def failed(self) -> bool:
        """Whether the last attempt failed."""
        return self._retry_at is not None

    def _fail(self) -> None:
        self._retry_at = asyncio.get_running_loop().time() + RETRY_S
        self.close()

    def send(self, payload: bytes) -> None:
        """Forward one payload; called on the event loop."""
        if self._sock is None or self._target is None:
            loop = asyncio.get_running_loop()
            if self._opening is None and loop.time() >= (self._retry_at or 0):
                self._opening = loop.create_task(self._open())
            return
        try:
            self._sock.sendto(
                rtp_header(self._seq, self._ts, self._ssrc) + payload, self._target
            )
        except BlockingIOError:
            pass  # a lost packet, like on any network
        except OSError as err:
            _LOGGER.warning("Talkback: sending to the Intercom failed: %s", err)
            self._fail()
            return
        self._seq += 1
        self._ts += self._step
        self.packets += 1

    async def _open(self) -> None:
        try:
            host, port = await self._open_session()
        except Exception as err:  # noqa: BLE001 - live view goes on without it
            _LOGGER.warning("Talkback: Protect did not open a session: %s", err)
            self._opening = None
            self._fail()
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)  # noqa: FBT003
        self._sock = sock
        self._target = (host, port)
        self._opening = None
        self._retry_at = None
        _LOGGER.debug("Talkback: forwarding to the Intercom, UDP %s", port)

    def close(self) -> None:
        """End forwarding."""
        if self._opening is not None and not self._opening.done():
            self._opening.cancel()
        if self._sock is not None:
            self._sock.close()
        self._sock = None
        self._opening = None
