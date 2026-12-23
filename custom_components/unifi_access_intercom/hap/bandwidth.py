"""How much video a controller's connection carries.

A live view starts with little, so that the first picture arrives at once. Then
it gets more every second for as long as nothing is lost on the way, up to what
the picture is worth. A lost packet is not sent again: it stops the picture
until the next keyframe. So the first real loss makes the video smaller, and
the bitrate at which it happened is then approached only slowly.

A large picture with too few bits looks worse than a smaller one that gets all it
is worth, and on the video chip everybody who watches a size gets the same bits.
So a connection that carries little for a while gets the next smaller size.
"""

from __future__ import annotations

from typing import Final

# Less makes no picture that is worth looking at; a small one needs even less.
LEAST_KBPS: Final = 500
LEAST_SHARE: Final = 3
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
# With less than so many times what the next smaller picture is worth, for so many
# seconds, that one is better.
ENOUGH: Final = 1.25
SMALLER_S: Final = 3
# After so many seconds with all it is worth, a larger one is worth a try. Each
# time it turns out to be too much, the next try waits twice as long.
LARGER_S: Final = 10
LONGEST_S: Final = 320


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
        # For how many seconds it carried too little, or all.
        self._little = 0
        self._all = 0
        self._patience = LARGER_S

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
        least = min(LEAST_KBPS, self.most // LEAST_SHARE)
        self.kbps = min(self.most, max(least, round(kbps)))
        return self.kbps

    def too_little(self, smaller: int) -> bool:
        """Whether a picture worth ``smaller`` kbit/s would look better.

        Ask once a second. The low start is no reason, only a loss is.
        """
        little = self._safe is not None and self.kbps < smaller * ENOUGH
        self._little = self._little + 1 if little else 0
        return self._little >= SMALLER_S

    def plenty(self) -> bool:
        """Whether a larger picture is worth a try. Ask once a second."""
        self._all = self._all + 1 if self.kbps >= self.most else 0
        return self._all >= self._patience

    def resize(self, most: int, others: int = 0) -> None:
        """Go on with a picture that is worth ``most`` kbit/s.

        ``others`` get that many now, and keep them unless this one loses some.
        """
        self._little = self._all = 0
        if most < self.most:
            self._patience = min(2 * self._patience, LONGEST_S)
        else:
            # What got lost then may arrive now. If not, that shows soon.
            self._safe = None
            self.kbps = max(self.kbps, others)
        self.most = most
        self.kbps = min(self.kbps, most)

    def _more(self, kbps: float) -> float:
        if self._safe is None:
            return kbps * QUICKLY
        if kbps < self._safe:
            return min(self._safe, kbps * BACK)
        return kbps * (BACK if self._since > BETTER_S else SLOWLY)
