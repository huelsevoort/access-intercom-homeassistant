"""Firmware versions of the Access chain devices.

No Access endpoint can be asked for a device's firmware. It travels with
events instead: every webhook delivery and every WebSocket device update
carries the device with ``firmware`` (``v1.12.16.0``). At setup the
``updates`` topic of the system log fills the gap until the first event:
each ``access.device.upgrade`` entry names the device and the version it
went to (``v1.12.16``). Both forms are shown as ``1.12.16``.

Shapes checked against the 2026-12-21 capture (Access 4.3.26).
"""

from __future__ import annotations

import re
from typing import Any, Final

UPGRADE_LOG_TYPE: Final = "access.device.upgrade"
UPDATES_TOPIC: Final = "updates"
_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)")
# Targets of an upgrade entry that are not the device itself.
_NOT_A_DEVICE: Final = frozenset({"door", "building", "floor", "device_version"})


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def normalize_firmware(value: object) -> str | None:
    """Return ``1.12.16`` for ``v1.12.16`` and ``v1.12.16.0``; junk is ``None``."""
    if not isinstance(value, str) or not (match := _VERSION.fullmatch(value.strip())):
        return None
    parts = match.group(1).split(".")
    if len(parts) == 4 and parts[3] == "0":  # noqa: PLR2004 - build number
        parts = parts[:3]
    return ".".join(parts)


def firmware_from_device(device: object) -> tuple[str, str] | None:
    """Return ``(device id, firmware)`` from a device object in an event."""
    data = _mapping(device)
    device_id = data.get("unique_id") or data.get("id")
    firmware = normalize_firmware(data.get("firmware"))
    if not isinstance(device_id, str) or not device_id or firmware is None:
        return None
    return device_id, firmware


def firmware_from_upgrade_logs(hits: list[dict[str, Any]]) -> dict[str, str]:
    """Return the newest firmware per device from ``updates`` log hits."""
    newest: dict[str, tuple[int, str]] = {}
    for hit in hits:
        source = _mapping(hit.get("_source"))
        event = _mapping(source.get("event"))
        if event.get("type") != UPGRADE_LOG_TYPE or event.get("result") != "SUCCESS":
            continue
        targets = [t for t in source.get("target") or [] if isinstance(t, dict)]
        device_id = next(
            (
                t.get("id")
                for t in targets
                if t.get("type") not in _NOT_A_DEVICE and t.get("id")
            ),
            None,
        )
        firmware = next(
            (
                normalize_firmware(t.get("display_name"))
                for t in targets
                if t.get("type") == "device_version"
            ),
            None,
        )
        published = event.get("published")
        if not isinstance(device_id, str) or firmware is None:
            continue
        when = published if isinstance(published, int) else 0
        if device_id not in newest or when > newest[device_id][0]:
            newest[device_id] = (when, firmware)
    return {device_id: firmware for device_id, (_, firmware) in newest.items()}
