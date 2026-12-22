"""Fixtures: a config entry and a fake library client built from recorded data."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.const import CONF_API_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from unifi_access_intercom import (
    RING_WEBHOOK_EVENTS,
    AccessEvent,
    AccessMethods,
    ClientStats,
    EmergencyStatus,
    LockRule,
    Topology,
    Visitor,
    WebhookEndpoint,
    parse_event,
)

from custom_components.unifi_access_intercom.const import (
    CONF_VERIFY_SSL,
    DEFAULT_PORT,
    DOMAIN,
)
from custom_components.unifi_access_intercom.discovery import Console

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "192.0.2.10"
TOKEN = "test-token"  # noqa: S105
INTERCOM_ID = "intercom0000000000000ccf2"
DOOR_ID = "door000000000000000947d"
VIEWER_IDS = ("viewer000000000000005a13", "viewer0000000000000059dc")
CALL_TARGET_IDS = (
    "directory00000000000000a1",
    "directory00000000000000b2",
    "directory00000000000000c3",
)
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


def intercom_frame(*extensions: dict[str, Any] | None) -> AccessEvent:
    """A v1 Intercom device update; ``None`` drops ``extensions[]`` entirely."""
    data: dict[str, Any] = {"unique_id": INTERCOM_ID, "is_online": True}
    if extensions != (None,):
        data["extensions"] = list(extensions)
    event = parse_event(
        json.dumps({"event": "access.data.device.update", "data": data})
    )
    assert event is not None
    return event


def viewer_pair(target_id: str, viewer_id: str) -> dict[str, Any]:
    return {
        "extension_name": "intercom_pair",
        "target_type": "viewer_device",
        "source_id": viewer_id,
        "target_value": target_id,
    }


def admin_pair(target_id: str) -> dict[str, Any]:
    return {
        "extension_name": "intercom_pair",
        "target_type": "admin",
        "target_value": target_id,
    }


async def pass_time(hass: HomeAssistant, seconds: float) -> None:
    """Fire every timer due within ``seconds`` and let its work finish."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    for _ in range(5):
        await hass.async_block_till_done()
        await asyncio.sleep(0)


def recorded_topology() -> Topology:
    return Topology.from_api(load("devices.json"), load("doors.json"))


