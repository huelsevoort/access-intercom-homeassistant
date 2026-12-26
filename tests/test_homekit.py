"""HomeKit doorbells end to end: a HAP test client pairs with the doorbell
the integration serves and checks Rings, the lock, motion and diagnostics."""

from __future__ import annotations

import asyncio
import builtins
import itertools
import json
import os
import socket
import threading
from collections.abc import AsyncGenerator, Generator
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigSubentryDataWithId
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pyhap.client import HAPClient
from pyhap.client.identity import ClientIdentity
from pyhap.loader import get_loader
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)
from unifi_access_intercom import LockRule, LockRuleType, Topology, UnifiAccessError

from custom_components.unifi_access_intercom import protect_camera
from custom_components.unifi_access_intercom.const import (
    CONF_AUDIO_GAIN,
    CONF_CALL_TARGET,
    CONF_HOMEKIT_CONTACT,
    CONF_HOMEKIT_HOLD,
    CONF_HOMEKIT_LOCK,
    CONF_HOMEKIT_PORT,
    CONF_LIVE_OTHERS_AWAY,
    CONF_LIVE_QUALITY,
    CONF_LIVE_QUALITY_AWAY,
    CONF_MOTION_DETECTION,
    CONF_NIGHT_PICTURE,
    CONF_PROTECT_API_KEY,
    CONF_RTSPS_URL,
    DOMAIN,
    STALE_AFTER,
    SUBENTRY_HOMEKIT,
)
from custom_components.unifi_access_intercom.day_detail import scene_file
from custom_components.unifi_access_intercom.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_access_intercom.entity import serial_number
from custom_components.unifi_access_intercom.hap import accessory as module
from custom_components.unifi_access_intercom.hap.accessory import IntercomDoorbell
from custom_components.unifi_access_intercom.hap.ffmpeg import Sources
from custom_components.unifi_access_intercom.hap.server import DoorbellServer
from custom_components.unifi_access_intercom.homekit import (
    HomeKitDoorbells,
    homekit_firmware,
    persist_file,
)
from custom_components.unifi_access_intercom.protect import (
    ProtectClient,
    ProtectError,
)
from custom_components.unifi_access_intercom.rings import (
    RingEvent,
    RingEventType,
    ring_signal,
)

from .conftest import (
    CALL_TARGET_IDS,
    DOOR_ID,
    HOST,
    INTERCOM_ID,
    RTSPS_URL,
    USER_INPUT,
    StreamList,
)
from .test_access import log_frame
from .test_hap import FAKE, calls, until

pytestmark = pytest.mark.usefixtures("socket_enabled")

SUBENTRY_ID = "subentry0000000000000001"
SESSION_IDS: dict[str, Any] = {"session-1": "session-1", "unknown": "unknown", "s": "s"}
PROTECT_KEY = "protect-key-0000"
CAMERA_ID = "camera0000000000000001"
INTERCOM_MAC = "intercom0000000000000ccf2"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    """Keep the doorbells' state files in the test's own folder."""
    hass.config.config_dir = str(tmp_path / "config")


@pytest.fixture(autouse=True)
def fake_ffmpeg_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "ffmpeg.log"
    monkeypatch.setenv("PATH", f"{FAKE}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_FFMPEG_LOG", str(log))
    return log


@pytest.fixture(autouse=True)
def local_network() -> Generator[MagicMock]:
    """Serve on localhost; advertise through a stand-in zeroconf."""
    zc = MagicMock()

    async def register(*_: Any, **__: Any) -> asyncio.Future[None]:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    zc.async_register_service = register
    zc.async_unregister_service = register
    zc.async_update_service = register
    zc.async_close = AsyncMock()
    with (
        patch(
            "custom_components.unifi_access_intercom.homekit.network.async_get_source_ip",
            new=AsyncMock(return_value="127.0.0.1"),
        ),
        patch(
            "custom_components.unifi_access_intercom.homekit.zeroconf.async_get_async_instance",
            new=AsyncMock(return_value=zc),
        ),
    ):
        yield zc


def homekit_entry(
    *,
    port: int,
    lock: bool = True,
    shows: dict[str, bool] | None = None,
    options: dict[str, Any] | None = None,
    protect: bool = False,
    camera: bool = True,
) -> MockConfigEntry:
    data: dict[str, Any] = dict(USER_INPUT)
    if camera:
        data[CONF_RTSPS_URL] = RTSPS_URL
    if protect:
        data[CONF_PROTECT_API_KEY] = PROTECT_KEY
    return MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=HOST,
        data=data,
        options=options or {},
        subentries_data=[
            ConfigSubentryDataWithId(
                subentry_id=SUBENTRY_ID,
                subentry_type=SUBENTRY_HOMEKIT,
                title="Familie",
                unique_id=CALL_TARGET_IDS[0],
                data={
                    CONF_CALL_TARGET: CALL_TARGET_IDS[0],
                    CONF_HOMEKIT_LOCK: lock,
                    **(shows or {}),
                    CONF_HOMEKIT_PORT: port,
                },
            )
        ],
    )


@pytest.fixture
def named_targets(mock_client: MagicMock) -> MagicMock:
    mock_client.get_call_target_names = AsyncMock(
        return_value={CALL_TARGET_IDS[0]: "Familie", CALL_TARGET_IDS[1]: "Büro"}
    )
    mock_client.unlock_door = AsyncMock()
    return mock_client


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> HomeKitDoorbells:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    homekit: HomeKitDoorbells | None = entry.runtime_data.homekit
    assert homekit is not None
    return homekit


@pytest.fixture
async def paired(
    hass: HomeAssistant, named_targets: MagicMock, mock_stream: StreamList
) -> AsyncGenerator[tuple[HomeKitDoorbells, HAPClient, dict[str, int]]]:
    """A running doorbell, paired with a connected test controller."""
    port = free_port()
    homekit = await setup(hass, homekit_entry(port=port))
    doorbell = homekit.doorbells[SUBENTRY_ID]
    identity = ClientIdentity.generate()
    doorbell.server.driver.pair(
        identity.uuid.encode(), identity.public_key_bytes, b"\x01"
    )
    client = HAPClient(identity)
    await client.connect("127.0.0.1", port)
    body = json.loads((await client.get_accessories()).body)
    iids: dict[str, int] = {}
    for service in body["accessories"][0]["services"]:
        for char in service["characteristics"]:
            iids.setdefault(f"{service['type']}/{char['type']}", char["iid"])
    yield homekit, client, iids
    await client.close()


