"""The Intercom as a camera in Protect: its channels, Talkback, a picture.

Optional: without an API key only the stream URL the owner entered is known,
and every call raises ``ProtectError``. The same goes while Protect does not
answer: it may be down when Home Assistant starts (console update, power
cut), so it is asked again later with growing pauses, by itself.

``sources`` always answers and grows once Protect lists its channels.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Final

from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later

from .const import CONF_PROTECT_API_KEY, CONF_RTSPS_URL, CONF_VERIFY_SSL, DOMAIN
from .hap.ffmpeg import Sources
from .protect import ProtectAuthError, ProtectClient, ProtectError
from .stream_url import InvalidStreamError, normalize_stream_url

if TYPE_CHECKING:
    from .coordinator import UnifiAccessIntercomConfigEntry
    from .protect import ProtectCameraInfo

_LOGGER = logging.getLogger(__name__)

# Do not hold up the start of Home Assistant for longer.
START_S: Final = 8.0
RETRY_MIN_S: Final = 30.0
RETRY_MAX_S: Final = 1800.0
# Only tell the owner about a rejected API key after this many tries: the
# console answers 401 for a while when it updates.
AUTH_ATTEMPTS: Final = 3


def _client(
    hass: HomeAssistant, host: str, key: str, *, verify_ssl: bool
) -> ProtectClient:
    return ProtectClient(
        async_get_clientsession(hass, verify_ssl=verify_ssl), host, key
    )


async def async_check_protect_key(
    hass: HomeAssistant, host: str, key: str, *, verify_ssl: bool
) -> None:
    """List Protect's cameras with a UniFi OS API key; raises ``ProtectError``."""
    await _client(hass, host, key, verify_ssl=verify_ssl).find_camera("000000000000")


