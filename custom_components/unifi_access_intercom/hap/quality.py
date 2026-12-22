"""Which channel a live view gets: by where the controller is.

The Home app does not say where it is, but it asks for longer sound packets on
a mobile connection. That, and the width an Apple Watch asks for, is what
Scrypted goes by as well. Someone else's Wi-Fi looks like the one at home.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Network, IPv6Network, ip_address
from typing import Any, Final

from .ffmpeg import HEIGHTS, tlv_int

# Milliseconds of sound per packet: 20 at home, 60 on a mobile connection.
AWAY_PACKET_MS: Final = 60
# Every Apple Watch is narrower than this.
WATCH_WIDTH: Final = 640


class Connection(StrEnum):
    """How a controller is connected."""

    HOME = "home"
    AWAY = "away"
    WATCH = "watch"


class Quality(StrEnum):
    """The channel the owner wants."""

    AUTO = "auto"  # as big as the controller asks for
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


_HEIGHTS: Final = dict(
    zip((Quality.LOW, Quality.MEDIUM, Quality.HIGH), HEIGHTS, strict=True)
)


@dataclass(frozen=True, slots=True)
class LiveQuality:
    """What the owner chose for live views."""

    home: Quality = Quality.AUTO
    away: Quality = Quality.AUTO
    # Whether an address outside the home network means away: right for a VPN,
    # wrong for a home with several networks.
    others_away: bool = False
    is_other: Callable[[str], bool] = lambda _address: False

    def connection(self, config: dict[str, Any]) -> Connection:
        """Say where the controller is that asked for ``config``."""
        if 0 < int(config.get("width") or 0) < WATCH_WIDTH:
            return Connection.WATCH
        if packet_ms(config) >= AWAY_PACKET_MS or (
            self.others_away and self.is_other(str(config.get("address", "")))
        ):
            return Connection.AWAY
        return Connection.HOME

    def height(self, connection: Connection, asked: int) -> int:
        """Return the height of the picture to send."""
        return _HEIGHTS.get(self.chosen(connection), asked)

    def low(self, connection: Connection) -> bool:
        """Whether such a view gets the smallest channel whatever it asks for."""
        return self.chosen(connection) is Quality.LOW

    def chosen(self, connection: Connection) -> Quality:
        """Return what the owner wants for such a view."""
        if connection is Connection.WATCH:
            return Quality.LOW
        return self.away if connection is Connection.AWAY else self.home


AS_ASKED: Final = LiveQuality()


def is_outside(networks: Sequence[IPv4Network | IPv6Network], address: str) -> bool:
    """Whether an address is in none of the networks; False if nobody can tell."""
    try:
        ip = ip_address(address)
    except ValueError:
        return False
    if not networks or ip.is_link_local or ip.is_loopback:
        return False
    return not any(ip in network for network in networks)


def packet_ms(config: dict[str, Any]) -> int:
    """Return how much sound the controller wants in a packet."""
    return tlv_int(config.get("a_packet_time"), 20)
