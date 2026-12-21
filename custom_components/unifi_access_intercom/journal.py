"""The last things that happened, for the diagnostics download.

Problems with a doorbell show up hours later ("it did not ring at noon").
The log is off or rotated by then, so the integration keeps a short list of
what matters in memory: connections lost and back, Rings and how they came,
live views, recordings, retries. Entries hold no names, ids, addresses or
keys, since people post diagnostics in public issues. Each entry goes to the
debug log as well.
"""

from __future__ import annotations

import collections
import logging
from collections.abc import Callable
from functools import partial
from typing import Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .hap.redact import redact

_LOGGER = logging.getLogger(__name__)

SIZE: Final = 200
_JOURNALS: HassKey[dict[str, Journal]] = HassKey(f"{DOMAIN}_journals")


class Journal:
    """A bounded list of events."""

    def __init__(self, size: int = SIZE) -> None:
        """Keep the last ``size`` events."""
        self._events: collections.deque[str] = collections.deque(maxlen=size)

    def add(self, area: str, text: str) -> None:
        """Note an event; ``text`` must not hold personal data or secrets.

        Addresses are taken out in case an error quotes one.
        """
        text = redact(text)
        _LOGGER.debug("[%s] %s", area, text)
        stamp = dt_util.now().isoformat(timespec="seconds")
        self._events.append(f"{stamp} [{area}] {text}")

    def note(self, area: str) -> Callable[[str], None]:
        """Return a callable that notes events of one area."""
        return partial(self.add, area)

    def as_diagnostics(self) -> list[str]:
        """Return the events, oldest first."""
        return list(self._events)


@callback
def async_get_journal(hass: HomeAssistant, entry_id: str) -> Journal:
    """Return the entry's journal; it outlives a reload, not a restart."""
    return hass.data.setdefault(_JOURNALS, {}).setdefault(entry_id, Journal())
