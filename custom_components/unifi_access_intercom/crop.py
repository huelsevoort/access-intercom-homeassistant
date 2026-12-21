"""Choose which part of the picture previews show, on a page of our own."""

from __future__ import annotations

import logging
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final

from aiohttp import web
from homeassistant.components.http import KEY_HASS
from homeassistant.core import HomeAssistant, callback

from .const import CONF_PREVIEW_CROP
from .hap.crop import Crop
from .pages import HEADERS, PageImageView, PageView, async_page, async_save

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry

_LOGGER = logging.getLogger(__name__)

CROP_PAGE: Final = "crop"
_FILE: Final = Path(__file__).parent / "crop.html"


def entry_crop(entry: UnifiAccessIntercomConfigEntry) -> Crop | None:
    """Return the part of the picture the owner chose; None for all of it."""
    if not (stored := entry.options.get(CONF_PREVIEW_CROP)):
        return None
    try:
        return Crop.from_dict(stored)
    except ValueError as err:
        _LOGGER.warning("Ignoring the stored preview crop: %s", err)
        return None


class CropView(PageView):
    """The page, and where it saves the choice."""

    page = CROP_PAGE
    url = "/api/unifi_access_intercom/crop/{token}"
    name = "api:unifi_access_intercom:crop"

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the page with the current choice filled in."""
        crop = entry_crop(self.session(request, token).entry)
        state = crop.as_dict() if crop else None
        return await async_page(request.app[KEY_HASS], _FILE, state)

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Save the choice: a rectangle, or null for the whole picture."""
        session = self.session(request, token)
        try:
            raw = (await request.json())["crop"]
            crop = None if raw is None else Crop.from_dict(raw)
        except ValueError, KeyError, TypeError, AttributeError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        value = crop.as_dict() if crop else None
        async_save(request.app[KEY_HASS], session, CONF_PREVIEW_CROP, value)
        return web.Response(status=HTTPStatus.NO_CONTENT, headers=HEADERS)


@callback
def async_register_crop_views(hass: HomeAssistant) -> None:
    """Register the page once (from ``async_setup``)."""
    hass.http.register_view(CropView())
    hass.http.register_view(PageImageView(CROP_PAGE))
