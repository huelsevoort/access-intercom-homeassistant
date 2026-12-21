"""Choose which part of the picture previews show, on a page of our own.

Home Assistant's forms cannot draw a frame on a picture. So the options flow
links to this page and waits: the current picture with a frame to drag. The
page saves the choice itself, so it counts even if the dialog missed it (a
phone suspends the app behind the browser). A random token that ends with
the flow protects the page.

An external step would open the page by itself, but the options dialog of
Home Assistant shows those empty (2026.10).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import secrets
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final

from aiohttp import web
from homeassistant.components.camera import DOMAIN as CAMERA_DOMAIN
from homeassistant.components.camera.helper import (
    async_get_stream_image,
    get_camera_from_entity_id,
)
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from PIL import Image

from .const import CONF_PREVIEW_CROP, CONF_PREVIEW_CROP_CAMERA, DOMAIN
from .entity import site_intercom
from .hap.crop import Crop
from .protect import ProtectError

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry

_LOGGER = logging.getLogger(__name__)

PAGE: Final = Path(__file__).parent / "crop.html"
PAGE_URL: Final = "/api/unifi_access_intercom/crop/{token}"
IMAGE_URL: Final = PAGE_URL + "/image"
IMAGE_TIMEOUT: Final = 20.0
_SESSIONS: Final = f"{DOMAIN}_crop"
_HEADERS: Final = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_PAGE_HEADERS: Final = {
    **_HEADERS,
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self' blob:; connect-src 'self'; "
        "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}


def entry_crop(entry: UnifiAccessIntercomConfigEntry) -> Crop | None:
    """Return the part of the picture the owner chose; None for all of it."""
    if not (stored := entry.options.get(CONF_PREVIEW_CROP)):
        return None
    try:
        return Crop.from_dict(stored)
    except ValueError as err:
        _LOGGER.warning("Ignoring the stored preview crop: %s", err)
        return None


def crop_jpeg(image: bytes, crop: Crop) -> bytes:
    """Cut a JPEG (in an executor)."""
    with Image.open(io.BytesIO(image)) as picture:
        cut = picture.crop(crop.box(*picture.size))
        out = io.BytesIO()
        cut.save(out, "JPEG", quality=90)
    return out.getvalue()


@dataclass(frozen=True, slots=True)
class CropSession:
    """An options flow that waits for the page."""

    entry: UnifiAccessIntercomConfigEntry
    # Whether Home Assistant's own still pictures are cut too.
    for_camera: bool
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    saved: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def url(self) -> str:
        """Address of the page, on whatever host the owner uses."""
        return PAGE_URL.format(token=self.token)


def _sessions(hass: HomeAssistant) -> dict[str, CropSession]:
    sessions: dict[str, CropSession] = hass.data.setdefault(_SESSIONS, {})
    return sessions


@callback
def async_open_session(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry, *, for_camera: bool
) -> CropSession:
    """Let the page work until ``async_close_session``."""
    session = CropSession(entry, for_camera)
    _sessions(hass)[session.token] = session
    return session


@callback
def async_close_session(hass: HomeAssistant, session: CropSession) -> None:
    """Shut the page once its flow is over."""
    _sessions(hass).pop(session.token, None)


async def async_full_image(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> bytes:
    """Return the whole current picture: from Protect, else from the stream."""
    coordinator = entry.runtime_data
    if (homekit := coordinator.homekit) is not None:
        try:
            return await homekit.async_fetch_image()
        except ProtectError as err:
            _LOGGER.debug("No picture from Protect: %s", err)
    intercom = site_intercom(coordinator)
    entity_id = intercom and er.async_get(hass).async_get_entity_id(
        CAMERA_DOMAIN, DOMAIN, f"{intercom.id}_camera"
    )
    if not entity_id:
        msg = "no camera entity"
        raise HomeAssistantError(msg)
    image = await async_get_stream_image(get_camera_from_entity_id(hass, entity_id))
    if not image:
        msg = "the stream gave no picture"
        raise HomeAssistantError(msg)
    return image


class CropView(HomeAssistantView):
    """The page, and where it saves the choice."""

    url = PAGE_URL
    name = "api:unifi_access_intercom:crop"
    requires_auth = False  # a browser window carries no login; the token protects it

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the page with the current choice filled in."""
        hass = request.app[KEY_HASS]
        if (session := _sessions(hass).get(token)) is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        page = await hass.async_add_executor_job(PAGE.read_text, "utf-8")
        crop = entry_crop(session.entry)
        state = json.dumps(crop.as_dict() if crop else None)
        return web.Response(
            text=page.replace("/*CROP*/ null", state),
            content_type="text/html",
            headers=_PAGE_HEADERS,
        )

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Save the choice: a rectangle, or null for the whole picture."""
        hass = request.app[KEY_HASS]
        if (session := _sessions(hass).get(token)) is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        try:
            raw = (await request.json())["crop"]
            crop = None if raw is None else Crop.from_dict(raw)
        except ValueError, KeyError, TypeError, AttributeError:
            return web.Response(status=HTTPStatus.BAD_REQUEST)
        options = {
            k: v for k, v in session.entry.options.items() if k != CONF_PREVIEW_CROP
        }
        options[CONF_PREVIEW_CROP_CAMERA] = session.for_camera
        if crop is not None:
            options[CONF_PREVIEW_CROP] = crop.as_dict()
        # The update listener starts the camera and the doorbells over.
        hass.config_entries.async_update_entry(session.entry, options=options)
        # One choice per flow: Home Assistant's dialog goes on from here.
        async_close_session(hass, session)
        session.saved.set()
        return web.Response(status=HTTPStatus.NO_CONTENT, headers=_HEADERS)


class CropImageView(HomeAssistantView):
    """The whole current picture for the page."""

    url = IMAGE_URL
    name = "api:unifi_access_intercom:crop:image"
    requires_auth = False  # an <img> carries no login; the token protects it

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return a JPEG."""
        hass = request.app[KEY_HASS]
        if (session := _sessions(hass).get(token)) is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        try:
            async with asyncio.timeout(IMAGE_TIMEOUT):
                image = await async_full_image(hass, session.entry)
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("No picture to choose the preview from: %r", err)
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return web.Response(body=image, content_type="image/jpeg", headers=_HEADERS)


@callback
def async_register_crop_views(hass: HomeAssistant) -> None:
    """Register the page once (from ``async_setup``)."""
    hass.http.register_view(CropView())
    hass.http.register_view(CropImageView())
