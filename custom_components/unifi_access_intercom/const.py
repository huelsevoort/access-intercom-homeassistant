"""Constants for the UniFi Access Intercom integration."""

from __future__ import annotations

from typing import Final

from unifi_access_intercom import DEFAULT_PORT as LIBRARY_DEFAULT_PORT

DOMAIN: Final = "unifi_access_intercom"
MANUFACTURER: Final = "Ubiquiti"

CONF_VERIFY_SSL: Final = "verify_ssl"
CONF_RTSPS_URL: Final = "rtsps_url"
CONF_WEBHOOK_ID: Final = "webhook_id"
DEFAULT_PORT: Final = LIBRARY_DEFAULT_PORT
DEFAULT_VERIFY_SSL: Final = False