def _timeline(accessory: IntercomDoorbell) -> list[str]:
    """What the newest Ring's timeline holds, without the seconds."""
    events = accessory.timeline.as_diagnostics()[-1]["events"]
    assert isinstance(events, list)
    return [event.split(" s ", 1)[1] for event in events]


BELL = "121/73"
LOCK_CURRENT = "45/1D"
LOCK_TARGET = "45/1E"
MOTION = "85/22"


async def test_setup_code_shown_until_paired(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    hass_client_no_auth: Any,
) -> None:
    homekit = await setup(hass, homekit_entry(port=free_port()))
    server = homekit.doorbells[SUBENTRY_ID].server
    assert not server.paired
    shown = persistent_notification._async_get_or_create_notifications(hass)
    notice = shown[f"{DOMAIN}_homekit_{SUBENTRY_ID}"]
    assert server.pincode in notice["message"]
    url = notice["message"].split("](")[1].rstrip(")")
    client = await hass_client_no_auth()
    resp = await client.get(url)
    assert resp.status == 200
    assert (await resp.read()).startswith(b"<?xml")
    for wrong in ("?wrong", "?%C3%BC", "?\u00fc", ""):
        resp = await client.get(url.split("?")[0] + wrong)
        assert resp.status == 403
    identity = ClientIdentity.generate()
    server.driver.pair(identity.uuid.encode(), identity.public_key_bytes, b"\x01")
    await hass.async_block_till_done()
    assert f"{DOMAIN}_homekit_{SUBENTRY_ID}" not in shown
    resp = await client.get(url)
    assert resp.status == 403
    server.driver.unpair(UUID(identity.uuid))
    await hass.async_block_till_done()
    assert f"{DOMAIN}_homekit_{SUBENTRY_ID}" in shown


async def test_start_reads_no_file_on_the_event_loop(
    hass: HomeAssistant,
    named_targets: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    opened: list[str] = []
    real_open = builtins.open

    def watched(file: Any, *args: Any, **kwargs: Any) -> Any:
        if threading.get_ident() == loop_thread:
            opened.append(str(file))
        return real_open(file, *args, **kwargs)

    get_loader.cache_clear()
    monkeypatch.setattr(builtins, "open", watched)
    homekit = await setup(hass, homekit_entry(port=free_port()))
    assert SUBENTRY_ID in homekit.doorbells
    assert [path for path in opened if "pyhap" in path or DOMAIN in path] == []


async def test_hub_that_connects_during_the_start_is_shown(
    hass: HomeAssistant,
    named_targets: MagicMock,
    entity_registry: er.EntityRegistry,
) -> None:
    """Hubs are back within the second it takes to advertise the doorbell."""
    start = DoorbellServer.async_start

    async def start_with_hub(server: DoorbellServer) -> None:
        await start(server)
        await server.accessory.client_verified(("192.0.2.9", 5000), uuid4())

    with patch.object(DoorbellServer, "async_start", start_with_hub):
        homekit = await setup(hass, homekit_entry(port=free_port()))
    sensor = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"homekit_{SUBENTRY_ID}_last_connected"
    )
    assert sensor is not None
    state = hass.states.get(sensor)
    assert state is not None
    assert state.state != STATE_UNKNOWN
    assert homekit.doorbells[SUBENTRY_ID].last_controller == "192.0.2.9"


