"""Diagnostics: the integration's state, with nothing that identifies a home.

Left out: the token, host, RTSPS URL (it carries the stream key) and webhook
id; every name and alias (Viewer aliases and Call target names are
residents' names, Door and device names can be an address); thumbnail paths
(they carry the reader's MAC). Ids, which can be MACs, are replaced by
pseudonyms that hold only within one download. Models and states stay.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_TOKEN, CONF_HOST
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CALL_TARGET,
    CONF_PROTECT_API_KEY,
    CONF_RTSPS_URL,
    CONF_WEBHOOK_CONFIRMED,
    CONF_WEBHOOK_ID,
)
from .coordinator import UnifiAccessIntercomConfigEntry
from .hap.redact import redact

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

REDACTED = "**REDACTED**"
TO_REDACT = {
    CONF_API_TOKEN,
    CONF_CALL_TARGET,
    CONF_HOST,
    CONF_PROTECT_API_KEY,
    CONF_RTSPS_URL,
    CONF_WEBHOOK_CONFIRMED,
    CONF_WEBHOOK_ID,
    "alias",
    # What the console was found by: its MAC or address.
    "discovery_keys",
    "name",
    "thumbnail_path",
    # The unique id is the host; the title is a device name or the host.
    "title",
    "unique_id",
}


def _plain(value: object) -> object:
    """Make dataclass values JSON friendly: sets sorted, enums and times as text."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        # Capability names: strings.
        return sorted(str(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str | bool | int | float) or value is None:
        return value
    return str(value)


def _record(item: DataclassInstance) -> dict[str, Any]:
    return cast("dict[str, Any]", _plain(asdict(item)))


class _Pseudonyms:
    """Replace ids with keyed hashes, fresh for every download.

    Access device ids can be MACs, a space small enough to reverse a plain
    hash. A random key keeps the ids consistent within one download (what
    debugging needs) and unlinkable to the device.
    """

    def __init__(self) -> None:
        self._key = secrets.token_bytes(16)

    def __call__(self, value: str | None) -> str | None:
        if not value:
            return value
        digest = hmac.new(self._key, value.encode(), hashlib.sha256).hexdigest()
        return f"id_{digest[:12]}"

    def record(self, item: DataclassInstance) -> dict[str, Any]:
        data = _record(item)
        for key in ("id", "location_id"):
            if key in data:
                data[key] = self(data[key])
        return data


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
) -> dict[str, Any]:
    """Return what helps debugging without anything secret or personal."""
    coordinator = entry.runtime_data
    topology = coordinator.data
    webhook, fallback = coordinator.webhook, coordinator.fallback
    pseudo = _Pseudonyms()
    state = {
        "topology": {
            "intercoms": [pseudo.record(d) for d in topology.intercoms],
            "viewers": [pseudo.record(d) for d in topology.viewers],
            "hubs": [pseudo.record(d) for d in topology.hubs],
            "unknown_devices": [pseudo.record(d) for d in topology.unknown_devices],
            "doors": [pseudo.record(d) for d in topology.doors],
        },
        "call_targets": [
            {
                "id": pseudo(known.id),
                "intercom_id": pseudo(known.intercom_id),
                "name": known.name,
                "viewer_ids": [pseudo(v) for v in known.target.viewer_ids],
                "has_app_users": known.target.has_app_users,
                "listed": coordinator.call_targets.is_listed(known.id),
            }
            for known in coordinator.call_targets.values()
        ],
        "call_targets_complete": coordinator.call_targets.complete,
        "connected": coordinator.connected,
        "connection_losses": coordinator.connection_losses,
        "token_rejections": coordinator.token_rejections,
        "last_update_success": coordinator.last_update_success,
        "traffic": _plain(coordinator.traffic()),
        "rings": {
            # Library errors can quote the controller's address.
            "webhook_error": (
                redact(webhook.error).replace(entry.data[CONF_HOST], REDACTED)
                if webhook and webhook.error
                else None
            ),
            "webhook_confirmed": bool(fallback and fallback.confirmed),
            "webhook_deliveries": webhook.deliveries if webhook else 0,
            "webhook_events": dict(sorted(webhook.events.items())) if webhook else {},
            "webhook_rejected": webhook.rejected if webhook else 0,
            "webhook_last_delivery": _plain(webhook.last_delivery if webhook else None),
            "log_fallback_polling": bool(fallback and fallback.active),
            "log_reads": fallback.polls if fallback else 0,
            "log_read_failures": fallback.failures if fallback else 0,
        },
        "lock_rules": {
            pseudo(door_id): _record(rule)
            for door_id, rule in coordinator.lock_rules.items()
        },
        "emergency": (
            _record(coordinator.emergency) if coordinator.emergency else None
        ),
        "access_methods": {
            pseudo(device_id): dict(methods.enabled)
            for device_id, methods in coordinator.access_methods.items()
        },
        "homekit": (
            coordinator.homekit.as_diagnostics() if coordinator.homekit else None
        ),
        # What happened lately; holds no names, ids or addresses.
        "journal": coordinator.journal.as_diagnostics(),
    }
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        **async_redact_data(state, TO_REDACT),
    }
