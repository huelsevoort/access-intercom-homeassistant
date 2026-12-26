"""What happened around each Ring, to the tenth of a second (diagnostics).

Whether a HomePod says who is at the door is up to the Home hub, which sees
only what it gets from here: motion, the Ring, the recording, a picture. The
journal has whole seconds and is soon full of recordings, so what belongs to a
Ring is kept here on its own. Controllers are numbered, as diagnostics hold no
addresses; the debug log says which is which.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

_LOGGER = logging.getLogger(__name__)

BEFORE_S: Final = 120.0
AFTER_S: Final = 60.0
RINGS: Final = 20
# More than happens in two minutes, unless something is wrong.
EVENTS: Final = 100


@dataclass(slots=True)
class _Ring:
    """One Ring and what happened around it."""

    at: float
    when: str
    events: list[tuple[float, str]] = field(default_factory=list)


class RingTimeline:
    """Keep what happens, and hold on to what is close to a Ring."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Know no Ring yet."""
        self._clock = clock
        self._last: deque[tuple[float, str]] = deque(maxlen=EVENTS)
        self._rings: deque[_Ring] = deque(maxlen=RINGS)
        self._controllers: dict[str, int] = {}

    def add(self, text: str) -> None:
        """Note something; ``text`` must not hold personal data."""
        now = self._clock()
        self._last.append((now, text))
        for ring in self._rings:
            if now - ring.at <= AFTER_S and len(ring.events) < 2 * EVENTS:
                ring.events.append((now, text))

    def ring(self, text: str) -> None:
        """Note a Ring, and keep what came before it."""
        self.add(text)
        now = self._last[-1][0]
        self._rings.append(
            _Ring(
                now,
                datetime.now(UTC).isoformat(timespec="milliseconds"),
                [event for event in self._last if now - event[0] <= BEFORE_S],
            )
        )

    def controller(self, address: str) -> str:
        """Return a name for a Home hub or iPhone that is no address."""
        number = self._controllers.get(address)
        if number is None:
            number = self._controllers[address] = len(self._controllers) + 1
            _LOGGER.debug("Controller %d is %s", number, address)
        return f"controller {number}"

    def as_diagnostics(self) -> list[dict[str, object]]:
        """Return the Rings, oldest first, with seconds before and after."""
        return [
            {
                "at": ring.when,
                "events": [f"{at - ring.at:+.1f} s {text}" for at, text in ring.events],
            }
            for ring in self._rings
        ]
