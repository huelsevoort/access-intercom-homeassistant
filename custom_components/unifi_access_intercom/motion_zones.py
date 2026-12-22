"""Draw the zones of the motion detection, on a page of our own."""

from __future__ import annotations

import logging
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final

from aiohttp import web
from homeassistant.components.http import KEY_HASS
from homeassistant.core import HomeAssistant, callback

from .const import CONF_MOTION_DETECTION, CONF_MOTION_SETUP, SUBENTRY_HOMEKIT
from .hap.zones import MAX_NAME, MAX_POINTS, MAX_ZONES, MotionSetup
from .pages import HEADERS, PageImageView, PageView, async_page, async_save

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry

_LOGGER = logging.getLogger(__name__)

ZONES_PAGE: Final = "zones"
_FILE: Final = Path(__file__).parent / "motion_zones.html"


def entry_motion_setup(entry: UnifiAccessIntercomConfigEntry) -> MotionSetup:
    """Return the owner's zones; none if the stored ones make no sense."""
    try:
        return MotionSetup.from_dict(entry.options.get(CONF_MOTION_SETUP, {}))
    except (ValueError, AttributeError) as err:
        _LOGGER.warning("Ignoring the stored motion zones: %s", err)
        return MotionSetup()


class ZonesView(PageView):
    """The page, and where it saves the zones."""

    page = ZONES_PAGE
    url = "/api/unifi_access_intercom/zones/{token}"
    name = "api:unifi_access_intercom:zones"

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the page with the current zones filled in."""
        entry = self.session(request, token).entry
        state = {
            "setup": entry_motion_setup(entry).as_dict(),
            "detection": bool(entry.options.get(CONF_MOTION_DETECTION, False)),
            "doorbells": any(
                sub.subentry_type == SUBENTRY_HOMEKIT
                for sub in entry.subentries.values()
            ),
            "limits": {"zones": MAX_ZONES, "points": MAX_POINTS, "name": MAX_NAME},
        }
        return await async_page(request.app[KEY_HASS], _FILE, state)

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Save the zones."""
        session = self.session(request, token)
        try:
            setup = MotionSetup.from_dict((await request.json())["setup"])
        except ValueError, KeyError, TypeError, AttributeError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        value = None if setup == MotionSetup() else setup.as_dict()
        async_save(request.app[KEY_HASS], session, CONF_MOTION_SETUP, value)
        return web.Response(status=HTTPStatus.NO_CONTENT, headers=HEADERS)


@callback
def async_register_zones_views(hass: HomeAssistant) -> None:
    """Register the page once (from ``async_setup``)."""
    hass.http.register_view(ZonesView())
    hass.http.register_view(PageImageView(ZONES_PAGE))
