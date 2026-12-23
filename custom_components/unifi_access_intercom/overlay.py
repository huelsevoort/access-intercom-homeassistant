"""Info cards in the HomeKit pictures: what they say, and the page to place them.

``hap/overlay.py`` draws them. The owner picks the cards on a page of our own
and drags them to their place, once for previews and once for live view.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self

from aiohttp import web
from homeassistant.components.http import KEY_HASS
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import CONF_NIGHT_PICTURE, CONF_OVERLAY
from .crop import entry_crop
from .day_detail import Stage
from .entity import site_intercom
from .hap.chip import present
from .hap.ffmpeg import DAY_FPS, NIGHT_HEIGHT, NIGHT_WIDTH
from .hap.overlay import (
    MAX_SCALE,
    MIN_SCALE,
    Card,
    Place,
    Placed,
    Tone,
    VideoFacts,
    View,
    card_png,
)
from .hap.scene import DAY_NEEDED, NIGHT_NEEDED
from .pages import HEADERS, PageImageView, PageView, async_page, async_save

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry

_LOGGER = logging.getLogger(__name__)

OVERLAY_PAGE: Final = "overlay"
_FILE: Final = Path(__file__).parent / "overlay.html"
# The page shows cards drawn this much bigger, so they stay sharp.
PAGE_UNIT: Final = 4
_LIVE_BY_DAY: Final = "live_by_day"


class Kind(StrEnum):
    """The cards there are."""

    LEARNING = "learning"
    CLOCK = "clock"
    NAME = "name"
    VIDEO = "video"
    FLOW = "flow"


# A dial says nothing in a picture that does not move.
_LIVE_ONLY: Final = frozenset({Kind.FLOW})


# Pictures cannot use Home Assistant's translations: those belong to the
# frontend's user, and nobody in particular looks at a picture.
_TEXTS: Final = {
    "en": {
        "preview": "Night preview",
        "night": "Night picture",
        Stage.LEARNING: "Learning: day {days}/{days_needed}, "
        "night {nights}/{nights_needed}",
        Stage.IMPROVING: "Active, still improving",
        Stage.COMPLETE: "Fully learned",
        Stage.NO_PICTURE: "No picture from the camera",
        Stage.VIEW_CHANGED: "The view has changed",
        "off": "Turned off",
        "paused": "Paused in live view",
        "video": "Video",
        "home": "At home",
        "away": "Away",
        "watch": "Apple Watch",
        "auto": "Automatic",
        "asked": "{place}: {quality}, asked for {size}",
        "viewers": "Shown on {count} devices",
        "flow": "Smoothness",
        "missing": "{fps} fps, {count} pictures missing",
        "lost": "{count} packets lost",
        "days": "Mon Tue Wed Thu Fri Sat Sun",
        "months": "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec",
        "date": "{weekday} {day} {month}",
        "point": ".",
    },
    "de": {
        "preview": "Nachtvorschau",
        "night": "Nachtbild",
        Stage.LEARNING: "Lernt: Tag {days}/{days_needed}, "
        "Nacht {nights}/{nights_needed}",
        Stage.IMPROVING: "Aktiv, wird noch besser",
        Stage.COMPLETE: "Fertig gelernt",
        Stage.NO_PICTURE: "Kein Bild von der Kamera",
        Stage.VIEW_CHANGED: "Die Ansicht hat sich geändert",
        "off": "Ausgeschaltet",
        "paused": "Im Live-Bild pausiert",
        "video": "Video",
        "home": "Zu Hause",
        "away": "Unterwegs",
        "watch": "Apple Watch",
        "auto": "Automatisch",
        "asked": "{place}: {quality}, angefragt {size}",
        "viewers": "Auf {count} Geräten zu sehen",
        "flow": "Bildfluss",
        "missing": "{fps} fps, {count} Bilder fehlen",
        "lost": "{count} Pakete verloren",
        "days": "Mo. Di. Mi. Do. Fr. Sa. So.",
        "months": "Jan. Feb. März Apr. Mai Juni Juli Aug. Sep. Okt. Nov. Dez.",
        "date": "{weekday} {day}. {month}",
        "point": ",",
    },
}
_TONES: Final = {
    Stage.LEARNING: Tone.ACTIVE,
    Stage.IMPROVING: Tone.ACTIVE,
    Stage.COMPLETE: Tone.GOOD,
}


@dataclass(frozen=True, slots=True)
class Layout:
    """Which cards the owner wants, and where."""

    places: Mapping[View, Mapping[Kind, Place]] = field(default_factory=dict)
    # Live view is only encoded in the dark otherwise.
    live_by_day: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Self:
        """Read a stored or submitted layout; ValueError if it is none."""
        places: dict[View, dict[Kind, Place]] = {}
        for view in View:
            cards = data.get(view, {})
            if not isinstance(cards, Mapping) or not all(
                isinstance(place, Mapping) for place in cards.values()
            ):
                msg = f"{view} is no set of cards"
                raise ValueError(msg)
            # Kind() raises ValueError for a card that does not exist.
            places[view] = {Kind(k): Place.from_dict(p) for k, p in cards.items()}
            if view is not View.LIVE and _LIVE_ONLY & places[view].keys():
                msg = f"{view} cannot have that card"
                raise ValueError(msg)
        by_day = data.get(_LIVE_BY_DAY, False)
        if not isinstance(by_day, bool):
            msg = f"{_LIVE_BY_DAY} is not true or false"
            raise ValueError(msg)  # noqa: TRY004
        return cls(places, by_day)

    def as_dict(self) -> dict[str, object]:
        """Return what ``from_dict`` reads."""
        return {
            **{
                view.value: {k.value: place.as_dict() for k, place in cards.items()}
                for view, cards in self.places.items()
            },
            _LIVE_BY_DAY: self.live_by_day,
        }

    @property
    def empty(self) -> bool:
        """Whether no picture has a card."""
        return not any(self.places.values())

    @property
    def encodes_by_day(self) -> bool:
        """Whether live view has to be encoded in daylight."""
        return self.live_by_day and bool(self.places.get(View.LIVE))


def entry_layout(entry: UnifiAccessIntercomConfigEntry) -> Layout:
    """Return the owner's cards; none if nothing useful is stored."""
    try:
        return Layout.from_dict(entry.options.get(CONF_OVERLAY) or {})
    except ValueError as err:
        _LOGGER.warning("Ignoring the stored info cards: %s", err)
        return Layout()


