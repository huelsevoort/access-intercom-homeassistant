"""Constants for the UniFi Access Intercom integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from unifi_access_intercom import DEFAULT_PORT as LIBRARY_DEFAULT_PORT

DOMAIN: Final = "unifi_access_intercom"
MANUFACTURER: Final = "Ubiquiti"
CALL_TARGET_MODEL: Final = "Call target"
# What the controller no longer lists is removed after this long.
STALE_AFTER: Final = timedelta(minutes=10)

CONF_VERIFY_SSL: Final = "verify_ssl"
CONF_RTSPS_URL: Final = "rtsps_url"
CONF_WEBHOOK_ID: Final = "webhook_id"
# The webhook URL a delivery arrived on, so a restart need not prove it again.
CONF_WEBHOOK_CONFIRMED: Final = "webhook_confirmed_url"
DEFAULT_PORT: Final = LIBRARY_DEFAULT_PORT
DEFAULT_VERIFY_SSL: Final = False

# Optional UniFi OS API key for the Protect Integration API (Talkback, channels).
CONF_PROTECT_API_KEY: Final = "protect_api_key"
# Options of the entry: the Intercom's microphone gain, motion detection, night picture.
CONF_AUDIO_GAIN: Final = "audio_gain_db"
CONF_MOTION_DETECTION: Final = "motion_detection"
CONF_MOTION_SENSITIVITY: Final = "motion_sensitivity"
# Seconds: how long motion stays on, how far recordings go back.
CONF_MOTION_HOLD: Final = "motion_hold_s"
CONF_RECORDING_LEAD: Final = "recording_lead_s"
# Zones, and what motion sets off (``hap/zones.py``).
CONF_MOTION_SETUP: Final = "motion_setup"
# The part of the picture previews show, as fractions; missing for all of it.
CONF_PREVIEW_CROP: Final = "preview_crop"
CONF_PREVIEW_CROP_CAMERA: Final = "preview_crop_camera"
CONF_NIGHT_PICTURE: Final = "night_picture"
# Which channel a live view gets, at home and away (``hap/quality.py``).
CONF_LIVE_QUALITY: Final = "live_quality"
CONF_LIVE_QUALITY_AWAY: Final = "live_quality_away"
CONF_LIVE_OTHERS_AWAY: Final = "live_other_networks_away"
# Info cards in the picture: their places, per kind of picture (``overlay.py``).
CONF_OVERLAY: Final = "overlay"
# Brightness, colours etc. by day and night (``picture_look.py``).
CONF_PICTURE_LOOK: Final = "picture_look"
DEFAULT_AUDIO_GAIN: Final = 12.0
DEFAULT_MOTION_SENSITIVITY: Final = 50
DEFAULT_MOTION_HOLD: Final = 20.0
DEFAULT_RECORDING_LEAD: Final = 5.0

# A HomeKit doorbell is a config subentry: one per synced Call target.
SUBENTRY_HOMEKIT: Final = "homekit_doorbell"
CONF_CALL_TARGET: Final = "call_target_id"
CONF_HOMEKIT_LOCK: Final = "lock"
CONF_HOMEKIT_HOLD: Final = "keep_unlocked"
CONF_HOMEKIT_CONTACT: Final = "door_contact"
CONF_HOMEKIT_PORT: Final = "port"
HOMEKIT_PORT_START: Final = 21100