async def test_doorbell_device_is_never_stale(
    hass: HomeAssistant,
    named_targets: MagicMock,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The controller does not list it, so nothing it says can remove it."""
    homekit = await setup(hass, homekit_entry(port=free_port()))
    entry = homekit.coordinator.config_entry
    identifier = (DOMAIN, f"homekit_{SUBENTRY_ID}")
    intercom = device_registry.async_get_device_by_identifier(
        (DOMAIN, INTERCOM_ID), entry.entry_id
    )
    device = device_registry.async_get_device_by_identifier(identifier, entry.entry_id)
    assert intercom is not None
    assert device is not None
    assert device.via_device_id == intercom.id
    for _ in range(2):
        await homekit.coordinator.async_refresh()
        await hass.async_block_till_done()
        freezer.tick(STALE_AFTER)
    await homekit.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert device_registry.async_get_device_by_identifier(identifier, entry.entry_id)


async def test_ring_reaches_only_its_call_target(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
) -> None:
    homekit, client, iids = paired
    entry = homekit.entry
    await client.subscribe(1, iids[BELL])
    await client.subscribe(1, iids[MOTION])
    for target, rang in ((CALL_TARGET_IDS[1], False), (CALL_TARGET_IDS[0], True)):
        async_dispatcher_send(
            hass,
            ring_signal(entry),
            RingEvent(RingEventType.RING, None, f"req-{target}", target, None, None),
        )
        await hass.async_block_till_done()
        assert (
            homekit.doorbells[SUBENTRY_ID].server.accessory.status.rings == 1
        ) is rang
    events = []
    while True:
        try:
            events.append(await client.next_event(timeout=1))
        except TimeoutError:
            break
    assert (1, iids[BELL], 0) in [e[:3] for e in events]
    assert (1, iids[MOTION], True) in [e[:3] for e in events]
    # Outcomes ring nothing.
    async_dispatcher_send(
        hass,
        ring_signal(entry),
        RingEvent(RingEventType.MISSED, None, "x", CALL_TARGET_IDS[0], None, None),
    )
    await hass.async_block_till_done()
    assert homekit.doorbells[SUBENTRY_ID].server.accessory.status.rings == 1


async def test_ring_without_listener_is_delivered_late(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
) -> None:
    homekit, client, iids = paired
    accessory = homekit.doorbells[SUBENTRY_ID].server.accessory
    accessory.ring()
    accessory.ring()  # a second Ring restarts the wait
    await asyncio.sleep(0.3)
    await client.subscribe(1, iids[BELL])
    event = await client.next_event(timeout=3)
    assert event[:3] == (1, iids[BELL], 0)
    assert accessory.status.rings_redelivered == 1
    assert "Ring sent late to: controller 1" in _timeline(accessory)


async def test_a_ring_has_a_timeline_without_addresses(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
) -> None:
    homekit, client, iids = paired
    accessory = homekit.doorbells[SUBENTRY_ID].server.accessory
    await client.subscribe(1, iids[BELL])
    accessory.pulse_motion("person")
    accessory.ring()
    assert _timeline(accessory) == [
        "Connected: controller 1",
        "Motion on (person)",
        "Ring, sent to: controller 1",
    ]
    accessory._mute.set_value(True)
    accessory.ring()
    assert _timeline(accessory)[-1] == "Ring, sent to: silenced"
    shown: Any = homekit.as_diagnostics()["doorbells"]
    assert len(shown[0]["ring_timelines"]) == 2
    assert "127.0.0.1" not in json.dumps(shown[0]["ring_timelines"])


async def test_ring_nobody_hears_is_counted(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "RING_REDELIVER_S", 0.3)
    homekit, _, _ = paired
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    acc.ring()
    await asyncio.sleep(0.6)
    assert acc.status.rings_undelivered == 1
    assert "Ring, sent to: nobody" in _timeline(acc)


async def test_lock_tile_unlocks_the_door(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
    named_targets: MagicMock,
) -> None:
    homekit, client, iids = paired
    frame = await client.read_characteristic(1, iids[LOCK_CURRENT])
    assert json.loads(frame.body)["characteristics"][0]["value"] == 1
    await client.write_characteristic(1, iids[LOCK_TARGET], 0)
    await hass.async_block_till_done()
    named_targets.unlock_door.assert_awaited_once_with(
        DOOR_ID, actor_id="home_assistant_homekit", actor_name="HomeKit"
    )
    # Locking is the Door's job: the tile just shows the relay state again.
    await client.write_characteristic(1, iids[LOCK_TARGET], 1)
    await hass.async_block_till_done()
    assert named_targets.unlock_door.await_count == 1
    named_targets.unlock_door.side_effect = UnifiAccessError("offline")
    frame = await client.write_characteristic(1, iids[LOCK_TARGET], 0)
    await asyncio.sleep(0.05)
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert acc._lock_target is not None
    assert acc._lock_current is not None
    assert acc._lock_target.value == acc._lock_current.value


async def test_door_follows_the_topology_and_counts_as_motion(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
    mock_stream: StreamList,
) -> None:
    homekit, _, _ = paired
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    coordinator = homekit.coordinator
    coordinator.async_set_updated_data(
        coordinator.data.with_door_state(DOOR_ID, is_locked=False, is_open=False)
    )
    await hass.async_block_till_done()
    assert acc._lock_current is not None
    assert acc._lock_current.value == 1  # it may be over in some seconds
    assert not acc.status.motion_sources
    coordinator.async_set_updated_data(
        coordinator.data.with_door_state(DOOR_ID, is_locked=True, is_open=True)
    )
    await hass.async_block_till_done()
    assert acc._lock_current.value == 1
    assert acc.status.motion_sources == {"door"}
    acc.set_motion("door", False)
    mock_stream[0].push(log_frame("NFC", "user"))
    await hass.async_block_till_done()
    assert acc.status.motion_sources == {"door"}
    acc.set_motion("door", False)
    mock_stream[0].push(log_frame("NFC", "user", door="door-elsewhere"))
    await hass.async_block_till_done()
    assert not acc.status.motion_sources


def door_state(homekit: HomeKitDoorbells, *, locked: bool, opened: bool) -> None:
    coordinator = homekit.coordinator
    coordinator.async_set_updated_data(
        coordinator.data.with_door_state(DOOR_ID, is_locked=locked, is_open=opened)
    )


async def test_a_release_from_elsewhere_shows_only_if_it_lasts(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "LASTING_S", 0.2)
    homekit, client, iids = paired
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert acc._lock_current is not None

    def shown() -> int:
        assert acc._lock_current is not None
        return int(acc._lock_current.value)

    door_state(homekit, locked=False, opened=False)
    door_state(homekit, locked=True, opened=False)
    await asyncio.sleep(0.3)
    assert shown() == 1
    door_state(homekit, locked=False, opened=False)
    await asyncio.sleep(0.3)
    assert shown() == 0
    door_state(homekit, locked=True, opened=False)
    assert shown() == 1
    # Who opens it in Apple Home sees it at once, even if it was just released.
    door_state(homekit, locked=False, opened=False)
    assert shown() == 1
    await client.write_characteristic(1, iids[LOCK_TARGET], 0)
    assert shown() == 0
    door_state(homekit, locked=True, opened=False)
    assert shown() == 1
    await client.write_characteristic(1, iids[LOCK_TARGET], 0)
    door_state(homekit, locked=False, opened=False)
    assert shown() == 0


def lock_rule(kind: LockRuleType) -> LockRule:
    return LockRule(kind, None, None)


async def test_second_lock_keeps_the_door_unlocked(
    hass: HomeAssistant, named_targets: MagicMock
) -> None:
    hass.config.language = "de"
    named_targets.set_lock_rule = AsyncMock()
    schedule = lock_rule(LockRuleType.RESET)
    named_targets.get_lock_rule = AsyncMock(return_value=schedule)
    entry = homekit_entry(port=free_port(), shows={CONF_HOMEKIT_HOLD: True})
    homekit = await setup(hass, entry)
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert acc._hold_target is not None
    assert acc._hold_target.service is not None
    name = acc._hold_target.service.get_characteristic("Name")
    assert name.value == "Tür offen halten"

    def shown() -> tuple[int, int]:
        assert acc._hold_current is not None
        assert acc._hold_target is not None
        return acc._hold_current.value, acc._hold_target.value

    assert shown() == (1, 1)
    # Already so: a rule that keeps the Door locked is not ended.
    await acc._set_hold(1)
    named_targets.set_lock_rule.assert_not_awaited()

    named_targets.get_lock_rule.return_value = lock_rule(LockRuleType.KEEP_UNLOCK)
    await acc._set_hold(0)
    named_targets.set_lock_rule.assert_awaited_once_with(
        DOOR_ID, LockRuleType.KEEP_UNLOCK, interval=None
    )
    assert shown() == (0, 0)
    door_state(homekit, locked=False, opened=False)
    assert acc._lock_current is not None
    assert acc._lock_current.value == 0  # at once, as it is known to last

    named_targets.set_lock_rule.side_effect = UnifiAccessError("offline")
    acc._hold_target.value = 1
    with pytest.raises(UnifiAccessError):
        await acc._set_hold(1)
    await asyncio.sleep(0)
    assert shown() == (0, 0)

    named_targets.set_lock_rule.side_effect = None
    named_targets.get_lock_rule.return_value = schedule
    await acc._set_hold(1)
    assert named_targets.set_lock_rule.await_args.args[1] is LockRuleType.RESET
    assert shown() == (1, 1)

    homekit.coordinator.async_set_updated_data(Topology((), (), (), (), ()))
    with pytest.raises(RuntimeError):
        await acc._set_hold(0)


async def test_door_contact_follows_the_door(
    hass: HomeAssistant, named_targets: MagicMock
) -> None:
    entry = homekit_entry(port=free_port(), shows={CONF_HOMEKIT_CONTACT: True})
    homekit = await setup(hass, entry)
    contact = homekit.doorbells[SUBENTRY_ID].server.accessory._contact
    assert contact is not None
    for opened in (True, False):
        door_state(homekit, locked=True, opened=opened)
        assert contact.value == int(opened)


async def test_a_silenced_doorbell_records_but_does_not_ring(
    hass: HomeAssistant, named_targets: MagicMock
) -> None:
    entry = homekit_entry(port=free_port())
    homekit = await setup(hass, entry)
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    bell = MagicMock()
    with patch.object(acc, "_bell", bell):
        await acc._mute.delegate.on_set(True, MagicMock())
        acc._mute.set_value(True)
        acc.ring()
        assert acc.status.motion_sources == {"ring"}
        bell.set_value.assert_not_called()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    homekit = entry.runtime_data.homekit
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert acc._mute.value is True
    assert homekit.as_diagnostics()["doorbells"][0]["silenced"] is True
    await acc._mute.delegate.on_set(False, MagicMock())
    acc._mute.set_value(False)
    with (
        patch.object(acc, "_bell", bell),
        patch.object(acc, "_bell_listeners", return_value={MagicMock()}),
    ):
        acc.ring()
    bell.set_value.assert_called_once_with(0)


async def test_night_vision_in_apple_home_turns_the_night_picture_off(
    hass: HomeAssistant, named_targets: MagicMock
) -> None:
    entry = homekit_entry(port=free_port(), options={CONF_NIGHT_PICTURE: True})
    homekit = await setup(hass, entry)
    write = AsyncMock()

    def setting(doorbells: HomeKitDoorbells) -> Any:
        char = doorbells.doorbells[SUBENTRY_ID].server.accessory._night_vision
        assert char is not None
        return char

    char = setting(homekit)
    assert await char.delegate.on_get(MagicMock(characteristic=char)) is True
    with night_time():
        assert homekit._night_now()
        await char.delegate.on_set(False, write)
        assert char.value is False
        assert not homekit._night_now()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()
    # It stays off after a restart, and what was learned is still there.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    homekit = entry.runtime_data.homekit
    char = setting(homekit)
    assert char.value is False
    assert homekit.day_detail is not None
    with night_time():
        assert not homekit._night_now()
        await char.delegate.on_set(True, write)
        assert homekit._night_now()


async def test_status_light_in_apple_home_is_the_one_in_protect(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    def protect_says(*, on: bool, status: int = 200) -> None:
        aioclient_mock.clear_requests()
        camera = {"id": CAMERA_ID, "mac": INTERCOM_MAC}
        aioclient_mock.get(
            f"{PROTECT}/cameras", json=[{**camera, "ledSettings": {"isEnabled": on}}]
        )
        aioclient_mock.get(f"{PROTECT}/cameras/{CAMERA_ID}/rtsps-stream", json={})
        aioclient_mock.patch(f"{PROTECT}/cameras/{CAMERA_ID}", status=status, json={})

    protect_says(on=False)
    with patch(
        "custom_components.unifi_access_intercom.homekit.serial_number",
        return_value=INTERCOM_MAC,
    ):
        homekit = await setup(hass, homekit_entry(port=free_port(), protect=True))
        char = homekit.doorbells[SUBENTRY_ID].server.accessory._status_light
        assert char is not None
        assert char.value is False
        write = MagicMock()
        read = MagicMock(characteristic=char)

        await char.delegate.on_set(True, write)
        assert aioclient_mock.mock_calls[-1][0] == "PATCH"
        assert aioclient_mock.mock_calls[-1][2] == {"ledSettings": {"isEnabled": True}}
        assert char.value is True

        # Refused: the Home app shows what it was.
        protect_says(on=True, status=500)
        with pytest.raises(ProtectError):
            await char.delegate.on_set(False, write)
        await asyncio.sleep(0)
        assert char.value is True

        # Changed in UniFi: the next look brings it, and asks only once.
        protect_says(on=False)
        await char.delegate.on_get(read)
        await char.delegate.on_get(read)
        await until(lambda: char.value is False)
        assert char.value is False
        assert len(aioclient_mock.mock_calls) == 1

        # Protect does not answer: the last known value stays.
        homekit._status_light_at = float("-inf")
        aioclient_mock.clear_requests()
        aioclient_mock.get(f"{PROTECT}/cameras", status=500)
        await char.delegate.on_get(read)
        await until(lambda: len(aioclient_mock.mock_calls) == 1)
        assert char.value is False


async def test_no_status_light_without_the_api_key(
    hass: HomeAssistant, named_targets: MagicMock, mock_stream: StreamList
) -> None:
    homekit = await setup(hass, homekit_entry(port=free_port()))
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert acc._status_light is None
    acc.set_status_light(False)


async def test_live_view_snapshot_and_talkback(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    aioclient_mock: AiohttpClientMocker,
    fake_ffmpeg_path: Path,
) -> None:
    base = f"https://{HOST}/proxy/protect/integration/v1"
    aioclient_mock.get(
        f"{base}/cameras",
        json=[
            {"id": "other", "mac": "AA:BB"},
            {
                "id": CAMERA_ID,
                "mac": INTERCOM_MAC,
                "featureFlags": {"supportFullHdSnapshot": True},
            },
        ],
    )
    aioclient_mock.get(
        f"{base}/cameras/{CAMERA_ID}/rtsps-stream",
        json={
            "high": RTSPS_URL,
            "medium": "rtsps://192.0.2.1:7441/medium?enableSrtp",
            "low": "rtsps://192.0.2.1:7441/low",
            "package": None,
        },
    )
    aioclient_mock.get(
        f"{base}/cameras/{CAMERA_ID}/snapshot?highQuality=true",
        content=b"\xff\xd8from protect",
    )
    aioclient_mock.post(
        f"{base}/cameras/{CAMERA_ID}/talkback-session",
        json={"url": "rtp://127.0.0.1:8181", "codec": "opus", "samplingRate": 48000},
    )
    with patch(
        "custom_components.unifi_access_intercom.homekit.serial_number",
        return_value=INTERCOM_MAC,
    ):
        homekit = await setup(
            hass,
            homekit_entry(port=free_port(), protect=True, options={CONF_AUDIO_GAIN: 6}),
        )
    assert homekit.as_diagnostics()["protect_camera_found"]
    assert homekit.protect.sources.medium == "rtsps://192.0.2.1:7441/medium"
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    config = {
        "address": "127.0.0.1",
        "v_port": 50000,
        "a_port": 50002,
        "v_srtp_key": "vkey",
        "a_srtp_key": "akey",
        "width": 640,
        "height": 360,
        "fps": 30,
        "a_packet_time": 20,
    }
    session: dict[str, Any] = {"id": SESSION_IDS["session-1"]}
    acc.sessions[SESSION_IDS["session-1"]] = session
    assert await acc.start_stream(session, config)
    await until(lambda: len(_live_calls(fake_ffmpeg_path)) == 1)
    # Bigger: restart on the medium channel.
    assert await acc.reconfigure_stream(
        session, {**config, "width": 1280, "height": 720}
    )
    await until(lambda: len(_live_calls(fake_ffmpeg_path)) == 2)
    acc.talkback_audio_received(SESSION_IDS["session-1"], b"opus")
    await asyncio.sleep(0.05)
    acc.talkback_audio_received(SESSION_IDS["session-1"], b"opus")
    acc.talkback_audio_received(SESSION_IDS["unknown"], b"opus")
    await acc.stop_stream(session)
    assert acc.status.live.talkback_packets == 1
    await acc.stop_stream({"id": "gone"})
    live = _live_calls(fake_ffmpeg_path)
    assert "rtsps://192.0.2.1:7441/low" in live[0]
    assert "rtsps://192.0.2.1:7441/medium" in live[1]
    assert "volume=6dB,alimiter=limit=0.9:level=false" in live[0]
    image = await acc.async_get_snapshot({"image-width": 640, "image-height": 480})
    assert image.startswith(b"\xff\xd8")
    # Made from Protect's picture.
    assert "mpegts" not in _picture_calls(fake_ffmpeg_path)[-1]
    acc.recorder.prebuffer.start()
    for _ in range(100):
        if acc.recorder.prebuffer.last_keyframe():
            break
        await asyncio.sleep(0.05)
    image = await acc.async_get_snapshot({"image-width": 640, "image-height": 360})
    assert "mpegts" in _picture_calls(fake_ffmpeg_path)[-1]
    assert image.startswith(b"\xff\xd8")
    diagnostics = await async_get_config_entry_diagnostics(hass, homekit.entry)
    homekit_diag = diagnostics["homekit"]
    assert homekit_diag["channels"] == {"high": True, "medium": True, "low": True}
    assert homekit_diag["protect_camera_found"]
    doorbell = homekit_diag["doorbells"][0]
    assert (doorbell["live_sessions"], doorbell["earlier_live"]) == (1, [])
    assert homekit_diag["camera_pictures"] == {
        "made": 2,
        "failed": 0,
        "quick": 0,
        "sources": {"protect": 1, "buffer": 1},
        "rings": 0,
        "protect_s": homekit_diag["camera_pictures"]["protect_s"],
        "protect_error": None,
        "plain_previews": homekit_diag["camera_pictures"]["plain_previews"],
        "night_previews": homekit_diag["camera_pictures"]["night_previews"],
    }
    assert homekit_diag["video_buffer"]["running"]
    assert homekit_diag["video_buffer"]["bytes"] > 0
    assert homekit_diag["motion_stream"] == {"running": False}
    await acc.recorder.prebuffer.stop()
    assert PROTECT_KEY not in json.dumps(diagnostics)


async def test_live_view_failure_is_logged(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "rtp")
    homekit = await setup(hass, homekit_entry(port=free_port()))
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    session: dict[str, Any] = {"id": "s", "stream_idx": 0}
    acc.sessions[SESSION_IDS["s"]] = session
    await acc.start_stream(
        session,
        {
            "address": "127.0.0.1",
            "v_port": 1,
            "a_port": 2,
            "v_srtp_key": "k",
            "a_srtp_key": "k",
        },
    )
    acc.talkback_audio_received(SESSION_IDS["s"], b"x")
    await asyncio.sleep(0.5)
    assert "Live view ffmpeg ended" in caplog.text


def _calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def _picture_calls(log: Path) -> list[list[str]]:
    """The still pictures; the video buffer starts whenever it gets to it."""
    return [args for args in _calls(log) if "mjpeg" in args]


PROTECT = f"https://{HOST}/proxy/protect/integration/v1"


async def later(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    freezer.tick(seconds)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_protect_is_asked_again_until_it_answers(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    aioclient_mock: AiohttpClientMocker,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A console that updates answers 401 for a while."""
    aioclient_mock.get(f"{PROTECT}/cameras", status=401)
    entry = homekit_entry(
        port=free_port(), protect=True, options={CONF_MOTION_DETECTION: True}
    )
    homekit = await setup(hass, entry)
    assert homekit.as_diagnostics()["protect_error"] == "ProtectAuthError"
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert acc.hooks.open_talkback is not None
    for hook in (acc.hooks.open_talkback, homekit.protect.snapshot):
        assert hook is not None
        with pytest.raises(ProtectError, match="not answered yet"):
            await hook()
    issue_id = f"protect_key_{entry.entry_id}"
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    await later(hass, freezer, 31)
    await later(hass, freezer, 61)
    assert issue_registry.async_get_issue(DOMAIN, issue_id)
    assert caplog.text.count("Protect API: HTTP 401") == 1
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{PROTECT}/cameras",
        json=["junk", {"id": CAMERA_ID, "mac": acc_mac(homekit)}],
    )
    aioclient_mock.get(
        f"{PROTECT}/cameras/{CAMERA_ID}/rtsps-stream",
        json={"low": "rtsps://192.0.2.1:7441/low", "medium": "http://no"},
    )
    await later(hass, freezer, 121)
    assert homekit.as_diagnostics()["protect_error"] is None
    assert homekit.as_diagnostics()["protect_camera_found"]
    assert acc.sources.low == "rtsps://192.0.2.1:7441/low"
    assert homekit._motion_source() == acc.sources.low
    assert homekit.motion is not None
    assert homekit.motion.running
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


