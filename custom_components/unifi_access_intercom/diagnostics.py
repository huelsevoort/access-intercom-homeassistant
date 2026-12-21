"""Diagnostics: the integration's state, with nothing that identifies a home.

Left out: the token, host, RTSPS URL (it carries the stream key) and webhook
id; every name and alias (Viewer aliases and Call target names are
residents' names, Door and device names can be an address); thumbnail paths
(they carry the reader's MAC). Ids, models and states stay: they are what
debugging needs.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_TOKEN, CONF_HOST
from homeassistant.core import HomeAssistant

from .const import CONF_RTSPS_URL, CONF_WEBHOOK_ID
from .coordinator import UnifiAccessIntercomConfigEntry

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

REDACTED = "**REDACTED**"
TO_REDACT = {
    CONF_API_TOKEN,
    CONF_HOST,
    CONF_RTSPS_URL,
    CONF_WEBHOOK_ID,
    "alias",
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


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
) -> dict[str, Any]:
    """Return what helps debugging without anything secret or personal."""
    coordinator = entry.runtime_data
    topology = coordinator.data
    webhook, fallback = coordinator.webhook, coordinator.fallback
    state = {
        "topology": {
            "intercoms": [_record(d) for d in topology.intercoms],
            "viewers": [_record(d) for d in topology.viewers],
            "hubs": [_record(d) for d in topology.hubs],
            "unknown_devices": [_record(d) for d in topology.unknown_devices],
            "doors": [_record(d) for d in topology.doors],
        },
        "call_targets": [
            {
                "id": known.id,
                "intercom_id": known.intercom_id,
                "name": known.name,
                "viewer_ids": list(known.target.viewer_ids),
                "has_app_users": known.target.has_app_users,
            }
            for known in coordinator.call_targets.values()
        ],
        "call_targets_authoritative": coordinator.call_targets_authoritative,
        "connected": coordinator.connected,
        "rings": {
            # Library errors can quote the controller's address.
            "webhook_error": (
                webhook.error.replace(entry.data[CONF_HOST], REDACTED)
                if webhook and webhook.error
                else None
            ),
            "webhook_confirmed": bool(fallback and fallback.confirmed),
            "log_fallback_polling": bool(fallback and fallback.active),
        },
        "lock_rules": {
            door_id: _record(rule) for door_id, rule in coordinator.lock_rules.items()
        },
        "emergency": (
            _record(coordinator.emergency) if coordinator.emergency else None
        ),
        "access_methods": {
            device_id: dict(methods.enabled)
            for device_id, methods in coordinator.access_methods.items()
        },
    }
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        **async_redact_data(state, TO_REDACT),
    }
