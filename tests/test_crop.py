"""Choosing the part of the picture that previews show."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.camera import async_get_image
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.unifi_access_intercom import crop as crop_module
from custom_components.unifi_access_intercom import pages as pages_module
from custom_components.unifi_access_intercom.const import (
    CONF_AUDIO_GAIN,
    CONF_PREVIEW_CROP,
    CONF_PREVIEW_CROP_CAMERA,
    CONF_RTSPS_URL,
    DOMAIN,
)
from custom_components.unifi_access_intercom.hap import ffmpeg
from custom_components.unifi_access_intercom.hap.accessory import IntercomDoorbell
from custom_components.unifi_access_intercom.hap.crop import Crop
from custom_components.unifi_access_intercom.protect import ProtectError

from .conftest import RTSPS_URL, USER_INPUT
from .test_hap import HIGH, calls, fake_ffmpeg  # noqa: F401 - fixture
from .test_hap_live import channels, doorbell, notes  # noqa: F401 - fixtures

CAMERA = "camera.front_door"
CROP = {"x": 0.0, "y": 0.25, "width": 1.0, "height": 0.5}
STREAM = "homeassistant.components.camera.async_get_stream_image"


def picture() -> bytes:
    """A portrait: red, a green middle half, blue."""
    image = Image.new("RGB", (120, 160), "red")
    image.paste("lime", (0, 40, 120, 120))
    image.paste("blue", (0, 120, 120, 160))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


def is_green(jpeg: bytes) -> bool:
    """Only the middle is left."""
    with Image.open(io.BytesIO(jpeg)) as image:
        w, h = image.size
        points = [(w // 2, 4), (w // 2, h // 2), (w // 2, h - 5)]
        pixels: list[Any] = [image.convert("RGB").getpixel(p) for p in points]
    return all(g > 200 and r < 60 and b < 60 for r, g, b in pixels)


async def setup_entry(
    hass: HomeAssistant, options: dict[str, Any] | None = None, *, camera: bool = True
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=USER_INPUT["host"],
        data={**USER_INPUT, **({CONF_RTSPS_URL: RTSPS_URL} if camera else {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def open_page(
    hass: HomeAssistant, entry: MockConfigEntry, *, camera: bool = True
) -> tuple[str, str]:
    """Walk to the link; return flow id and page address."""
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "crop"})
    assert result["type"] is FlowResultType.FORM
    result = await flow.async_configure(
        result["flow_id"], {CONF_PREVIEW_CROP_CAMERA: camera}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    # Home Assistant's dialog reads the step again: same page.
    again = await flow.async_configure(result["flow_id"])
    assert again["description_placeholders"] == result["description_placeholders"]
    placeholders = again["description_placeholders"] or {}
    link = re.search(r'href="([^"]+)"', placeholders["link"])
    assert link is not None
    return result["flow_id"], link[1]


@pytest.mark.parametrize(
    "bad",
    [
        {**CROP, "x": -0.1},
        {**CROP, "x": 0.2},
        {**CROP, "y": 0.6},
        {**CROP, "height": 0.01},
        {**CROP, "width": float("nan")},
        {**CROP, "width": "1"},
        {**CROP, "width": True},
        {"x": 0},
    ],
)
def test_only_rectangles_inside_the_picture(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"not (a number|inside)"):
        Crop.from_dict(bad)


def test_rectangle_round_trip() -> None:
    crop = Crop.from_dict({"x": 0.33335, "y": 0, "width": 0.66669, "height": 1})
    assert crop.x + crop.width <= 1
    assert Crop.from_dict(crop.as_dict()) == crop
    assert Crop.from_dict(CROP).box(120, 160) == (0, 40, 120, 120)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_ffmpeg_cuts_the_rectangle() -> None:
    args = ffmpeg.snapshot_args(list(ffmpeg.JPEG_INPUT), 60, Crop.from_dict(CROP))
    out = subprocess.run(  # noqa: S603
        ["ffmpeg", *args],  # noqa: S607
        input=picture(),
        capture_output=True,
        check=True,
    ).stdout
    with Image.open(io.BytesIO(out)) as image:
        assert image.size == (90, 60)
    assert is_green(out)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
@pytest.mark.parametrize(
    ("sharp", "size"),
    [
        (0, (60, 40)),  # as asked for
        (60, (90, 60)),
        (900, (120, 80)),  # all the camera has, not blown up
    ],
)
def test_sharper_than_asked_for(sharp: int, size: tuple[int, int]) -> None:
    crop = Crop.from_dict(CROP)
    args = ffmpeg.snapshot_args(list(ffmpeg.JPEG_INPUT), 40, crop, sharp=sharp)
    out = subprocess.run(  # noqa: S603
        ["ffmpeg", *args],  # noqa: S607
        input=picture(),
        capture_output=True,
        check=True,
    ).stdout
    with Image.open(io.BytesIO(out)) as image:
        assert image.size == size


async def test_homekit_picture_is_cut_from_a_big_enough_channel(
    doorbell: IntercomDoorbell,  # noqa: F811
    fake_ffmpeg: Path,  # noqa: F811
) -> None:
    size = {"image-width": 640, "image-height": 360}
    await doorbell.async_get_snapshot(size)
    doorbell._images.clear()
    doorbell.hooks.crop = lambda: Crop.from_dict({**CROP, "height": 0.4})
    await doorbell.async_get_snapshot(size)
    whole, cut = calls(fake_ffmpeg)
    # Home fills a wide tile with the portrait picture: its width counts.
    assert HIGH in whole
    assert whole[whole.index("-vf") + 1] == "scale=-2:'max(360,min(ih,1706))'"
    assert HIGH in cut
    assert cut[cut.index("-vf") + 1] == (
        "crop=iw*1.0000:ih*0.4000:iw*0.0000:ih*0.2500,scale=-2:'max(360,min(ih,720))'"
    )
    assert doorbell.status.snapshot_sizes == {"640x360": 2}


async def test_night_picture_is_cut_last(
    doorbell: IntercomDoorbell,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The day's detail fits only the whole picture."""
    whole = picture()
    seen: list[bytes] = []
    heights: list[str] = []

    async def run(args: list[str], data: bytes | None) -> bytes:
        heights.append(args[args.index("-vf") + 1].split(",")[0])
        return whole

    def enhance(image: bytes) -> bytes:
        seen.append(image)
        return image

    monkeypatch.setattr(doorbell, "_run_image", run)
    monkeypatch.setattr(doorbell.recorder.prebuffer, "recent", lambda _s: b"ts")
    doorbell.hooks.night = MagicMock(dark=True)
    doorbell.hooks.scene = lambda: MagicMock(ready=True, enhance=enhance)
    doorbell.hooks.crop = lambda: Crop.from_dict(CROP)
    assert is_green(await doorbell.async_get_snapshot({"image-height": 360}))
    assert seen == [whole]
    # Learning gets the whole picture at the size it asked for.
    assert await doorbell.async_take_picture(960) == (whole, True)
    assert heights == ["scale=-2:720", "scale=-2:960"]


