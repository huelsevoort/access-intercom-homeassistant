"""Fixtures: a config entry and a fake library client built from recorded data."""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import Topology

from custom_components.unifi_access_intercom.const import (
    CONF_VERIFY_SSL,
    DEFAULT_PORT,
    DOMAIN,
)

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "192.0.2.10"
TOKEN = "test-token"  # noqa: S105
INTERCOM_ID = "intercom0000000000000ccf2"
DOOR_ID = "door000000000000000947d"
VIEWER_IDS = ("viewer000000000000005a13", "viewer0000000000000059dc")
RTSPS_URL = "rtsps://192.0.2.1:7441/streamkey0000000"
THUMBNAIL = b"\xff\xd8\xff\xe0door-thumbnail"
USER_INPUT: dict[str, Any] = {
    CONF_HOST: HOST,
    CONF_PORT: DEFAULT_PORT,
    CONF_API_TOKEN: TOKEN,
    CONF_VERIFY_SSL: False,
}


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())["data"]


def recorded_topology() -> Topology:
    return Topology.from_api(load("devices.json"), load("doors.json"))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let HA load the integration from custom_components."""


@pytest.fixture
def mock_client() -> Generator[MagicMock]:
    """Replace the library client everywhere the integration creates one."""
    client = MagicMock()
    client.get_topology = AsyncMock(return_value=recorded_topology())
    client.missing_permissions = AsyncMock(return_value=set())
    client.get_static = AsyncMock(return_value=THUMBNAIL)
    with (
        patch(
            "custom_components.unifi_access_intercom.UnifiAccessClient",
            return_value=client,
        ) as factory,
        patch(
            "custom_components.unifi_access_intercom.config_flow.UnifiAccessClient",
            new=factory,
        ),
    ):
        client.factory = factory
        yield client


@pytest.fixture
def config_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Front Door", unique_id=HOST, data=dict(USER_INPUT)
    )


@pytest.fixture
def mock_stream_probe() -> Generator[AsyncMock]:
    """Stand in for opening the RTSPS stream in the config flow."""
    with patch(
        "custom_components.unifi_access_intercom.config_flow."
        "async_check_stream_client_error",
        new=AsyncMock(return_value=None),
    ) as probe:
        yield probe
