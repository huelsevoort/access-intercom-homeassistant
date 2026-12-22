"""Pages of our own that the options flow links to, and what they share.

Home Assistant's forms cannot show a picture to arrange things on. So the
options flow links to such a page and waits. The page saves the choice
itself, so it counts even if the dialog missed it (a phone suspends the app
behind the browser). A random token that ends with the flow, or after
``LIFETIME``, protects it.

An external step would open the page by itself, but the options dialog of
Home Assistant shows those empty (2026.10).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .entity import site_intercom
from .hap.camera_picture import PictureError

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry

_LOGGER = logging.getLogger(__name__)

PAGE_URL: Final = "/api/unifi_access_intercom/{page}/{token}"
IMAGE_TIMEOUT: Final = 20.0
# Home Assistant keeps a flow whose dialog just vanished (a closed tab, a phone
# that sleeps) until it restarts. Its page must not work for that long.
LIFETIME: Final = timedelta(hours=2)
_SESSIONS: Final = f"{DOMAIN}_pages"
HEADERS: Final = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_POLICY: Final = (
    "default-src 'none'; img-src 'self' blob:; connect-src 'self'; "
    "style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@dataclass(frozen=True, slots=True)
class PageSession:
    """An options flow that waits for a page."""

    page: str
    entry: UnifiAccessIntercomConfigEntry
    # Options of the flow that are saved together with the page's choice.
    options: Mapping[str, object] = field(default_factory=dict)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    saved: asyncio.Event = field(default_factory=asyncio.Event)
    opened: datetime = field(default_factory=dt_util.utcnow)

    @property
    def url(self) -> str:
        """Address of the page, on whatever host the owner uses."""
        return PAGE_URL.format(page=self.page, token=self.token)


def _sessions(hass: HomeAssistant) -> dict[str, PageSession]:
    sessions: dict[str, PageSession] = hass.data.setdefault(_SESSIONS, {})
    return sessions


@callback
def async_open_session(hass: HomeAssistant, session: PageSession) -> None:
    """Let the page work until ``async_close_session``."""
    _sessions(hass)[session.token] = session


@callback
def async_close_session(hass: HomeAssistant, session: PageSession) -> None:
    """Shut the page once its flow is over."""
    _sessions(hass).pop(session.token, None)


@callback
def async_save(
    hass: HomeAssistant, session: PageSession, key: str, value: object
) -> None:
    """Store the page's choice under an option; None removes the option."""
    options = {k: v for k, v in session.entry.options.items() if k != key}
    options.update(session.options)
    if value is not None:
        options[key] = value
    # The update listener starts the camera and the doorbells over.
    hass.config_entries.async_update_entry(session.entry, options=options)
    # One choice per flow: Home Assistant's dialog goes on from here.
    async_close_session(hass, session)
    session.saved.set()


async def async_page(hass: HomeAssistant, file: Path, state: object) -> web.Response:
    """Return a page with its state filled in.

    The page runs in Home Assistant's own origin, next to the owner's login. So a
    name in the state must not end the script, and no other script may run.
    """
    page = await hass.async_add_executor_job(file.read_text, "utf-8")
    nonce = secrets.token_urlsafe(16)
    page = page.replace("<script>", f'<script nonce="{nonce}">')
    script_safe = json.dumps(state).replace("<", r"\u003c")
    return web.Response(
        text=page.replace("/*STATE*/ null", script_safe),
        content_type="text/html",
        headers={**HEADERS, "Content-Security-Policy": _POLICY.format(nonce=nonce)},
    )


async def async_full_image(
    hass: HomeAssistant, entry: UnifiAccessIntercomConfigEntry
) -> bytes:
    """Return the whole current picture, if need be from the camera's stream."""
    coordinator = entry.runtime_data
    if (homekit := coordinator.homekit) is not None and homekit.pictures is not None:
        try:
            return await homekit.pictures.plain()
        except PictureError as err:
            _LOGGER.debug("The page gets a picture of the stream: %s", err)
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


class PageView(HomeAssistantView):
    """Something that only an open session may see, and not forever."""

    # A browser window carries no login; the token protects it.
    requires_auth = False
    page: str

    def session(self, request: web.Request, token: str) -> PageSession:
        """Return the session of this page; 404 if there is none."""
        session = _sessions(request.app[KEY_HASS]).get(token)
        if (
            session is None
            or session.page != self.page
            or dt_util.utcnow() - session.opened > LIFETIME
        ):
            raise web.HTTPNotFound
        return session


class PageImageView(PageView):
    """The whole current picture for a page."""

    def __init__(self, page: str) -> None:
        """Serve it below that page's address."""
        self.page = page
        self.url = PAGE_URL.replace("{page}", page) + "/image"
        self.name = f"api:unifi_access_intercom:{page}:image"

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return a JPEG."""
        session = self.session(request, token)
        try:
            async with asyncio.timeout(IMAGE_TIMEOUT):
                image = await async_full_image(request.app[KEY_HASS], session.entry)
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("No picture for the page: %r", err)
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return web.Response(body=image, content_type="image/jpeg", headers=HEADERS)
