"""How much video a controller's connection carries.

A live view starts with little, so that the first picture arrives at once. Then
it gets more every second for as long as nothing is lost on the way, up to what
the picture is worth. A lost packet is not sent again: it stops the picture
until the next keyframe. So the first real loss makes the video smaller, and
the bitrate at which it happened is then approached only slowly.
"""

from __future__ import annotations

from typing import Final

# Less makes no picture that is worth looking at.
LEAST_KBPS: Final = 500
# Losing so many percent now and then is what radio does.
FEW_LOST: Final = 2
# What is left after more than that, less half the share that was lost.
LESS: Final = 0.8
# So much of the bitrate at which packets got lost should be fine.
SAFE: Final = 0.85
# How it grows every second: until the first loss, back to what should be fine,
# and from there on. If the last one was so many seconds ago, the connection has
# become better, and it grows as fast as back.
QUICKLY: Final = 2.0
BACK: Final = 1.08
SLOWLY: Final = 1.01
BETTER_S: Final = 20


class Bandwidth:
    """The bitrate of one live view; ask for it once a second."""

    def __init__(self, first: int, most: int) -> None:
        """Start with ``first`` kbit/s, and never send more than ``most``."""
        self.most = most
        self.kbps = min(first, most)
        self._safe: float | None = None
        # Seconds since it was lowered.
        self._since = 0
        self._heard = False

    def adapt(self, lost: float | None) -> int:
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
        # Right after it was lowered, what was on its way before is still lost.
        self._since += 1
        if lost > FEW_LOST and (self._safe is None or self._since > 1):
            self._since = 0
            self._safe = kbps * SAFE
            kbps *= LESS - lost / 200
        elif not lost:
            kbps = self._more(kbps)
        self.kbps = min(self.most, max(LEAST_KBPS, round(kbps)))
        return self.kbps

    def _more(self, kbps: float) -> float:
        if self._safe is None:
            return kbps * QUICKLY
        if kbps < self._safe:
            return min(self._safe, kbps * BACK)
        return kbps * (BACK if self._since > BETTER_S else SLOWLY)
