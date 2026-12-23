"""Teach the night picture what the camera sees by day and in an empty night.

Every few minutes this looks whether another picture is wanted, takes one the
way a preview is taken, and keeps what was learned in ``.storage`` (it stays
private to this Home Assistant and goes with the config entry).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .hap.camera_picture import PictureError
from .hap.scene import HEIGHT, Scene

_LOGGER = logging.getLogger(__name__)

INTERVAL: Final = timedelta(minutes=10)
# The floodlight is on for a while after someone moved: the only time to see
# the empty yard in its light. Not more often than this.
AFTERWARDS_GAP_S: Final = 120.0
# While somebody watches the night picture live, which loses pictures each
# time: about once a night is enough.
AFTERWARDS_GAP_LIVE_S: Final = 12 * 3600.0
# Bright enough to learn from once the sun is this high (degrees).
DAY_SUN_ELEVATION: Final = 5.0
# A console that restarts costs a picture or two; more is worth a word.
FAILURES_SHOWN: Final = 3


class Stage(StrEnum):
    """What the owner sees of the learning."""

    LEARNING = "learning"  # not enough pictures yet, nothing is added
    IMPROVING = "improving"  # in use, new pictures still make it better
    COMPLETE = "complete"  # in use, new pictures only replace old ones
    NO_PICTURE = "no_picture"
    VIEW_CHANGED = "view_changed"  # the camera or the yard looks different


def scene_file(hass: HomeAssistant, entry_id: str) -> Path:
    """Path of what was learned about an entry's camera."""
    return Path(hass.config.path(STORAGE_DIR, f"{DOMAIN}.{entry_id}.homekit.scene.npz"))


class DayDetail:
    """Learn the scene over days without anyone's help."""

    def __init__(  # noqa: PLR0913 - it is handed everything it needs
        self,
        hass: HomeAssistant,
        entry_id: str,
        sun_elevation: Callable[[], float],
        take: Callable[[int], Awaitable[tuple[bytes, bool]]],
        on_change: Callable[[], None] = lambda: None,
        *,
        night_live: Callable[[], bool] = lambda: False,
    ) -> None:
        """``take`` returns a picture and whether it is a filtered night one.

        ``on_change`` is called when ``stage`` or ``scene`` may have changed,
        ``night_live`` says whether a live view has the night picture now.
        """
        self._hass = hass
        self._path = scene_file(hass, entry_id)
        self._sun_elevation = sun_elevation
        self._take = take
        self._on_change = on_change
        self._night_live = night_live
        self._failures = 0
        self._busy = False
        self._unsub: Callable[[], None] | None = None
        self._later: Callable[[], None] | None = None
        self._afterwards_at = 0.0
        self.scene = Scene()

    @property
    def stage(self) -> Stage:
        """How far learning is."""
        if self._failures >= FAILURES_SHOWN:
            return Stage.NO_PICTURE
        if self.scene.looks_changed:
            return Stage.VIEW_CHANGED
        if not self.scene.ready:
            return Stage.LEARNING
        return Stage.COMPLETE if self.scene.complete else Stage.IMPROVING

    async def async_start(self) -> None:
        """Load what is known and go on learning."""
        self.scene = await self._hass.async_add_executor_job(Scene.load, self._path)
        self._on_change()
        self._unsub = async_track_time_interval(
            self._hass, self.async_learn, INTERVAL, cancel_on_shutdown=True
        )

    def async_stop(self) -> None:
        """Stop learning (idempotent); what is known is stored already."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        if self._later is not None:
            self._later()
            self._later = None

    @callback
    def async_look_afterwards(self, delay: float) -> None:
        """Something moved: look at the yard once it should be empty again."""
        if self._unsub is None or self._sun_elevation() > DAY_SUN_ELEVATION:
            return
        if self._later is not None:
            self._later()

        async def look(_now: datetime) -> None:
            self._later = None
            now = dt_util.utcnow().timestamp()
            gap = AFTERWARDS_GAP_LIVE_S if self._night_live() else AFTERWARDS_GAP_S
            if 0 <= now - self._afterwards_at < gap:
                return
            self._afterwards_at = now
            await self.async_learn(afterwards=True)

        self._later = async_call_later(self._hass, delay, look)

    async def async_forget(self) -> None:
        """Start over: the camera or the yard has changed."""
        self.scene.forget()
        await self._hass.async_add_executor_job(self._path.unlink, True)  # noqa: FBT003
        self._on_change()

    async def async_learn(
        self, _now: datetime | None = None, *, afterwards: bool = False
    ) -> None:
        """Take a picture if one is wanted at this time of day.

        ``afterwards`` takes a night picture in any case: only the picture
        tells whether the floodlight is on.
        """
        now = dt_util.now()
        stamp = now.timestamp()
        # Evening and morning belong to the same night.
        night = (now - timedelta(hours=12)).toordinal()
        day = self._sun_elevation() > DAY_SUN_ELEVATION
        due = self.scene.day_due(stamp) if day else self.scene.night_due(stamp, night)
        due = due or (afterwards and not day)
        if self._busy or not due:
            return
        self._busy = True
        try:
            image, filtered = await self._take(HEIGHT)
            self._failures = 0
            if day and not filtered:
                learn = partial(self.scene.learn_day, image, stamp)
            elif filtered and not day:
                learn = partial(self.scene.learn_night, image, stamp, night)
            else:  # twilight, or the night filter failed
                return
            if await self._hass.async_add_executor_job(learn):
                await self._hass.async_add_executor_job(self.scene.save, self._path)
        except (PictureError, OSError) as err:
            self._failures += 1
            _LOGGER.debug("Learned nothing from the camera this time: %s", err)
        finally:
            self._busy = False
            self._on_change()