class InfoCards:
    """Write the cards of an entry."""

    def __init__(
        self, hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
    ) -> None:
        """Texts are in Home Assistant's language, or English."""
        self._entry = entry
        self._texts = _TEXTS["de" if hass.config.language.startswith("de") else "en"]
        self.layout = entry_layout(entry)

    def cards(self, view: View, at: float, facts: VideoFacts | None) -> list[Placed]:
        """Return the cards for a picture that is seen at a time (Unix)."""
        return [
            (place, card)
            for kind, place in self.layout.places.get(view, {}).items()
            if (card := self.card(kind, at, facts)) is not None
        ]

    def card(self, kind: Kind, at: float, facts: VideoFacts | None) -> Card | None:
        """Write one card; None if there is nothing to say."""
        if kind is Kind.LEARNING:
            return self._learning()
        if kind is Kind.CLOCK:
            return self._clock(at)
        if kind is Kind.NAME:
            intercom = site_intercom(self._entry.runtime_data)
            return Card("name", intercom.display_name) if intercom else None
        if facts is None:
            return None
        return self._flow(facts) if kind is Kind.FLOW else self._video(facts)

    def _learning(self) -> Card:
        """Say what the night picture has learned, and what keeps it from working."""
        texts = self._texts
        homekit = self._entry.runtime_data.homekit
        detail = homekit.day_detail if homekit else None
        if homekit is None or detail is None:
            return Card("night", texts["night"], texts["off"])
        if homekit.encoder is not None and homekit.encoder.paused:
            return Card("warning", texts["night"], texts["paused"], Tone.WARNING)
        stage, scene = detail.stage, detail.scene
        text = texts[stage].format(
            days=min(scene.days, DAY_NEEDED),
            days_needed=DAY_NEEDED,
            nights=min(scene.nights, NIGHT_NEEDED),
            nights_needed=NIGHT_NEEDED,
        )
        if (tone := _TONES.get(stage)) is None:
            return Card("warning", texts["preview"], text, Tone.WARNING)
        return Card("night", texts["preview"], text, tone, round(scene.share, 2))

    def _clock(self, at: float) -> Card:
        now = dt_util.as_local(dt_util.utc_from_timestamp(at))
        date = self._texts["date"].format(
            weekday=self._texts["days"].split()[now.weekday()],
            day=now.day,
            month=self._texts["months"].split()[now.month - 1],
        )
        return Card("clock", f"{now:%H:%M}", date)

    def _video(self, facts: VideoFacts) -> Card:
        parts = [f"{facts.fps} fps"]
        if facts.size:
            parts.insert(0, _size(facts.size))
        if facts.kbps:
            rate = f"{facts.kbps / 1000:.1f}".replace(".", self._texts["point"])
            parts.append(f"{rate} Mbit/s")
        title = self._texts["video"]
        if facts.channel:
            # Called the same in every language, as in UniFi Protect.
            title += f": {facts.channel.capitalize()}"
        more = ""
        if facts.viewers > 1:
            more = self._texts["viewers"].format(count=facts.viewers)
        elif facts.asked and facts.connection and facts.quality:
            more = self._texts["asked"].format(
                place=self._texts[facts.connection],
                quality=self._texts.get(facts.quality, facts.quality.capitalize()),
                size=_size(facts.asked),
            )
        return Card("video", title, ", ".join(parts), more=more)

    def _flow(self, facts: VideoFacts) -> Card:
        """Show whether pictures are missing, and where they went."""
        texts = self._texts
        text = f"{facts.fps} fps"
        if facts.missing is not None:
            text = texts["missing"].format(fps=facts.fps, count=facts.missing)
        # Always the same, so that the card stays where the dial turns.
        room = texts["missing"].format(fps=99, count=9999)
        more = ""
        if facts.lost is not None:
            more = texts["lost"].format(count=facts.lost)
        return Card(
            *("dial", texts["flow"], text, Tone.ACTIVE), more=more, dial=True, room=room
        )


