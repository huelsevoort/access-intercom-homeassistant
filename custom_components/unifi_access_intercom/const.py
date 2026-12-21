"""Constants for the UniFi Access Intercom integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from unifi_access_intercom import DEFAULT_PORT as LIBRARY_DEFAULT_PORT

DOMAIN: Final = "unifi_access_intercom"
MANUFACTURER: Final = "Ubiquiti"

CONF_VERIFY_SSL: Final = "verify_ssl"
CONF_RTSPS_URL: Final = "rtsps_url"
DEFAULT_PORT: Final = LIBRARY_DEFAULT_PORT
DEFAULT_VERIFY_SSL: Final = False

# Stopgap until live state arrives over the WebSocket (#25).
UPDATE_INTERVAL: Final = timedelta(seconds=60)
