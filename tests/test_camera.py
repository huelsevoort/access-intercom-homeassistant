"""Camera: the optional RTSPS step, reconfiguring it, and the camera entity."""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.camera import (
    CameraEntityFeature,
    async_get_image,
    async_get_stream_source,
)
from homeassistant.components.stream import StreamClientError, StreamOpenClientError
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unifi_access_intercom import Topology

from custom_components.unifi_access_intercom.const import CONF_RTSPS_URL, DOMAIN

from .conftest import INTERCOM_ID, RTSPS_URL, USER_INPUT, load

CAMERA = "camera.front_door"


async def _camera_step(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "camera"
    assert result["errors"] == {}
    return str(result["flow_id"])


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def camera_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=USER_INPUT["host"],
        data={**USER_INPUT, CONF_RTSPS_URL: RTSPS_URL},
    )


async def test_camera_step_is_optional(
    hass: HomeAssistant, mock_client: MagicMock, mock_stream_probe: AsyncMock
) -> None:
    flow_id = await _camera_step(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_RTSPS_URL not in result["data"]
    mock_stream_probe.assert_not_awaited()


@pytest.mark.parametrize(
    ("entered", "stored"),
    [
        (RTSPS_URL, RTSPS_URL),
        # Protect's copy button adds ?enableSrtp; dropped for one canonical URL.
        (f"{RTSPS_URL}?enableSrtp", RTSPS_URL),
        (f"  {RTSPS_URL}  ", RTSPS_URL),
        # Scrypted/Homebridge spelling of "RTSPS without SRTP".
        ("rtspx://192.0.2.1:7441/streamkey0000000", RTSPS_URL),
        # Accepted, though the form never proposes it.
        (
            "rtsp://192.0.2.1:7447/streamkey0000000",
            "rtsp://192.0.2.1:7447/streamkey0000000",
        ),
    ],
)
async def test_camera_step_validates_by_opening_the_stream(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream_probe: AsyncMock,
    entered: str,
    stored: str,
) -> None:
    flow_id = await _camera_step(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_RTSPS_URL: entered}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RTSPS_URL] == stored
    assert mock_stream_probe.await_args is not None
    _, url, options = mock_stream_probe.await_args.args
    assert url == stored
    assert options == {"verify_ssl": False}


