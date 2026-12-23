"""The owner's picture settings for day and night, and the page to try them.

Each of the two has values of its own, set by hand or found by looking at the
picture every few minutes. ``hap/look.py`` knows what the values do.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self

from aiohttp import web
from homeassistant.components.http import KEY_HASS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import CONF_NIGHT_PICTURE, CONF_PICTURE_LOOK
from .hap import chip
from .hap.camera_picture import PictureError
from .hap.crop import Crop
from .hap.look import DOOR, NEUTRAL, Look, best
from .pages import HEADERS, PageView, async_page, async_save

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry
    from .homekit import HomeKitDoorbells

_LOGGER = logging.getLogger(__name__)

LOOK_PAGE: Final = "look"
_FILE: Final = Path(__file__).parent / "look.html"
INTERVAL: Final = timedelta(minutes=5)
# The page can show the other half of the day too: a picture every so often.
SAMPLE_S: Final = 3600.0
# The video buffer has something by then.
FIRST_S: Final = 30.0
# Lines of the pictures that are looked at, here and by the owner.
HEIGHT: Final = 800
# How far a new picture moves the values: a car's headlights are gone next time.
STEP: Final = 0.5
# Differences up to this are not worth a picture that keeps changing.
CALM: Final = 3


class Period(StrEnum):
    """What has settings of its own."""

    DAY = "day"
    NIGHT = "night"


class Mode(StrEnum):
    """Who chooses the values."""

    OFF = "off"
    AUTO = "auto"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class Setting:
    """What the owner chose for day or night."""

    mode: Mode = Mode.OFF
    look: Look = NEUTRAL

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Read a stored or submitted setting; ValueError if it is none."""
        if not isinstance(data, Mapping) or not isinstance(
            values := data.get("values", {}), Mapping
        ):
            msg = "not a picture setting"
            raise ValueError(msg)  # noqa: TRY004
        return cls(Mode(str(data.get("mode"))), Look.from_dict(values))

    def as_dict(self) -> dict[str, object]:
        """Return what ``from_dict`` reads."""
        return {"mode": self.mode.value, "values": self.look.as_dict()}


@dataclass(frozen=True, slots=True)
class Settings:
    """The picture settings of an entry."""

    day: Setting = field(default_factory=Setting)
    night: Setting = field(default_factory=Setting)
    # The owner wants one setting for both: ``night`` equals ``day``.
    same: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        """Read stored or submitted settings; ValueError if they are none."""
        same = data.get("same", False)
        if not isinstance(same, bool):
            msg = "same is not true or false"
            raise ValueError(msg)  # noqa: TRY004
        day = Setting.from_dict(data.get("day"))
        return cls(day, day if same else Setting.from_dict(data.get("night")), same)

    def as_dict(self) -> dict[str, object]:
        """Return what ``from_dict`` reads."""
        return {
            "day": self.day.as_dict(),
            "night": self.night.as_dict(),
            "same": self.same,
        }

    @property
    def wanted(self) -> bool:
        """Whether the picture is changed at any time."""
        return self.day.mode is not Mode.OFF or self.night.mode is not Mode.OFF

    def of(self, period: Period) -> Setting:
        """Return the setting for day or night."""
        return self.night if period is Period.NIGHT else self.day


def entry_settings(entry: UnifiAccessIntercomConfigEntry) -> Settings:
    """Return the owner's settings; everything is off if none are stored."""
    if not (stored := entry.options.get(CONF_PICTURE_LOOK)):
        return Settings()
    try:
        return Settings.from_dict(stored)
    except ValueError as err:
        _LOGGER.warning("Ignoring the stored picture settings: %s", err)
        return Settings()