@pytest.fixture(autouse=True)
def no_reported_calls(caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Fail a test when Home Assistant reports a deprecated or blocking call."""
    yield
    reported = [
        record.getMessage()
        for phase in ("setup", "call")
        for record in caplog.get_records(phase)
        if record.name in {"homeassistant.helpers.frame", "homeassistant.util.loop"}
    ]
    assert not reported


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let HA load the integration from custom_components."""


@pytest.fixture(autouse=True)
def auto_mock_zeroconf(mock_async_zeroconf: MagicMock) -> None:
    """Zeroconf is a dependency (HomeKit doorbells advertise through it)."""


class FakeEventStream:
    """Stands in for the library's ``EventStream``; tests push into it."""

    def __init__(
        self,
        client: object,
        on_event: Callable[[AccessEvent], None],
        *,
        on_connection: Callable[[bool], None] | None = None,
    ) -> None:
        self.client = client
        self.on_event = on_event
        self.on_connection = on_connection
        self.error: BaseException | None = None
        self.running = False
        self.cancelled = False
        self.runs = 0
        self.connects = 0
        self.frames = 0
        self.unreadable = 0
        self.last_frame_at: datetime | None = None
        self._ran = asyncio.Condition()

    async def reached(self, runs: int) -> None:
        """Wait until ``run`` was called that often."""
        async with asyncio.timeout(5), self._ran:
            await self._ran.wait_for(lambda: self.runs >= runs)

    async def run(self) -> None:
        self.runs += 1
        async with self._ran:
            self._ran.notify_all()
        # Like the real one, never fail without going through the loop.
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        self.running = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    def push(self, event: AccessEvent) -> None:
        self.frames += 1
        self.on_event(event)

    def set_connected(self, connected: bool) -> None:  # noqa: FBT001
        assert self.on_connection is not None
        self.on_connection(connected)


class StreamList(list[FakeEventStream]):
    """The streams created; ``error`` makes each new one fail on ``run``."""

    error: BaseException | None = None


@pytest.fixture
def mock_stream() -> Generator[StreamList]:
    """Patch the integration's ``EventStream``; yields the streams created."""
    streams = StreamList()

    def factory(*args: Any, **kwargs: Any) -> FakeEventStream:
        stream = FakeEventStream(*args, **kwargs)
        stream.error = streams.error
        streams.append(stream)
        return stream

    with patch(
        "custom_components.unifi_access_intercom.coordinator.EventStream",
        side_effect=factory,
    ):
        yield streams


WEBHOOK_SECRET = "webhook-secret-0000"  # noqa: S105


async def _created_endpoint(
    name: str, endpoint: str, *, events: tuple[str, ...] = RING_WEBHOOK_EVENTS
) -> WebhookEndpoint:
    return WebhookEndpoint("endpoint-0001", name, endpoint, events, WEBHOOK_SECRET)


async def _updated_endpoint(
    webhook_id: str,
    name: str,
    endpoint: str,
    *,
    events: tuple[str, ...] = RING_WEBHOOK_EVENTS,
) -> WebhookEndpoint:
    return WebhookEndpoint(webhook_id, name, endpoint, events, None)


@pytest.fixture
def mock_client(mock_stream: StreamList) -> Generator[MagicMock]:
    """Replace the library client everywhere the integration creates one."""
    client = MagicMock()
    client.stats = ClientStats()
    client.get_topology = AsyncMock(return_value=recorded_topology())
    client.missing_permissions = AsyncMock(return_value=set())
    client.get_static = AsyncMock(return_value=THUMBNAIL)
    client.get_call_target_names = AsyncMock(return_value={})
    client.list_webhooks = AsyncMock(return_value=[])
    client.create_webhook = AsyncMock(side_effect=_created_endpoint)
    client.update_webhook = AsyncMock(side_effect=_updated_endpoint)
    client.delete_webhook = AsyncMock()
    client.get_system_logs = AsyncMock(return_value=[])
    client.get_upgraded_firmware = AsyncMock(return_value={})
    client.get_lock_rule = AsyncMock(return_value=LockRule(None, None, None))
    client.set_lock_rule = AsyncMock()
    client.get_emergency = AsyncMock(
        return_value=EmergencyStatus(evacuation=False, lockdown=False)
    )
    client.set_emergency = AsyncMock()
    client.get_access_methods = AsyncMock(
        return_value=AccessMethods({"pin_code": True, "qr_code": False})
    )
    client.create_visitor = AsyncMock(return_value=Visitor("visitor-1", 1))
    client.generate_pin = AsyncMock(return_value="4711")
    client.assign_pin = AsyncMock()
    client.assign_qr = AsyncMock()
    client.download_qr = AsyncMock(return_value=b"\x89PNGqr")
    client.cancel_visitor = AsyncMock()
    client.delete_visitor = AsyncMock()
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


@dataclass
class FakeNetwork:
    """The consoles on the network, as the config flow sees them."""

    gateway: Console | None = None
    scan: list[Console] = field(default_factory=list)
    consoles: dict[str, Console] = field(default_factory=dict)
    scans: int = 0

    def add(self, host: str, mac: str | None = None, name: str | None = None) -> None:
        self.consoles[host] = Console(host, mac, name)


@pytest.fixture(autouse=True)
def network() -> Generator[FakeNetwork]:
    """Keep the config flow off the real network; the router runs Access."""
    fake = FakeNetwork(gateway=Console("192.0.2.254", name="Router"))

    async def gateway(hass: HomeAssistant) -> Console | None:
        return fake.gateway

    async def scan(hass: HomeAssistant) -> list[Console]:
        fake.scans += 1
        return fake.scan

    async def console_at(hass: HomeAssistant, host: str) -> Console | None:
        return fake.consoles.get(host)

    async def identify(hass: HomeAssistant, host: str) -> Console:
        return fake.consoles.get(host, Console(host))

    async def has_access(hass: HomeAssistant, host: str) -> bool:
        return host in fake.consoles

    with patch.multiple(
        "custom_components.unifi_access_intercom.config_flow",
        async_gateway_console=gateway,
        async_scan=scan,
        async_console_at=console_at,
        async_identify=identify,
        async_has_access=has_access,
    ):
        yield fake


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


INTERNAL_URL = "http://192.0.2.50:8123"


@pytest.fixture
async def internal_url(hass: HomeAssistant) -> None:
    """Give HA an internal URL the controller webhook can point at."""
    await async_process_ha_core_config(hass, {"internal_url": INTERNAL_URL})


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Create entities that are disabled by default as enabled."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
        new_callable=PropertyMock,
    ):
        yield