@pytest.mark.parametrize(
    ("url", "probe_error", "expected"),
    [
        ("https://192.0.2.1/stream", None, "invalid_stream_url"),
        ("rtsps://", None, "invalid_stream_url"),
        ("rtsps://[::1", None, "invalid_stream_url"),
        (
            RTSPS_URL,
            StreamOpenClientError("401", StreamClientError.Unauthorized),
            "stream_unauthorized",
        ),
        (
            RTSPS_URL,
            StreamOpenClientError("403", StreamClientError.Forbidden),
            "stream_unauthorized",
        ),
        (
            RTSPS_URL,
            StreamOpenClientError("404", StreamClientError.NotFound),
            "stream_not_found",
        ),
        (
            RTSPS_URL,
            StreamOpenClientError("refused", StreamClientError.Other),
            "stream_failed",
        ),
        (RTSPS_URL, HomeAssistantError("stream not set up"), "stream_failed"),
    ],
)
async def test_camera_step_errors_then_recovers(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream_probe: AsyncMock,
    url: str,
    probe_error: Exception | None,
    expected: str,
) -> None:
    mock_stream_probe.side_effect = probe_error
    flow_id = await _camera_step(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_RTSPS_URL: url}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_RTSPS_URL: expected}
    if probe_error is None:
        mock_stream_probe.assert_not_awaited()

    mock_stream_probe.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_RTSPS_URL: RTSPS_URL}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("start", "user_input", "expected"),
    [
        ({}, {CONF_RTSPS_URL: RTSPS_URL}, RTSPS_URL),
        ({CONF_RTSPS_URL: RTSPS_URL}, {}, None),
        (
            {CONF_RTSPS_URL: RTSPS_URL},
            {CONF_RTSPS_URL: "rtsps://192.0.2.1:7441/otherkey"},
            "rtsps://192.0.2.1:7441/otherkey",
        ),
    ],
)
async def test_reconfigure_sets_or_clears_the_stream_url(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream_probe: AsyncMock,
    start: dict[str, Any],
    user_input: dict[str, Any],
    expected: str | None,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=USER_INPUT["host"],
        data={**USER_INPUT, **start},
    )
    await _setup(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    mock_stream_probe.side_effect = StreamOpenClientError(
        "404", StreamClientError.NotFound
    )
    if user_input:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
        assert result["errors"] == {CONF_RTSPS_URL: "stream_not_found"}
    mock_stream_probe.side_effect = None

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data.get(CONF_RTSPS_URL) == expected
    assert entry.data["api_token"] == USER_INPUT["api_token"]
    assert (hass.states.get(CAMERA) is not None) is (expected is not None)


async def test_no_camera_without_stream_url(
    hass: HomeAssistant, mock_client: MagicMock, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    assert hass.states.get(CAMERA) is None


async def test_camera_streams_the_url_without_tls_verification(
    hass: HomeAssistant,
    mock_client: MagicMock,
    camera_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    await _setup(hass, camera_entry)
    state = hass.states.get(CAMERA)
    assert state is not None
    assert state.attributes["supported_features"] == CameraEntityFeature.STREAM

    entity = entity_registry.async_get(CAMERA)
    assert entity is not None
    assert entity.unique_id == f"{INTERCOM_ID}_camera"
    device = device_registry.async_get(entity.device_id or "")
    assert device is not None
    assert device.identifiers == {(DOMAIN, INTERCOM_ID)}

    assert await async_get_stream_source(hass, CAMERA) == RTSPS_URL
    camera = hass.data["camera"].get_entity(CAMERA)
    assert camera.stream_options == {"verify_ssl": False}


async def test_snapshot_comes_from_the_stream(
    hass: HomeAssistant, mock_client: MagicMock, camera_entry: MockConfigEntry
) -> None:
    await _setup(hass, camera_entry)
    frame = b"\xff\xd8\xff\xe0frame"
    with patch(
        "custom_components.unifi_access_intercom.camera.async_get_stream_image",
        new=AsyncMock(return_value=frame),
    ) as from_stream:
        image = await async_get_image(hass, CAMERA)
    assert image.content == frame
    from_stream.assert_awaited_once()


async def test_camera_on_lowest_intercom_id_and_removed_from_all(
    hass: HomeAssistant,
    mock_client: MagicMock,
    camera_entry: MockConfigEntry,
    mock_stream_probe: AsyncMock,
    entity_registry: er.EntityRegistry,
) -> None:
    devices = copy.deepcopy(load("devices.json"))
    second = copy.deepcopy(
        next(d for location in devices for d in location if d["id"] == INTERCOM_ID)
    )
    second["id"] = "intercom0000000000000aaaa"
    devices.append([second])
    mock_client.get_topology.return_value = Topology.from_api(
        devices, load("doors.json")
    )
    await _setup(hass, camera_entry)
    cameras = [
        e
        for e in er.async_entries_for_config_entry(
            entity_registry, camera_entry.entry_id
        )
        if e.domain == "camera"
    ]
    assert [e.unique_id for e in cameras] == ["intercom0000000000000aaaa_camera"]
    # A camera left on the other Intercom from an earlier order goes too.
    entity_registry.async_get_or_create(
        "camera", DOMAIN, f"{INTERCOM_ID}_camera", config_entry=camera_entry
    )

    result = await camera_entry.start_reconfigure_flow(hass)
    await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert not [
        e
        for e in er.async_entries_for_config_entry(
            entity_registry, camera_entry.entry_id
        )
        if e.domain == "camera"
    ]