async def test_choose_on_the_page(
    hass: HomeAssistant,
    mock_client: MagicMock,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    entry = await setup_entry(hass, {CONF_AUDIO_GAIN: 9.0})
    flow_id, url = await open_page(hass, entry)
    web = await hass_client_no_auth()

    page = await web.get(url)
    assert page.status == 200
    assert "const saved = null;" in await page.text()
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    with patch.object(
        pages_module, "async_get_stream_image", AsyncMock(return_value=picture())
    ):
        image = await web.get(f"{url}/image")
    assert image.status == 200
    assert image.headers["Cache-Control"] == "no-store"
    assert await image.read() == picture()

    for bad in ("nonsense", "[]", "{}", json.dumps({"crop": {**CROP, "x": 1}})):
        assert (await web.post(url, data=bad)).status == 400
    assert (await web.post(url, json={"crop": CROP})).status == 204
    # Saved at once, whether or not the dialog is still there.
    chosen = {
        CONF_AUDIO_GAIN: 9.0,
        CONF_PREVIEW_CROP: CROP,
        CONF_PREVIEW_CROP_CAMERA: True,
    }
    assert entry.options == chosen
    # The dialog hears of it, fetches the next step and is done.
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == chosen
    # The page is over.
    assert (await web.get(url)).status == 404
    assert (await web.get(f"{url}/image")).status == 404
    assert (await web.post(url, json={"crop": None})).status == 404
    await hass.async_block_till_done()

    # Next time it starts from the choice; the whole picture clears it.
    _, url = await open_page(hass, entry)
    assert f"const saved = {json.dumps(CROP)};" in await (await web.get(url)).text()
    assert (await web.post(url, json={"crop": None})).status == 204
    assert CONF_PREVIEW_CROP not in entry.options
    await hass.async_block_till_done()


async def test_page_ends_with_its_dialog(
    hass: HomeAssistant,
    mock_client: MagicMock,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    entry = await setup_entry(hass)
    flow_id, url = await open_page(hass, entry)
    web = await hass_client_no_auth()
    assert (await web.get(url)).status == 200
    hass.config_entries.options.async_abort(flow_id)
    assert (await web.get(url)).status == 404
    assert (await web.post(url, json={"crop": CROP})).status == 404
    assert CONF_PREVIEW_CROP not in entry.options


async def test_options_without_camera_or_running_entry(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await setup_entry(hass, camera=False)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "settings"

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_RTSPS_URL: RTSPS_URL}
    )
    await hass.config_entries.async_unload(entry.entry_id)
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "crop"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_where_the_page_gets_its_picture(
    hass: HomeAssistant,
    mock_client: MagicMock,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    entry = await setup_entry(hass)
    _, url = await open_page(hass, entry)
    web = await hass_client_no_auth()
    homekit = entry.runtime_data.homekit
    stream = AsyncMock(return_value=None)
    with (
        patch.object(pages_module, "async_get_stream_image", stream),
        patch.object(homekit.protect, "snapshot", AsyncMock(return_value=b"jpeg")),
    ):
        assert await (await web.get(f"{url}/image")).read() == b"jpeg"
        stream.assert_not_awaited()
        homekit.protect.snapshot.side_effect = ProtectError("offline")
        assert (await web.get(f"{url}/image")).status == 503
        stream.assert_awaited_once()
    with (
        patch.object(pages_module, "site_intercom", return_value=None),
        pytest.raises(HomeAssistantError, match="no camera entity"),
    ):
        await pages_module.async_full_image(hass, entry)


@pytest.mark.parametrize("for_camera", [True, False])
async def test_still_pictures_in_home_assistant(
    hass: HomeAssistant, mock_client: MagicMock, *, for_camera: bool
) -> None:
    await setup_entry(
        hass, {CONF_PREVIEW_CROP: CROP, CONF_PREVIEW_CROP_CAMERA: for_camera}
    )
    stream = AsyncMock(return_value=picture())
    with (
        patch(STREAM, stream),
        patch(
            "custom_components.unifi_access_intercom.camera.async_get_stream_image",
            stream,
        ),
    ):
        image = await async_get_image(hass, CAMERA)
        assert is_green(image.content) is for_camera
        camera = hass.data["camera"].get_entity(CAMERA)
        assert is_green(await camera.async_camera_image()) is for_camera
        stream.return_value = None
        assert await camera.async_camera_image() is None


async def test_damaged_choice_means_the_whole_picture(
    hass: HomeAssistant, mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await setup_entry(hass, {CONF_PREVIEW_CROP: {"x": 5}})
    assert crop_module.entry_crop(entry) is None
    assert "Ignoring the stored preview crop" in caplog.text
