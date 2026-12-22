"""How much video a controller's connection carries.

A live view starts with little, so that the first picture arrives at once. Then
it gets more every second for as long as nothing is lost on the way, up to what
the picture is worth. If packets get lost, it gets less and is then raised only
slowly: a lost packet stops the picture until the next keyframe.
"""

from __future__ import annotations

from typing import Final

# Less makes no picture that is worth looking at.
LEAST_KBPS: Final = 500
# Losing so many percent now and then is what radio does.
FEW_LOST: Final = 2
MANY_LOST: Final = 10
# How it grows every second: until the first loss, and after one.
QUICKLY: Final = 2.0
SLOWLY: Final = 1.08


class Bandwidth:
    """The bitrate of one live view; ask for it once a second."""

    def __init__(self, first: int, most: int) -> None:
        """Start with ``first`` kbit/s, and never send more than ``most``."""
        self.most = most
        self.kbps = min(first, most)
        self._growth = QUICKLY
        self._heard = False

    def adapt(self, lost: int | None) -> int:
        """Return the bitrate for the next second.

        ``lost`` is the share of packets in percent that did not arrive in the
        last one, None if the controller did not say. One that never does gets
        everything, like a controller without losses.
        """
        if lost is None:
            if self._heard:
                return self.kbps
            lost = 0
        else:
            self._heard = True
        kbps = float(self.kbps)
        if lost > MANY_LOST:
            kbps *= 1 - lost / 200
        elif lost <= FEW_LOST:
            kbps *= self._growth
        if lost > FEW_LOST:
            self._growth = SLOWLY
        self.kbps = min(self.most, max(LEAST_KBPS, round(kbps)))
        return self.kbps
