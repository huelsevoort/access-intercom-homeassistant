"""The few Protect Integration API calls the HomeKit doorbell needs.

Authenticated with a UniFi OS API key (``X-API-KEY``), optional: without it
there is no Talkback, and live view and motion detection use the one RTSPS
URL the owner entered. The Intercom is found in Protect by its MAC, which
is also its Access device id.
"""

from __future__ import annotations

import json
from typing import Any, Final, NamedTuple
from urllib.parse import urlsplit

import aiohttp

API_PATH: Final = "/proxy/protect/integration/v1"
TIMEOUT: Final = aiohttp.ClientTimeout(total=10)
JPEG_START: Final = b"\xff\xd8"
TALKBACK_SCHEMES: Final = frozenset({"rtp", "udp"})


class ProtectError(Exception):
    """A Protect call failed.

    The message can quote the console's address; ``kind`` never does.
    """

    def __init__(self, message: str, *, kind: str | None = None) -> None:
        """Take the message for ``kind`` too, unless there is one."""
        super().__init__(message)
        self.kind = kind or message


class ProtectAuthError(ProtectError):
    """Protect rejected the API key."""


def normalize_mac(value: str) -> str:
    """``AA:BB:..`` or ``aabb..`` to ``AABB..``."""
    return value.replace(":", "").replace("-", "").upper()


class ProtectCameraInfo(NamedTuple):
    """What Protect says about a camera."""

    id: str
    # Without it Protect answers HTTP 400 to a request for a big snapshot.
    full_hd_snapshot: bool
    status_light: bool | None = None


class ProtectClient:
    """Read the Intercom's camera, open Talkback, switch its status light."""

    def __init__(self, session: aiohttp.ClientSession, host: str, api_key: str) -> None:
        """Talk to the console at ``host`` (port 443)."""
        self._session = session
        self._base = f"https://{host}{API_PATH}"
        self._headers = {"X-API-KEY": api_key, "Accept": "application/json"}

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> bytes:
        try:
            async with self._session.request(
                method,
                f"{self._base}{path}",
                headers=self._headers,
                params=params,
                json=body,
                timeout=TIMEOUT,
            ) as resp:
                if resp.status in (401, 403):
                    msg = f"HTTP {resp.status}"
                    raise ProtectAuthError(msg)
                if resp.status >= 400:  # noqa: PLR2004
                    msg = f"HTTP {resp.status}"
                    raise ProtectError(msg)
                return await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            kind = type(err).__name__
            raise ProtectError(str(err) or kind, kind=kind) from err

    async def _json(self, method: str, path: str) -> Any:  # noqa: ANN401
        body = await self._request(method, path)
        try:
            return json.loads(body)
        except ValueError as err:
            msg = "the answer is not JSON"
            raise ProtectError(msg) from err

    async def find_camera(self, mac: str) -> ProtectCameraInfo | None:
        """Return the Protect camera of the device with this MAC."""
        cameras = await self._json("GET", "/cameras")
        wanted = normalize_mac(mac)
        for camera in cameras if isinstance(cameras, list) else []:
            if not isinstance(camera, dict):
                continue
            if normalize_mac(str(camera.get("mac") or "")) == wanted:
                flags = camera.get("featureFlags")
                led = camera.get("ledSettings")
                light = led.get("isEnabled") if isinstance(led, dict) else None
                return ProtectCameraInfo(
                    str(camera["id"]),
                    isinstance(flags, dict)
                    and flags.get("supportFullHdSnapshot") is True,
                    light if isinstance(light, bool) else None,
                )
        return None

    async def rtsps_streams(self, camera_id: str) -> dict[str, str]:
        """Return the RTSPS URLs Protect has on, by channel (high/medium/low)."""
        data = await self._json("GET", f"/cameras/{camera_id}/rtsps-stream")
        if not isinstance(data, dict):
            return {}
        return {
            channel: url
            for channel in ("high", "medium", "low")
            if isinstance(url := data.get(channel), str) and url
        }

    async def snapshot(self, camera_id: str, *, full_hd: bool) -> bytes:
        """Return a current JPEG; ``full_hd`` only if the camera has that."""
        image = await self._request(
            "GET",
            f"/cameras/{camera_id}/snapshot",
            {"highQuality": "true" if full_hd else "false"},
        )
        if not image.startswith(JPEG_START):
            msg = "the snapshot is not a JPEG"
            raise ProtectError(msg)
        return image

    async def set_status_light(self, camera_id: str, *, on: bool) -> None:
        """Turn the camera's status light on or off."""
        await self._request(
            "PATCH", f"/cameras/{camera_id}", body={"ledSettings": {"isEnabled": on}}
        )

    async def talkback(self, camera_id: str) -> tuple[str, int]:
        """Open a talkback session; return where to send Opus RTP to."""
        data = await self._json("POST", f"/cameras/{camera_id}/talkback-session")
        target = urlsplit(str(data.get("url") or "") if isinstance(data, dict) else "")
        if target.scheme not in TALKBACK_SCHEMES or not target.hostname:
            msg = f"unexpected talkback target scheme {target.scheme!r}"
            raise ProtectError(msg)
        return target.hostname, target.port or 0
