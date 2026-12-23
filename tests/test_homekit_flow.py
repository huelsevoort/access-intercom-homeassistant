"""Setting up HomeKit doorbells: the subentry flow, options and the Protect key."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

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
    CONF_MOTION_HOLD,
    CONF_MOTION_SENSITIVITY,
    CONF_PROTECT_API_KEY,
    CONF_RECORDING_LEAD,
    CONF_RTSPS_URL,
    DOMAIN,
    STALE_AFTER,
    SUBENTRY_HOMEKIT,
)

from .conftest import (
    CALL_TARGET_IDS,
    HOST,
    RTSPS_URL,
    USER_INPUT,
    StreamList,
    admin_pair,
    intercom_frame,
    pass_time,
)
from .test_homekit import (  # noqa: F401 - fixtures
    config_dir,
    fake_ffmpeg_path,
    free_port,
    local_network,
)

pytestmark = pytest.mark.usefixtures("socket_enabled", "local_network", "config_dir")
CAMERAS = f"https://{HOST}/proxy/protect/integration/v1/cameras"


@pytest.fixture
def targets(mock_client: MagicMock, mock_stream: StreamList) -> MagicMock:
    mock_client.get_call_target_names = AsyncMock(
        return_value={CALL_TARGET_IDS[0]: "Familie", CALL_TARGET_IDS[1]: "Büro"}
    )
    return mock_client


async def _loaded(
    hass: HomeAssistant, *, camera: bool = True, **extra: Any
) -> MockConfigEntry:
    data = {**USER_INPUT, **({CONF_RTSPS_URL: RTSPS_URL} if camera else {})}
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HOST, data=data, **extra)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _add_doorbell(
    hass: HomeAssistant, entry: MockConfigEntry, target: str, *, lock: bool = True
) -> Any:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_HOMEKIT), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_CALL_TARGET: target, CONF_HOMEKIT_LOCK: lock}
    )


@pytest.mark.usefixtures("targets")
async def test_add_doorbells_get_their_own_ports(hass: HomeAssistant) -> None:
    entry = await _loaded(hass)
    first = await _add_doorbell(hass, entry, CALL_TARGET_IDS[0])
    assert first["type"] is FlowResultType.CREATE_ENTRY
    assert first["title"] == "Familie"
    await hass.async_block_till_done()
    second = await _add_doorbell(hass, entry, CALL_TARGET_IDS[1], lock=False)
    await hass.async_block_till_done()
    ports = sorted(s.data[CONF_HOMEKIT_PORT] for s in entry.subentries.values())
    assert ports == [21100, 21101]
    assert second["type"] is FlowResultType.CREATE_ENTRY
    # The entry reloaded and serves both.
    homekit = entry.runtime_data.homekit
    assert homekit is not None
    assert len(homekit.doorbells) == 2
    # Every Call target synced now.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_HOMEKIT), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_call_targets"


@pytest.mark.usefixtures("targets")
async def test_reconfigure_doorbell_lock(hass: HomeAssistant) -> None:
    entry = await _loaded(hass)
    await _add_doorbell(hass, entry, CALL_TARGET_IDS[0])
    await hass.async_block_till_done()
    subentry_id = next(iter(entry.subentries))
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_HOMEKIT),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            CONF_CALL_TARGET: CALL_TARGET_IDS[0],
            CONF_HOMEKIT_LOCK: False,
            CONF_HOMEKIT_HOLD: True,
        },
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    data = entry.subentries[subentry_id].data
    assert data[CONF_HOMEKIT_LOCK] is False
    assert data[CONF_HOMEKIT_HOLD] is True
    assert data[CONF_HOMEKIT_CONTACT] is False


@pytest.mark.usefixtures("targets")
async def test_doorbell_without_its_call_target(
    hass: HomeAssistant,
    mock_stream: StreamList,
    issue_registry: ir.IssueRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    gone, other, _ = CALL_TARGET_IDS
    entry = await _loaded(hass)
    await _add_doorbell(hass, entry, gone)
    await hass.async_block_till_done()
    (subentry_id,) = entry.subentries
    port = entry.subentries[subentry_id].data[CONF_HOMEKIT_PORT]
    issue = (DOMAIN, f"homekit_target_{subentry_id}")
    assert issue_registry.async_get_issue(*issue) is None

    async def push(*targets: str) -> None:
        mock_stream[-1].push(intercom_frame(*(admin_pair(t) for t in targets)))
        freezer.tick(STALE_AFTER)
        await pass_time(hass, 0)
        await hass.async_block_till_done()

    await push(other)
    assert issue_registry.async_get_issue(*issue) is not None
    # It keeps running, and the notice goes if the Call target returns.
    assert subentry_id in entry.runtime_data.homekit.doorbells
    await push(gone, other)
    assert issue_registry.async_get_issue(*issue) is None
    await push(other)

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_HOMEKIT),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_CALL_TARGET: other, CONF_HOMEKIT_LOCK: True}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    subentry = entry.subentries[subentry_id]
    assert (subentry.title, subentry.unique_id) == ("Familie", other)
    assert subentry.data[CONF_HOMEKIT_PORT] == port
    assert issue_registry.async_get_issue(*issue) is None
    (doorbell,) = entry.runtime_data.homekit.doorbells.values()
    assert doorbell.call_target_id == other


@pytest.mark.usefixtures("targets")
async def test_doorbell_needs_a_camera(hass: HomeAssistant) -> None:
    entry = await _loaded(hass, camera=False)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_HOMEKIT), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_camera"


async def test_doorbell_needs_a_loaded_entry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HOST, data=dict(USER_INPUT))
    entry.add_to_hass(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_HOMEKIT), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


@pytest.mark.usefixtures("targets")
async def test_options_reload_with_motion_detection(hass: HomeAssistant) -> None:
    entry = await _loaded(hass)
    assert entry.runtime_data.homekit.motion is None
    hass.config_entries.async_update_entry(
        entry, options={"preview_crop_camera": False}
    )
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_AUDIO_GAIN: 9, CONF_MOTION_DETECTION: True, CONF_MOTION_SENSITIVITY: 70}
        | {CONF_MOTION_HOLD: 45, CONF_RECORDING_LEAD: 8},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    homekit = entry.runtime_data.homekit
    assert homekit.motion is not None
    assert homekit.motion.sensitivity == 70
    assert homekit.motion.hold_s == 45
    # What the other topic stored stays.
    assert entry.options["preview_crop_camera"] is False
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "live"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LIVE_QUALITY: "high"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_LIVE_QUALITY] == "high"
    assert entry.options[CONF_LIVE_QUALITY_AWAY] == "auto"
    assert entry.options[CONF_LIVE_OTHERS_AWAY] is False
    assert entry.options[CONF_MOTION_SENSITIVITY] == 70
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("targets", "mock_stream_probe")
@pytest.mark.parametrize(
    ("status", "error"),
    [(401, "protect_invalid_auth"), (500, "protect_cannot_connect")],
)
async def test_camera_step_checks_the_protect_key(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: str,
) -> None:
    aioclient_mock.get(CAMERAS, status=status)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RTSPS_URL: RTSPS_URL, CONF_PROTECT_API_KEY: "k"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_PROTECT_API_KEY: error}
    aioclient_mock.clear_requests()
    aioclient_mock.get(CAMERAS, json=[])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RTSPS_URL: RTSPS_URL, CONF_PROTECT_API_KEY: " k "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PROTECT_API_KEY] == "k"


@pytest.mark.usefixtures("targets", "mock_stream_probe")
async def test_reconfigure_sets_and_clears_the_protect_key(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CAMERAS, json=[])
    entry = await _loaded(hass, camera=True)
    form = {
        "host": HOST,
        "port": USER_INPUT["port"],
        "verify_ssl": False,
        CONF_RTSPS_URL: RTSPS_URL,
    }
    for key, expected in (("new-key", "new-key"), ("", None)):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**form, CONF_PROTECT_API_KEY: key}
        )
        assert result["type"] is FlowResultType.ABORT
        assert entry.data.get(CONF_PROTECT_API_KEY) == expected
        await hass.async_block_till_done()
    aioclient_mock.clear_requests()
    aioclient_mock.get(CAMERAS, status=403)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**form, CONF_PROTECT_API_KEY: "bad"}
    )
    assert result["errors"] == {CONF_PROTECT_API_KEY: "protect_invalid_auth"}


@pytest.mark.usefixtures("targets")
async def test_unchanged_update_does_not_reload(hass: HomeAssistant) -> None:
    entry = await _loaded(hass)
    homekit = entry.runtime_data.homekit
    hass.config_entries.async_update_entry(entry, title="Renamed")
    await hass.async_block_till_done()
    assert entry.runtime_data.homekit is homekit


def test_free_port_helper() -> None:
    assert free_port() > 0