def _size(size: tuple[int, int]) -> str:
    return f"{size[0]} × {size[1]}"  # noqa: RUF001


async def _async_has_chip(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> bool:
    """Say whether cards by day are drawn on the video chip."""
    homekit = entry.runtime_data.homekit
    if homekit and homekit.encoder and entry_layout(entry).encodes_by_day:
        return homekit.encoder.chip  # it was tried
    return await hass.async_add_executor_job(present)


class OverlayView(PageView):
    """The page, and where it saves the layout."""

    page = OVERLAY_PAGE
    url = "/api/unifi_access_intercom/overlay/{token}"
    name = "api:unifi_access_intercom:overlay"

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the page with the current layout filled in."""
        entry = self.session(request, token).entry
        layout, crop = entry_layout(entry), entry_crop(entry)
        state = {
            # Without cards the page suggests some.
            "layout": None if layout.empty else layout.as_dict(),
            "crop": crop.as_dict() if crop else None,
            "night": bool(entry.options.get(CONF_NIGHT_PICTURE, False)),
            "chip": await _async_has_chip(request.app[KEY_HASS], entry),
            "scale": [MIN_SCALE, MAX_SCALE],
            "unit": PAGE_UNIT,
        }
        return await async_page(request.app[KEY_HASS], _FILE, state)

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Save the layout."""
        session = self.session(request, token)
        try:
            layout = Layout.from_dict((await request.json())["overlay"])
        except ValueError, KeyError, TypeError, AttributeError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        value = None if layout.empty else layout.as_dict()
        async_save(request.app[KEY_HASS], session, CONF_OVERLAY, value)
        return web.Response(status=HTTPStatus.NO_CONTENT, headers=HEADERS)


class OverlayCardView(PageView):
    """A card as it looks now, for the page to place."""

    page = OVERLAY_PAGE
    url = "/api/unifi_access_intercom/overlay/{token}/card/{view}/{kind}"
    name = "api:unifi_access_intercom:overlay:card"

    async def get(
        self, request: web.Request, token: str, view: str, kind: str
    ) -> web.Response:
        """Return a PNG."""
        hass = request.app[KEY_HASS]
        entry = self.session(request, token).entry
        example = (
            VideoFacts(
                *(DAY_FPS, (NIGHT_WIDTH, NIGHT_HEIGHT), 4000, "medium"),
                asked=(1280, 720),
                connection="home",
                quality="auto",
                missing=0,
                lost=0,
            )
            if view == View.LIVE
            else VideoFacts(DAY_FPS, kbps=6000)
        )
        try:
            card = InfoCards(hass, entry).card(
                Kind(kind), dt_util.utcnow().timestamp(), example
            )
        except ValueError:
            card = None
        if card is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        png = await hass.async_add_executor_job(partial(card_png, card, PAGE_UNIT))
        return web.Response(body=png, content_type="image/png", headers=HEADERS)


@callback
def async_register_overlay_views(hass: HomeAssistant) -> None:
    """Register the page once (from ``async_setup``)."""
    hass.http.register_view(OverlayView())
    hass.http.register_view(OverlayCardView())
    hass.http.register_view(PageImageView(OVERLAY_PAGE))