class PictureLook:
    """Says how the picture should look now."""

    def __init__(  # noqa: PLR0913 - it is handed everything it needs
        self,
        hass: HomeAssistant,
        settings: Settings,
        is_dark: Callable[[], bool],
        take: Callable[[int], Awaitable[tuple[bytes, bool]]],
        *,
        night_filter: bool,
        night_live: Callable[[], bool] = lambda: False,
        door: Crop | None = None,
    ) -> None:
        """``take`` returns a picture without a look, and if it is a night one.

        ``night_filter`` says whether pictures get the night look in the dark,
        ``night_live`` whether a live view has it now, ``door`` which part of
        the picture matters most.
        """
        self._hass = hass
        self.settings = settings
        self._is_dark = is_dark
        self._take = take
        self._night_filter = night_filter
        self._night_live = night_live
        self._door = door or DOOR
        self._found: dict[Period, Look] = {}
        self._samples: dict[Period, tuple[float, bytes]] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._busy = False

    @property
    def period(self) -> Period:
        """Whether it is day or night now."""
        return Period.NIGHT if self._is_dark() else Period.DAY

    def now(self) -> Look:
        """Return the values for a picture of now."""
        period = self.period
        setting = self.settings.of(period)
        if setting.mode is Mode.MANUAL:
            return setting.look
        if setting.mode is Mode.AUTO:
            # Nobody but the owner knows what is white here.
            return self._found.get(period, NEUTRAL).balance_like(setting.look)
        return NEUTRAL

    @callback
    def async_start(self) -> None:
        """Look at the picture now and then."""
        self._unsubs = [
            async_call_later(self._hass, FIRST_S, self.async_look),
            async_track_time_interval(
                self._hass, self.async_look, INTERVAL, cancel_on_shutdown=True
            ),
        ]

    @callback
    def async_stop(self) -> None:
        """Stop looking (idempotent)."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    async def async_look(self, _now: datetime | None = None) -> None:
        """Take a picture and choose the values from it, where that is wanted."""
        period = self.period
        auto = self.settings.of(period).mode is Mode.AUTO
        taken = self._samples.get(period)
        age = dt_util.utcnow().timestamp() - taken[0] if taken else SAMPLE_S
        # Each look costs a live night picture a few of its pictures.
        often = auto and not self._night_live()
        if self._busy or not (often or age >= SAMPLE_S):
            return
        self._busy = True
        try:
            image = await self.async_sample(period)
            if not auto or image is None:
                return
            found = await self.async_best(image, period)
            before = self._found.get(period)
            if before is None:
                self._found[period] = found
            elif not before.is_close(found, CALM):
                self._found[period] = before.towards(found, STEP)
        except (PictureError, OSError, ValueError) as err:
            _LOGGER.debug("The picture settings stay as they are: %s", err)
        finally:
            self._busy = False

    async def async_sample(self, period: Period) -> bytes | None:
        """Return a new picture for now, else the last one of that period."""
        if period is self.period:
            image, filtered = await self._take(HEIGHT)
            if filtered or period is Period.DAY or not self._night_filter:
                self._samples[period] = (dt_util.utcnow().timestamp(), image)
                return image
        sample = self._samples.get(period)
        return sample[1] if sample else None

    async def async_best(self, image: bytes, period: Period) -> Look:
        """Find the values that suit a picture."""
        find = partial(best, image, night=period is Period.NIGHT, door=self._door)
        return await self._hass.async_add_executor_job(find)

    def as_diagnostics(self) -> dict[str, object]:
        """Return the settings and the values found."""
        return {
            **self.settings.as_dict(),
            "period": self.period.value,
            "now": self.now().as_dict(),
            "found": {k.value: look.as_dict() for k, look in self._found.items()},
        }


def _homekit(entry: UnifiAccessIntercomConfigEntry) -> HomeKitDoorbells:
    homekit = entry.runtime_data.homekit
    if homekit is None or homekit.look is None or homekit.pictures is None:
        raise web.HTTPServiceUnavailable
    return homekit


class LookView(PageView):
    """The page, and where it saves the settings."""

    page = LOOK_PAGE
    url = "/api/unifi_access_intercom/look/{token}"
    name = "api:unifi_access_intercom:look"

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the page with the current settings filled in."""
        entry = self.session(request, token).entry
        homekit = _homekit(entry)
        assert homekit.look is not None  # noqa: S101 - see _homekit
        state = {
            # Without settings the page suggests some.
            "settings": (
                homekit.look.settings.as_dict()
                if entry.options.get(CONF_PICTURE_LOOK)
                else None
            ),
            "period": homekit.look.period.value,
            "nightPicture": bool(entry.options.get(CONF_NIGHT_PICTURE, False)),
            "videoChip": chip.present(),
        }
        return await async_page(request.app[KEY_HASS], _FILE, state)

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Save the settings."""
        session = self.session(request, token)
        try:
            settings = Settings.from_dict((await request.json())["settings"])
        except ValueError, KeyError, TypeError, AttributeError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        value = settings.as_dict() if settings.wanted else None
        async_save(request.app[KEY_HASS], session, CONF_PICTURE_LOOK, value)
        return web.Response(status=HTTPStatus.NO_CONTENT, headers=HEADERS)


class LookSampleView(PageView):
    """A picture without a look, and what a setting makes of it."""

    page = LOOK_PAGE
    url = "/api/unifi_access_intercom/look/{token}/sample/{period}"
    name = "api:unifi_access_intercom:look:sample"

    def __init__(self) -> None:
        """Keep the pictures the pages work on, by token and period."""
        # Sliders are tried on one picture, or it would jump with every move.
        self._shown: dict[tuple[str, Period], bytes] = {}

    async def get(self, request: web.Request, token: str, period: str) -> web.Response:
        """Return a new picture as it comes from the camera."""
        homekit = _homekit(self.session(request, token).entry)
        assert homekit.look is not None  # noqa: S101 - see _homekit
        try:
            wanted = Period(period)
            image = await homekit.look.async_sample(wanted)
        except ValueError:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        except PictureError as err:
            _LOGGER.warning("No picture for the page: %s", err)
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        if image is None:
            # The text tells it from a page that has expired.
            return web.Response(status=HTTPStatus.NOT_FOUND, text="none yet")
        self._shown = {k: v for k, v in self._shown.items() if k[0] == token}
        self._shown[token, wanted] = image
        return web.Response(body=image, content_type="image/jpeg", headers=HEADERS)

    async def post(self, request: web.Request, token: str, period: str) -> web.Response:
        """Return the last picture with a setting applied, and its values."""
        homekit = _homekit(self.session(request, token).entry)
        assert homekit.look is not None  # noqa: S101 - see _homekit
        assert homekit.pictures is not None  # noqa: S101
        try:
            wanted = Period(period)
            setting = Setting.from_dict(await request.json())
            image = self._shown[token, wanted]
        except KeyError:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        except ValueError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        look = setting.look
        if setting.mode is Mode.AUTO:
            found = await homekit.look.async_best(image, wanted)
            look = found.balance_like(setting.look)
        try:
            if look != NEUTRAL and setting.mode is not Mode.OFF:
                image = await homekit.pictures.corrected(image, look)
        except PictureError as err:
            _LOGGER.warning("No picture for the page: %s", err)
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return web.Response(
            body=image,
            content_type="image/jpeg",
            headers={**HEADERS, "X-Look": json.dumps(look.as_dict())},
        )


@callback
def async_register_look_views(hass: HomeAssistant) -> None:
    """Register the page once (from ``async_setup``)."""
    hass.http.register_view(LookView())
    hass.http.register_view(LookSampleView())
