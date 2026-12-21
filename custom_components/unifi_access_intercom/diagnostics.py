"""Diagnostics: entry settings with secrets redacted, and the Topology's shape.

#34 extends this with full redaction of MACs, IPs and resident names.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_TOKEN, CONF_HOST
from homeassistant.core import HomeAssistant

from .const import CONF_RTSPS_URL
from .coordinator import UnifiAccessIntercomConfigEntry

# The unique id is the host, so is the title without an Intercom, and the
# RTSPS URL carries the stream key.
TO_REDACT = {CONF_API_TOKEN, CONF_HOST, CONF_RTSPS_URL, "title", "unique_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001
    entry: UnifiAccessIntercomConfigEntry,
) -> dict[str, Any]:
    """Return what helps debugging without anything secret."""
    topology = entry.runtime_data.data
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "topology": {
            "intercoms": len(topology.intercoms),
            "viewers": len(topology.viewers),
            "doors": len(topology.doors),
        },
    }