class ProtectCamera:
    """Find the Intercom in Protect and ask it things."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiAccessIntercomConfigEntry,
        mac: Callable[[], str | None],
        on_channels: Callable[[], Awaitable[None]],
        note: Callable[[str], None],
    ) -> None:
        """Ask nothing until ``async_start``.

        ``mac`` is what Protect knows the Intercom by, None while it is not
        known. ``on_channels`` is called when ``sources`` changed, for those
        who hold a stream open.
        """
        self._hass = hass
        self._entry = entry
        self._mac = mac
        self._on_channels = on_channels
        self._note = note
        # Empty without a camera; then nobody asks for a stream.
        self._url: str = entry.data.get(CONF_RTSPS_URL) or ""
        self.sources = Sources(high=self._url)
        self._protect: ProtectClient | None = None
        self._camera: ProtectCameraInfo | None = None
        self._error: str | None = None
        self._failures = 0
        self._retry: CALLBACK_TYPE | None = None
        self._stopped = False

    @property
    def configured(self) -> bool:
        """Whether there is an API key, so asking can ever work."""
        return bool(self._entry.data.get(CONF_PROTECT_API_KEY))

    async def async_start(self) -> None:
        """Look for the Intercom, for a moment; never fails."""
        if not self.configured:
            ir.async_delete_issue(self._hass, DOMAIN, self._issue_id)
            return
        try:
            async with asyncio.timeout(START_S):
                await self._async_read()
        except TimeoutError:
            self._failed(ProtectError("timeout"))

    @callback
    def async_stop(self) -> None:
        """Ask no more; the repair issue stays, the key is still refused."""
        self._stopped = True
        if self._retry is not None:
            self._retry()
            self._retry = None

    async def talkback(self) -> tuple[str, int]:
        """Open a Talkback session; return where to send Opus RTP to."""
        protect, camera = self._found()
        target = await protect.talkback(camera.id)
        self._note("Talkback session opened")
        return target

    async def snapshot(self) -> bytes:
        """Return the whole current picture in full size, if Protect has it."""
        protect, camera = self._found()
        if not camera.full_hd_snapshot:
            msg = "only small pictures"
            raise ProtectError(msg)
        return await protect.snapshot(camera.id, full_hd=True)

    async def small_snapshot(self) -> bytes:
        """Return the whole current picture, for a camera with only small ones."""
        protect, camera = self._found()
        if camera.full_hd_snapshot:
            msg = "full pictures failed already"
            raise ProtectError(msg)
        return await protect.snapshot(camera.id, full_hd=False)

    @property
    def status_light(self) -> bool | None:
        """Whether the status light is on, as far as known."""
        return self._camera.status_light if self._camera else None

    async def set_status_light(self, on: bool) -> None:  # noqa: FBT001
        """Turn the status light on or off."""
        protect, camera = self._found()
        await protect.set_status_light(camera.id, on=on)
        self._camera = camera._replace(status_light=on)
        self._note(f"Status light turned {'on' if on else 'off'}")

    async def read_status_light(self) -> bool | None:
        """Ask Protect whether the status light is on."""
        protect, camera = self._found()
        mac = self._mac()
        now = await protect.find_camera(mac) if mac else None
        if now is not None and self._camera is camera:  # not switched meanwhile
            self._camera = now
        return self.status_light

    def as_diagnostics(self) -> dict[str, object]:
        """Return what is known, without keys, ids or addresses."""
        return {
            "channels": {
                "high": bool(self.sources.high),
                "medium": bool(self.sources.medium),
                "low": bool(self.sources.low),
            },
            "protect_api_key": self.configured,
            "protect_camera_found": self._camera is not None,
            "protect_full_hd_snapshot": self._camera is not None
            and self._camera.full_hd_snapshot,
            "status_light": self.status_light,
            "protect_error": self._error,
        }

    def _found(self) -> tuple[ProtectClient, ProtectCameraInfo]:
        if self._protect is None or self._camera is None:
            msg = "Protect has not answered yet"
            raise ProtectError(msg)
        return self._protect, self._camera

    @property
    def _issue_id(self) -> str:
        return f"protect_key_{self._entry.entry_id}"

    async def _async_read(self) -> None:
        """Find the camera id and the other channels."""
        if (mac := self._mac()) is None:
            return
        data = self._entry.data
        protect = _client(
            self._hass,
            data[CONF_HOST],
            data[CONF_PROTECT_API_KEY],
            verify_ssl=data[CONF_VERIFY_SSL],
        )
        try:
            camera = await protect.find_camera(mac)
            streams = await protect.rtsps_streams(camera.id) if camera else {}
        except ProtectError as err:
            self._failed(err)
            return
        if self._stopped:
            return
        self._failures = 0
        ir.async_delete_issue(self._hass, DOMAIN, self._issue_id)
        if camera is None:
            self._error = "intercom_not_found"
            self._note("Protect does not list the Intercom")
            return
        self._error = None
        self._protect = protect
        self._camera = camera
        channels: dict[str, str] = {}
        for channel, raw in streams.items():
            try:
                channels[channel] = normalize_stream_url(raw)
            except InvalidStreamError:
                continue
        self._note(f"Protect lists the Intercom, channels: {', '.join(channels)}")
        before, self.sources = (
            self.sources,
            Sources(
                high=self._url,
                medium=channels.get("medium"),
                low=channels.get("low"),
            ),
        )
        if self.sources != before:
            await self._on_channels()

    @callback
    def _failed(self, err: ProtectError) -> None:
        """Go on without Protect for now and ask again later."""
        if self._stopped:
            return
        if self._failures == 0:
            _LOGGER.warning(
                "Protect API: %s; Talkback and the small channels are off until it "
                "answers",
                err,
            )
        self._note(f"Protect API failed: {err.kind}")
        self._error = type(err).__name__
        self._failures += 1
        if isinstance(err, ProtectAuthError) and self._failures >= AUTH_ATTEMPTS:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="protect_key",
            )
        delay = min(RETRY_MIN_S * 2 ** min(self._failures - 1, 10), RETRY_MAX_S)
        self._retry = async_call_later(self._hass, delay, self._async_retry)

    async def _async_retry(self, _now: datetime) -> None:
        self._retry = None
        await self._async_read()
