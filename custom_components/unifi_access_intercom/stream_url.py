"""Check the RTSPS URLs of the Intercom's camera, from the owner or Protect."""

from __future__ import annotations

from typing import Final

from homeassistant.components.stream import (
    CONF_VERIFY_SSL as STREAM_VERIFY_SSL,
)
from homeassistant.components.stream import (
    StreamClientError,
    StreamOpenClientError,
    async_check_stream_client_error,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from yarl import URL

_STREAM_SCHEMES: Final = frozenset({"rtsps", "rtsp"})
_STREAM_ERRORS: Final = {
    StreamClientError.Unauthorized: "stream_unauthorized",
    StreamClientError.Forbidden: "stream_unauthorized",
    StreamClientError.NotFound: "stream_not_found",
}


class InvalidStreamError(Exception):
    """The RTSPS URL is malformed or the stream does not open."""

    def __init__(self, error: str) -> None:
        """Carry the translation key of the form error."""
        super().__init__(error)
        self.error = error


def normalize_stream_url(raw: str) -> str:
    """Turn what the owner pasted into a URL HA's stream can open.

    Protect's copy button adds ``?enableSrtp``. FFmpeg 9.1 opens the stream
    either way (checked live), so it is dropped only to store one canonical
    URL. Scrypted / Homebridge write RTSPS without SRTP as ``rtspx://``.
    Plain ``rtsp://`` (port 7447) is accepted but never proposed.
    """
    try:
        url = URL(raw.strip())
    except ValueError as err:
        error = "invalid_stream_url"
        raise InvalidStreamError(error) from err
    if url.scheme == "rtspx":
        url = url.with_scheme("rtsps")
    if url.scheme not in _STREAM_SCHEMES or not url.host:
        error = "invalid_stream_url"
        raise InvalidStreamError(error)
    if "enableSrtp" in url.query:
        url = url.without_query_params("enableSrtp")
    return str(url)


async def async_validate_stream(hass: HomeAssistant, raw: str) -> str:
    """Open the stream once, TLS unverified, and return the URL to store."""
    url = normalize_stream_url(raw)
    try:
        # HA annotates the options as str values, yet validates verify_ssl as bool.
        await async_check_stream_client_error(
            hass,
            url,
            {STREAM_VERIFY_SSL: False},  # type: ignore[dict-item]
        )
    except StreamOpenClientError as err:
        error = _STREAM_ERRORS.get(err.error_code, "stream_failed")
        raise InvalidStreamError(error) from err
    except HomeAssistantError as err:
        error = "stream_failed"
        raise InvalidStreamError(error) from err
    return url