def acc_mac(homekit: HomeKitDoorbells) -> str:
    assert homekit.intercom is not None
    return serial_number(homekit.intercom) or homekit.intercom.id


async def test_diagnostics_hide_addresses_and_ids(
    hass: HomeAssistant,
    named_targets: MagicMock,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Errors quote the address they could not reach; people post this file."""
    error = f"Cannot connect to host {HOST}:443 ssl:default"
    aioclient_mock.get(f"{PROTECT}/cameras", exc=aiohttp.ClientError(error))
    entry = homekit_entry(port=free_port(), protect=True)
    entry.add_to_hass(hass)
    mac = "aabbccddeeff"
    key = DiscoveryKey(domain="dhcp", key=mac, version=1)
    hass.config_entries.async_update_entry(
        entry, unique_id=mac, discovery_keys=MappingProxyType({"dhcp": (key,)})
    )
    homekit = await setup(hass, entry)
    # The log at home still says what could not be reached.
    assert error in caplog.text
    assert homekit.as_diagnostics()["protect_error"] == "ProtectError"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert any("Protect API failed" in line for line in diagnostics["journal"])
    dumped = json.dumps(diagnostics, default=str)
    for secret in (HOST, PROTECT_KEY, mac, CALL_TARGET_IDS[0], "Familie"):
        assert secret not in dumped, secret


async def test_slow_protect_does_not_hold_up_the_start(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang(*_: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(protect_camera, "START_S", 0.05)
    monkeypatch.setattr(ProtectClient, "find_camera", hang)
    homekit = await setup(hass, homekit_entry(port=free_port(), protect=True))
    assert homekit.as_diagnostics()["protect_error"] == "ProtectError"
    assert SUBENTRY_ID in homekit.doorbells


@pytest.mark.parametrize(
    "answer",
    [
        {"exc": TimeoutError()},
        {"status": 500},
        {"text": "<html>"},
        {"json": {"error": "x"}},
    ],
)
async def test_protect_client_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, answer: dict[str, Any]
) -> None:
    client = ProtectClient(async_get_clientsession(hass), HOST, PROTECT_KEY)
    aioclient_mock.post(f"{PROTECT}/cameras/c/talkback-session", **answer)
    with pytest.raises(ProtectError):
        await client.talkback("c")
    aioclient_mock.get(f"{PROTECT}/cameras/c/snapshot?highQuality=true", **answer)
    with pytest.raises(ProtectError):
        await client.snapshot("c", full_hd=True)


@pytest.mark.parametrize("flags", [{}, {"supportFullHdSnapshot": False}, None])
async def test_protect_camera_with_small_snapshots_only(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    aioclient_mock: AiohttpClientMocker,
    flags: dict[str, bool] | None,
) -> None:
    camera = {"id": CAMERA_ID, "mac": INTERCOM_MAC, "featureFlags": flags}
    aioclient_mock.get(f"{PROTECT}/cameras", json=[camera])
    aioclient_mock.get(f"{PROTECT}/cameras/{CAMERA_ID}/rtsps-stream", json={})
    snapshot = f"{PROTECT}/cameras/{CAMERA_ID}/snapshot"
    aioclient_mock.get(f"{snapshot}?highQuality=true", status=400)
    aioclient_mock.get(f"{snapshot}?highQuality=false", content=b"\xff\xd8small")
    with patch(
        "custom_components.unifi_access_intercom.homekit.serial_number",
        return_value=INTERCOM_MAC,
    ):
        homekit = await setup(hass, homekit_entry(port=free_port(), protect=True))
    assert not homekit.as_diagnostics()["protect_full_hd_snapshot"]
    # It is not asked for what it refuses.
    with pytest.raises(ProtectError, match="only small"):
        await homekit.protect.snapshot()
    assert await homekit.protect.small_snapshot() == b"\xff\xd8small"


async def test_protect_without_the_intercom(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    aioclient_mock.get(f"{PROTECT}/cameras", json=[])
    homekit = await setup(hass, homekit_entry(port=free_port(), protect=True))
    assert homekit.as_diagnostics()["protect_error"] == "intercom_not_found"
    assert not homekit.as_diagnostics()["protect_camera_found"]


async def test_lost_stream_raises_one_issue(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    issue_registry: ir.IssueRegistry,
) -> None:
    entry = homekit_entry(port=free_port())
    homekit = await setup(hass, entry)
    issue_id = f"stream_lost_{entry.entry_id}"
    homekit._handle_outage("buffer", "no data for 15 s")
    homekit._handle_outage("motion", "no data for 15 s")
    homekit._handle_outage("buffer", None)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"reason": "no data for 15 s"}
    homekit._handle_outage("motion", None)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_motion_detection_drives_sensor_and_doorbell(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    entity_registry: er.EntityRegistry,
) -> None:
    homekit = await setup(
        hass,
        homekit_entry(
            port=free_port(), lock=False, options={CONF_MOTION_DETECTION: True}
        ),
    )
    assert homekit.motion is not None
    entity_id = entity_registry.async_get_entity_id(
        "binary_sensor", DOMAIN, "intercom0000000000000ccf2_motion"
    )
    assert entity_id is not None
    homekit._handle_motion(True)
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "on"
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert "detector" in acc.status.motion_sources
    assert acc._lock_current is None
    # Without a lock, Door changes touch no tile.
    acc.set_door_locked(False)
    await hass.config_entries.async_unload(homekit.entry.entry_id)
    await hass.async_block_till_done()


async def test_motion_detection_without_doorbells(
    hass: HomeAssistant, named_targets: MagicMock, mock_stream: StreamList
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=HOST,
        data={**USER_INPUT, CONF_RTSPS_URL: RTSPS_URL},
        options={CONF_MOTION_DETECTION: True},
    )
    homekit = await setup(hass, entry)
    assert homekit.motion is not None
    assert not homekit.doorbells


async def test_no_camera_raises_an_issue(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    issue_registry: ir.IssueRegistry,
) -> None:
    entry = homekit_entry(port=free_port(), camera=False)
    homekit = await setup(hass, entry)
    assert not homekit.doorbells
    assert issue_registry.async_get_issue(DOMAIN, f"homekit_no_camera_{entry.entry_id}")


async def test_port_in_use_is_tried_again(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    issue_id = f"homekit_port_{SUBENTRY_ID}"
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        homekit = await setup(hass, homekit_entry(port=busy.getsockname()[1]))
        assert not homekit.doorbells
        assert issue_registry.async_get_issue(DOMAIN, issue_id)
        await later(hass, freezer, 31)
        assert not homekit.doorbells
    assert caplog.text.count("could not listen") == 1
    await later(hass, freezer, 61)
    assert SUBENTRY_ID in homekit.doorbells
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_unload_stops_waiting_for_the_port(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        homekit = await setup(hass, homekit_entry(port=busy.getsockname()[1]))
        assert await hass.config_entries.async_unload(homekit.entry.entry_id)
    assert not issue_registry.async_get_issue(DOMAIN, f"homekit_port_{SUBENTRY_ID}")
    await later(hass, freezer, 3600)
    assert not homekit.doorbells
    # A late failure starts no new wait either.
    homekit._retry("port", 0, AsyncMock())
    assert not homekit._retries


async def test_doorbell_that_fails_to_stop_is_logged(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    homekit = await setup(hass, homekit_entry(port=free_port()))
    server = homekit.doorbells[SUBENTRY_ID].server
    stop = server.async_stop
    monkeypatch.setattr(server, "async_stop", AsyncMock(side_effect=OSError("x")))
    await homekit.async_stop()
    assert "did not stop cleanly" in caplog.text
    await stop()


async def test_state_files_removed_with_doorbell_and_entry(
    hass: HomeAssistant, named_targets: MagicMock, mock_stream: StreamList
) -> None:
    entry = homekit_entry(port=free_port())
    await setup(hass, entry)
    state = Path(persist_file(hass, entry.entry_id, SUBENTRY_ID))
    assert state.exists()
    orphan = Path(persist_file(hass, entry.entry_id, "gone"))
    orphan.write_text("{}")
    assert hass.config_entries.async_remove_subentry(entry, SUBENTRY_ID)
    await hass.async_block_till_done()
    assert not orphan.exists()
    assert not state.exists()
    assert not entry.runtime_data.homekit.doorbells
    Path(persist_file(hass, entry.entry_id, "again")).write_text("{}")
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not list(Path(hass.config.path(".storage")).glob("*.homekit.*"))


async def test_last_connected_sensor(
    hass: HomeAssistant,
    paired: tuple[HomeKitDoorbells, HAPClient, dict[str, int]],
    entity_registry: er.EntityRegistry,
) -> None:
    entity_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"homekit_{SUBENTRY_ID}_last_connected"
    )
    assert entity_id is not None
    await hass.async_block_till_done()
    homekit, _, _ = paired
    homekit._handle_controller("other", "127.0.0.1")
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state not in ("unknown", "unavailable")


def test_homekit_firmware() -> None:
    assert homekit_firmware("v1.2.3.45") == "1.2.3"
    assert homekit_firmware("4.3") == "4.3.0"
    assert homekit_firmware(None) is None
    assert homekit_firmware("beta") is None


LIVE_CONFIG: dict[str, Any] = {
    "address": "127.0.0.1",
    "v_port": 50000,
    "a_port": 50002,
    "v_srtp_key": "vkey",
    "a_srtp_key": "akey",
    "height": 1600,
}


def night_time(elevation: float = -20) -> Any:
    return patch(
        "custom_components.unifi_access_intercom.homekit.elevation",
        return_value=elevation,
    )


def _live_calls(log: Path) -> list[list[str]]:
    return [c for c in calls(log) if "rtp" in c]


async def test_night_picture_filters_one_live_view_in_the_dark(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    fake_ffmpeg_path: Path,
) -> None:
    homekit = await setup(
        hass, homekit_entry(port=free_port(), options={CONF_NIGHT_PICTURE: True})
    )
    assert homekit.encoder is not None
    assert homekit.pictures is not None
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    homekit.protect.sources = Sources(RTSPS_URL, "medium.mp4", "low.mp4")
    first: dict[str, Any] = {"id": "first"}
    second: dict[str, Any] = {"id": "second"}

    async def newest(number: int) -> list[str]:
        await until(lambda: len(_live_calls(fake_ffmpeg_path)) == number)
        return _live_calls(fake_ffmpeg_path)[-1]

    with night_time():
        assert await acc.start_stream(first, LIVE_CONFIG)
        # Night filters the medium channel; a bigger request changes nothing.
        assert "medium.mp4" in await newest(1)
        assert await acc.reconfigure_stream(first, {**LIVE_CONFIG, "height": 1080})
        # Only one view at a time; the next one is copied.
        assert await acc.start_stream(second, LIVE_CONFIG)
        assert RTSPS_URL in await newest(2)
        assert homekit._night_live()
        for asks in (homekit.pictures, homekit.look, homekit.day_detail):
            assert asks is not None
            assert asks._night_live == homekit._night_live
        diagnostics = homekit.as_diagnostics()
        assert diagnostics["night_picture"] == {
            "dark": True,
            "off_in_apple_home": False,
            "active": True,
            "video_chip": False,
            "video_chip_look": False,
            "video_chip_night": False,
            "of_high_channel": False,
            "video_chip_free_mb": None,
            "views": 1,
            "failures": 0,
            "day_detail": {
                "days": 0,
                "nights": 0,
                "lights": 0,
                "ready": False,
                "stage": "learning",
                "pictures": 0,
            },
        }
        await acc.stop_stream(first)
        assert not homekit.encoder.active
        assert not homekit._night_live()
        await acc.stop_stream(second)
        # A small view is filtered on the low channel.
        assert await acc.start_stream(first, {**LIVE_CONFIG, "height": 360})
        assert "low.mp4" in await newest(3)
        await acc.stop_stream(first)
        # Without the medium channel the picture is smaller, to keep up.
        homekit.protect.sources = Sources(RTSPS_URL)
        assert await acc.start_stream(first, LIVE_CONFIG)
        look = next(a for a in await newest(4) if "hqdn3d" in a)
        await acc.stop_stream(first)
        assert "scale=-2:1024" in look
    # Dusk is still bright enough.
    with night_time(-5):
        assert await acc.start_stream(first, LIVE_CONFIG)
        await newest(5)
        await acc.stop_stream(first)
    filtered = ["-vf" in args for args in _live_calls(fake_ffmpeg_path)]
    assert filtered == [True, False, True, True, False]


@pytest.mark.parametrize(
    ("options", "source"),
    [
        ({}, "low.mp4"),
        ({CONF_LIVE_QUALITY: "high"}, RTSPS_URL),
        ({CONF_LIVE_QUALITY: "high", CONF_LIVE_OTHERS_AWAY: True}, "low.mp4"),
        ({CONF_LIVE_QUALITY_AWAY: "medium", CONF_LIVE_OTHERS_AWAY: True}, "medium.mp4"),
    ],
)
async def test_live_quality_depends_on_the_network(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    fake_ffmpeg_path: Path,
    options: dict[str, Any],
    source: str,
) -> None:
    """The view comes from another network than Home Assistant's 10.10.10.0/24."""
    homekit = await setup(hass, homekit_entry(port=free_port(), options=options))
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    homekit.protect.sources = Sources(RTSPS_URL, "medium.mp4", "low.mp4")
    session: dict[str, Any] = {"id": "first"}
    config = {**LIVE_CONFIG, "address": "192.168.2.7", "height": 360}
    assert await acc.start_stream(session, config)
    await until(lambda: _live_calls(fake_ffmpeg_path))
    assert source in _live_calls(fake_ffmpeg_path)[-1]
    assert homekit.as_diagnostics()["live_quality"] == {
        CONF_LIVE_QUALITY: options.get(CONF_LIVE_QUALITY),
        CONF_LIVE_QUALITY_AWAY: options.get(CONF_LIVE_QUALITY_AWAY),
        CONF_LIVE_OTHERS_AWAY: options.get(CONF_LIVE_OTHERS_AWAY),
    }
    assert acc.status.live.recent[0].facts()["other_network"]
    await acc.stop_stream(session)


async def test_the_medium_channel_is_buffered_in_the_dark(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    fake_ffmpeg_path: Path,
) -> None:
    homekit = await setup(
        hass, homekit_entry(port=free_port(), options={CONF_NIGHT_PICTURE: True})
    )
    buffer = homekit._night_buffer
    assert buffer is not None
    recorder = homekit.doorbells[SUBENTRY_ID].server.accessory.recorder

    minutes = itertools.count(1)

    async def runs(elevation: float = -20) -> bool:
        with night_time(elevation):
            now = dt_util.utcnow() + timedelta(minutes=next(minutes), seconds=1)
            async_fire_time_changed(hass, now)
            await hass.async_block_till_done()
        return buffer.running

    homekit.protect.sources = Sources(RTSPS_URL, "medium.mp4", "low.mp4")
    assert not await runs()  # the hub does not record
    await recorder.set_armed(True)
    assert not await runs(elevation=5)
    assert await runs()

    def reads() -> list[Any]:
        commands = calls(fake_ffmpeg_path)
        return [c for c in commands if "medium.mp4" in c and "mpegts" in c]

    await until(reads)
    # Its sound is heard live.
    assert "-pes_payload_size" in reads()[0]
    await until(lambda: buffer.flowing)
    state: Any = homekit.as_diagnostics()["night_video_buffer"]
    assert state["bytes"]
    # Dawn does not end a live view.
    buffer.pull.watched = 1
    assert await runs(elevation=5)
    buffer.pull.watched = 0
    assert not await runs(elevation=5)
    assert await runs()
    await homekit.async_stop()
    assert not buffer.running


async def test_night_previews_get_the_days_detail(
    hass: HomeAssistant,
    named_targets: MagicMock,
    mock_stream: StreamList,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = homekit_entry(port=free_port(), options={CONF_NIGHT_PICTURE: True})
    homekit = await setup(hass, entry)
    assert homekit.day_detail is not None
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    assert homekit.pictures is not None
    monkeypatch.setattr(
        homekit.pictures, "_fetch", AsyncMock(return_value=b"\xff\xd8from protect")
    )
    scene = MagicMock(ready=True, days=5, nights=2, pictures=0)
    scene.enhance.return_value = b"sharper"
    homekit.day_detail.scene = scene
    sensors = hass.states.async_all("sensor")
    [sensor] = [s for s in sensors if s.entity_id.endswith("night_preview")]
    assert sensor.state == "learning"
    assert sensor.attributes["day_pictures"] == 0
    with night_time():
        assert await acc.async_get_snapshot({"image-height": 480}) == b"sharper"
        assert await homekit.day_detail._take(960) == (
            b"\xff\xd8fake-jpeg\xff\xd9",
            True,
        )
        scene.enhance.side_effect = ValueError("odd picture")
        assert b"fake-jpeg" in await acc.async_get_snapshot({"image-height": 481})
        assert "goes without the day's detail" in caplog.text
    with night_time(10):
        scene.enhance.reset_mock()
        assert b"fake-jpeg" in await acc.async_get_snapshot({"image-height": 482})
        scene.enhance.assert_not_called()

    with patch.object(homekit.day_detail, "async_look_afterwards") as look:
        homekit._handle_motion(True)
        look.assert_not_called()
        homekit._handle_motion(False)
        look.assert_called_once_with(0)

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": hass.states.async_entity_ids("button")[0]},
        blocking=True,
    )
    scene.forget.assert_called_once()

    path = scene_file(hass, entry.entry_id)
    path.write_bytes(b"x")
    # Learning goes on if no doorbell could start.
    with patch.dict(homekit.doorbells, clear=True):
        assert (await homekit.day_detail._take(960))[0]
    hass.config_entries.async_update_entry(entry, options={})
    await hass.async_block_till_done()
    assert not path.exists()
    states = [hass.states.get(e) for e in hass.states.async_entity_ids("button")]
    assert all(s is not None and s.state == "unavailable" for s in states)
