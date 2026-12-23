"""Picture settings: what the sliders do, the automatic choice, the page."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from itertools import pairwise
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiohttp.web import HTTPServiceUnavailable
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.http import KEY_HASS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from PIL import Image
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.unifi_access_intercom import picture_look as module
from custom_components.unifi_access_intercom.const import (
    CONF_AUDIO_GAIN,
    CONF_PICTURE_LOOK,
)
from custom_components.unifi_access_intercom.hap import ffmpeg
from custom_components.unifi_access_intercom.hap.camera_picture import (
    CameraPicture,
    PictureError,
)
from custom_components.unifi_access_intercom.hap.crop import Crop
from custom_components.unifi_access_intercom.hap.look import (
    DOOR,
    NEUTRAL,
    Look,
    best,
)
from custom_components.unifi_access_intercom.picture_look import (
    Mode,
    Period,
    PictureLook,
    Setting,
    Settings,
    entry_settings,
)

from .test_crop import setup_entry
from .test_hap import calls, fake_ffmpeg  # noqa: F401 - fixture

BRIGHTER = Look(brightness=40, contrast=10, sharpness=20)
AUTO = Setting(Mode.AUTO)
MANUAL = Setting(Mode.MANUAL, BRIGHTER)

needs_ffmpeg = pytest.mark.skipif(
    not shutil.which("ffmpeg"), reason="needs a real ffmpeg"
)


def jpeg(low: int, high: int, colour: int = 0) -> bytes:
    """Return a picture with every brightness from ``low`` to ``high``."""
    ramp = np.linspace(low, high, 240).astype(np.uint8)
    planes = np.full((320, 240, 3), 128 + colour, np.uint8)
    planes[..., 0] = ramp
    out = io.BytesIO()
    Image.fromarray(planes, "YCbCr").save(out, "JPEG", quality=95)
    return out.getvalue()


def middle(image: bytes) -> float:
    with Image.open(io.BytesIO(image)) as picture:
        return float(np.median(np.asarray(picture.convert("L"))))


# --------------------------------------------------------------- the values ---


@pytest.mark.parametrize(
    "bad",
    [
        {"brightness": 101},
        {"contrast": -101},
        {"sharpness": -1},
        {"denoise": True},
        {"shadows": 1.5},
        {"saturation": "3"},
    ],
)
def test_only_values_of_the_sliders(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"not (a whole|between)"):
        Look.from_dict(bad)
    with pytest.raises(ValueError, match=r"not (a whole|between)"):
        Setting.from_dict({"mode": "manual", "values": bad})


@pytest.mark.parametrize(
    "bad",
    [{}, {"day": 1}, {"day": {"mode": "no"}}, {"day": {"mode": "off", "values": 1}}],
)
def test_only_known_settings(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"."):
        Settings.from_dict(bad)
    with pytest.raises(ValueError, match="same"):
        Settings.from_dict({**bad, "same": 1})


@pytest.mark.parametrize(
    "look",
    [
        Look(saturation=30),
        Look(brightness=40),
        Look(brightness=40, shadows=30, contrast=20, saturation=30),
        Look(brightness=-25, contrast=30, saturation=-30),
        Look(brightness=60, shadows=40, saturation=20),
        Look(saturation=-100),
    ],
)
def test_the_chip_comes_close_with_one_curve(look: Look) -> None:
    tone = json.loads(look.tone_for_chip() or "")
    at = np.minimum(np.arange(33) * 2048, 65535)

    def curve(value: Any) -> Any:
        return np.interp(value * 257, at, tone["curve"]) / 257

    grey = np.arange(24, 236)
    wanted = [16 + 219 * look.tone((v - 16) / 219) for v in grey]
    assert np.abs(curve(grey) - wanted).max() < 2.5
    away = np.arange(-20, 21)
    colours = curve(tone["middle"] + tone["gain"] * away)
    assert abs(colours[20] - 128) < 0.5
    assert np.abs(colours - 128 - away * look.colour).max() < 3.5


@needs_ffmpeg
@pytest.mark.parametrize("look", [Look(), Look(brightness=30, contrast=20, denoise=40)])
def test_the_chip_lifts_the_night_like_the_previews(look: Look) -> None:
    tone = json.loads(look.tone_for_chip(night=True))
    at = np.minimum(np.arange(33) * 2048, 65535)
    levels = bytes(level for level in range(16, 232, 8) for _ in range(16))
    colours = bytes(level for level in range(115, 142) for _ in range(8))
    out = subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p"),
            *("-s", f"{len(levels)}x16", "-i", "-", "-vf", ffmpeg.night_look(look)),
            *("-f", "rawvideo", "-"),
        ],
        input=levels * 16 + colours * 16,
        check=True,
        capture_output=True,
    ).stdout
    grey = np.interp(np.arange(16, 232, 8) * 257, at, tone["curve"]) / 257
    line = out[len(levels) * 8 :]
    assert np.abs(grey - [*line[8 : len(levels) : 16]]).max() < 3
    away = tone["middle"] + tone["gain"] * np.arange(-5, 6)
    colour = np.interp(away * 257, at, tone["curve"]) / 257
    assert np.abs(colour - 128 - 1.5 * np.arange(-5, 6)).max() < 3


@pytest.mark.parametrize(
    "look",
    [
        Look(warmth=60),
        Look(warmth=-100),
        Look(brightness=20, saturation=20, warmth=40, tint=-40),
        Look(shadows=25, contrast=-20, warmth=-30, tint=100),
    ],
)
def test_the_chip_balances_white_like_the_previews(look: Look) -> None:
    tone = json.loads(look.tone_for_chip() or "")
    at = np.minimum(np.arange(33) * 2048, 65535)
    grey = np.arange(24, 236)
    for (share, more), move in zip(tone["cast"], look.cast, strict=True):
        got = np.interp((tone["middle"] + share * grey + more) * 257, at, tone["curve"])
        wanted = [128 + move * look.tone((v - 16) / 219) for v in grey]
        assert np.abs(got / 257 - wanted).max() < 3


@needs_ffmpeg
def test_white_balance_leaves_black_black() -> None:
    look = Look(warmth=100)
    levels = bytes([16] * 16 + [126] * 16 + [235] * 16)
    out = subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p"),
            *("-s", "48x8", "-i", "-", "-vf", ",".join(look.filters())),
            *("-f", "rawvideo", "-"),
        ],
        input=levels * 8 + b"\x80" * 192,
        check=True,
        capture_output=True,
    ).stdout
    assert out[:48] == levels
    blue, red = out[384:480], out[480:]
    assert [blue[4], blue[12], blue[20]] == pytest.approx([128, 115, 102], abs=1)
    assert [red[4], red[12], red[20]] == pytest.approx([128, 138, 148], abs=1)


def test_the_white_balance_of_video_filters() -> None:
    # They know only the colours, so all of the picture is moved the same way.
    assert "u='clip(119.40+" in look_filters(Look(warmth=100))
    assert "u='475.6+" in ffmpeg.night_look(Look(warmth=100), live=True)


def look_filters(look: Look) -> str:
    return ",".join(look.filters(live=True))


def test_the_chip_leaves_out_what_it_cannot_do() -> None:
    assert Look(sharpness=50, denoise=50).tone_for_chip() is None


def test_settings_round_trip() -> None:
    settings = Settings(AUTO, MANUAL)
    assert Settings.from_dict(settings.as_dict()) == settings
    same = Settings.from_dict({**settings.as_dict(), "same": True})
    assert same.of(Period.NIGHT) == same.of(Period.DAY) == AUTO


@pytest.mark.parametrize("brightness", [-100, 0, 100])
@pytest.mark.parametrize("shadows", [-100, 0, 100])
@pytest.mark.parametrize("contrast", [-100, 0, 100])
def test_bright_stays_brighter_than_dark(
    brightness: int, shadows: int, contrast: int
) -> None:
    look = Look(brightness, shadows, contrast)
    tones = [look.tone(i / 255) for i in range(256)]
    assert tones[0] == 0
    assert tones[-1] == pytest.approx(1)
    assert all(b >= a for a, b in pairwise(tones))


@needs_ffmpeg
@pytest.mark.parametrize("look", [Look(40, 30, 20), Look(-50, -100, -60, 50)])
def test_ffmpeg_does_what_tone_says(look: Look) -> None:
    levels = bytes(range(16, 236))
    out = subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p"),
            *("-s", "220x2", "-i", "-", "-vf", ",".join(look.filters())),
            *("-f", "rawvideo", "-"),
        ],
        input=levels * 2 + b"\x80" * 220,
        check=True,
        capture_output=True,
    ).stdout
    wanted = [16 + 219 * look.tone(i / 219) for i in range(220)]
    assert list(out[:220]) == pytest.approx(wanted, abs=0.6)
    assert set(out[440:]) == {128}  # grey stays grey


def test_nothing_to_do_means_no_filter() -> None:
    assert NEUTRAL.filters() == []
    assert ffmpeg.night_look(NEUTRAL) == ffmpeg.night_look()
    args = ffmpeg.snapshot_args(["-i", "x"], 360)
    assert args == ffmpeg.snapshot_args(["-i", "x"], 360, look=NEUTRAL)
    assert "null" in ffmpeg.look_args(NEUTRAL)


def test_a_live_view_gets_no_slow_filter() -> None:
    look = Look(brightness=20, sharpness=50, denoise=50)
    for night in (True, False):
        args = ffmpeg.encoded_video_args({}, height=1280, night=night, look=look)
        filters = args[args.index("-vf") + 1]
        assert "unsharp" not in filters
        assert "st(0," in filters
    # At night as many filters as before, only with other values.
    plain, chosen = ffmpeg.night_look(live=True), ffmpeg.night_look(look, live=True)
    names = [re.findall(r"(?:^|,)([a-z0-9]+)=", f) for f in (plain, chosen)]
    assert names[0] == names[1]
    assert "unsharp" in ffmpeg.night_look(look)
    assert "nlmeans=s=7.5" in ffmpeg.night_look(look, still=True)


# -------------------------------------------------------------- automatic ---


@needs_ffmpeg
@pytest.mark.parametrize("night", [False, True])
def test_best_brings_a_dark_picture_up(*, night: bool) -> None:
    dark = jpeg(5, 90)
    look = best(dark, night=night)
    assert 15 < look.brightness <= 30
    assert look.contrast > 0
    better = subprocess.run(  # noqa: S603
        ["ffmpeg", *ffmpeg.look_args(look)],  # noqa: S607
        input=dark,
        check=True,
        capture_output=True,
    ).stdout
    assert middle(dark) + 8 < middle(better) < 90  # still a dark picture


def test_best_leaves_a_good_picture_alone() -> None:
    look = best(jpeg(0, 220, colour=12), night=False)
    assert look.brightness == 0
    assert look.contrast < 5
    assert look.saturation == 0
    assert best(jpeg(60, 60), night=False) == NEUTRAL
    assert best(jpeg(120, 250), night=False).brightness < 0


def test_best_is_careful_with_an_ordinary_day() -> None:
    # A real door by day has its middle at about 60 of 255.
    look = best(jpeg(0, 120, colour=12), night=False)
    assert 15 < look.brightness < 25


def yard(sky: int) -> bytes:
    """Return a dark yard under that many of 320 lines of white sky."""
    ramp = np.linspace(20, 110, 240).astype(np.uint8)
    planes = np.full((320, 240, 3), 128, np.uint8)
    planes[..., 0] = ramp
    planes[:sky, :, 0] = 245
    out = io.BytesIO()
    Image.fromarray(planes, "YCbCr").save(out, "JPEG", quality=95)
    return out.getvalue()


def test_the_sky_does_not_decide_how_bright_it_gets() -> None:
    little, much = (best(yard(sky), night=False) for sky in (20, 120))
    assert little.brightness > 10
    assert abs(little.brightness - much.brightness) < 10
    # The owner's own choice of what matters: only sky.
    sky = Crop(0, 0, 1, 0.3)
    assert best(yard(150), night=False, door=sky).brightness < 0
    assert best(yard(120), night=False, door=DOOR) == much


async def test_auto_ignores_small_changes(hass: HomeAssistant) -> None:
    take = AsyncMock(return_value=(yard(20), False))
    door = Crop(0, 0.5, 1, 0.5)
    look = PictureLook(
        hass, Settings(AUTO, AUTO), lambda: False, take, night_filter=False, door=door
    )
    await look.async_look()
    first = look.now()
    assert first == best(yard(20), night=False, door=door)
    take.return_value = (yard(24), False)
    assert first != best(yard(24), night=False, door=door)
    await look.async_look()
    assert look.now() == first


async def test_auto_follows_day_and_night(hass: HomeAssistant) -> None:
    dark = False
    take = AsyncMock(return_value=(jpeg(5, 90), False))
    look = PictureLook(
        hass, Settings(AUTO, AUTO), lambda: dark, take, night_filter=True
    )
    assert look.now() == NEUTRAL  # nothing seen yet
    await look.async_look()
    day = look.now()
    assert day == best(jpeg(5, 90), night=False)
    # A picture that is suddenly bright moves the values only half the way.
    take.return_value = (jpeg(120, 250), False)
    await look.async_look()
    assert look.now() == day.towards(best(jpeg(120, 250), night=False), 0.5)

    dark = True
    assert look.now() == NEUTRAL
    await look.async_look()  # the night filter failed: says nothing
    assert look.now() == NEUTRAL
    take.return_value = (jpeg(10, 100), True)
    await look.async_look()
    assert look.now() == best(jpeg(10, 100), night=True)
    take.side_effect = PictureError("no camera")
    await look.async_look()
    assert look.now() == best(jpeg(10, 100), night=True)
    assert look.as_diagnostics()["period"] == "night"
    # The page shows the day's last picture meanwhile.
    assert await look.async_sample(Period.DAY) == jpeg(120, 250)


async def test_auto_hardly_looks_next_to_a_live_night_picture(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    live = True
    take = AsyncMock(return_value=(jpeg(5, 90), True))
    look = PictureLook(
        hass,
        Settings(AUTO, AUTO),
        lambda: True,
        take,
        night_filter=True,
        night_live=lambda: live,
    )
    await look.async_look()  # nothing is known yet
    await look.async_look()
    assert take.await_count == 1
    freezer.tick(3600)
    await look.async_look()
    assert take.await_count == 2
    live = False
    await look.async_look()
    assert take.await_count == 3


async def test_auto_keeps_the_white_balance_of_the_owner(hass: HomeAssistant) -> None:
    take = AsyncMock(return_value=(jpeg(5, 90), False))
    auto = Setting(Mode.AUTO, Look(brightness=90, warmth=30, tint=-10))
    look = PictureLook(
        hass, Settings(auto, auto), lambda: False, take, night_filter=False
    )
    assert look.now() == Look(warmth=30, tint=-10)
    await look.async_look()
    found = best(jpeg(5, 90), night=False)
    assert look.now() == found.balance_like(auto.look)
    assert (look.now().warmth, look.now().brightness) == (30, found.brightness)


async def test_without_auto_there_is_hardly_a_look(hass: HomeAssistant) -> None:
    take = AsyncMock(return_value=(jpeg(5, 90), False))
    dark = False
    look = PictureLook(hass, Settings(MANUAL), lambda: dark, take, night_filter=False)
    for _ in range(3):
        await look.async_look()
    assert take.await_count == 1  # for the page
    assert look.now() == BRIGHTER
    dark = True
    assert look.now() == NEUTRAL
    look.async_start()
    look.async_stop()
    look.async_stop()


# --------------------------------------------------------------- previews ---


@pytest.fixture
def preview(
    fake_ffmpeg: Any,  # noqa: F811
    socket_enabled: None,
) -> Callable[..., Awaitable[list[str]]]:
    """Take a preview; return the filters of every ffmpeg that ran."""

    async def take(**options: Any) -> list[str]:
        pictures = CameraPicture(
            lambda: ffmpeg.Sources("rtsps://192.0.2.1/high"),
            fetch=AsyncMock(return_value=b"\xff\xd8from protect"),
            look=lambda: BRIGHTER,
            **options,
        )
        await pictures.preview(640, 360)
        runs = [args[args.index("-vf") + 1] for args in calls(fake_ffmpeg)]
        await pictures.stop()
        return runs

    return take


async def test_previews_get_the_look(
    preview: Callable[..., Awaitable[list[str]]],
) -> None:
    (filters,) = await preview()
    assert filters.endswith(",".join(BRIGHTER.filters()))


async def test_the_look_comes_after_the_days_detail(
    preview: Callable[..., Awaitable[list[str]]],
) -> None:
    scene = MagicMock(ready=True)
    scene.enhance.side_effect = lambda image: image
    night, look = await preview(dark=lambda: True, scene=lambda: scene)
    # The scene compares with what it learned: that had no look.
    assert "unsharp" not in night
    assert look.endswith(",".join(BRIGHTER.filters()))
    scene.enhance.assert_called_once()


async def test_without_detail_the_look_is_in_the_night_filter(
    preview: Callable[..., Awaitable[list[str]]],
) -> None:
    (filters,) = await preview(dark=lambda: True)
    assert ffmpeg.night_look(BRIGHTER, still=True) in filters


# --------------------------------------------------------------- the page ---


async def test_choose_on_the_page(
    hass: HomeAssistant,
    mock_client: MagicMock,
    hass_client_no_auth: ClientSessionGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await setup_entry(hass, {CONF_AUDIO_GAIN: 9.0})
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "look"})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    link = re.search(
        r'href="([^"]+)"', (result["description_placeholders"] or {})["link"]
    )
    assert link is not None
    url = link[1]
    web = await hass_client_no_auth()
    homekit = entry.runtime_data.homekit
    monkeypatch.setattr(homekit.look, "_is_dark", lambda: False)
    take = AsyncMock(return_value=(jpeg(5, 90), False))
    monkeypatch.setattr(homekit.look, "_take", take)
    corrected = AsyncMock(return_value=b"corrected")
    monkeypatch.setattr(homekit.pictures, "corrected", corrected)

    state = re.search(r"const state = (.*);", await (await web.get(url)).text())
    assert state is not None
    assert json.loads(state[1]) == {
        "settings": None,
        "period": "day",
        "nightPicture": False,
        "videoChip": False,
    }
    day, manual = f"{url}/sample/day", MANUAL.as_dict()
    assert (await web.post(day, json=manual)).status == 404  # no picture yet
    assert await (await web.get(day)).read() == jpeg(5, 90)
    night = await web.get(f"{url}/sample/night")
    assert (night.status, await night.text()) == (404, "none yet")
    assert (await web.get(f"{url}/sample/noon")).status == 404

    answer = await web.post(day, json=manual)
    assert await answer.read() == b"corrected"
    corrected.assert_awaited_with(jpeg(5, 90), BRIGHTER)
    answer = await web.post(day, json={"mode": "auto"})
    found = best(jpeg(5, 90), night=False)
    assert json.loads(answer.headers["X-Look"]) == found.as_dict()
    corrected.assert_awaited_with(jpeg(5, 90), found)
    answer = await web.post(day, json={**manual, "mode": "off"})
    assert await answer.read() == jpeg(5, 90)
    assert (await web.post(day, json={"mode": "loud"})).status == 400
    corrected.side_effect = PictureError("ffmpeg is gone")
    assert (await web.post(day, json=manual)).status == 503
    take.side_effect = PictureError("no camera")
    assert (await web.get(day)).status == 503

    for bad in ("nonsense", "{}", "[]", '{"settings": []}'):
        assert (await web.post(url, data=bad)).status == 400
    wanted = Settings(AUTO, MANUAL).as_dict()
    assert (await web.post(url, json={"settings": wanted})).status == 204
    await hass.async_block_till_done()
    assert entry.options == {CONF_AUDIO_GAIN: 9.0, CONF_PICTURE_LOOK: wanted}
    result = await flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry_settings(entry) == Settings(AUTO, MANUAL)


async def test_all_off_stores_nothing(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await setup_entry(hass, {CONF_PICTURE_LOOK: {"day": {"mode": "?"}}})
    assert entry_settings(entry) == Settings()  # damaged: ignored
    session = module.LookView()
    request = MagicMock(app={KEY_HASS: hass})
    request.json = AsyncMock(return_value={"settings": Settings().as_dict()})
    page = MagicMock(entry=entry, options={})
    page.token = ""
    session.session = MagicMock(return_value=page)  # type: ignore[method-assign]
    assert (await session.post(request, "t")).status == 204
    assert CONF_PICTURE_LOOK not in entry.options


async def test_page_needs_a_camera_and_a_running_entry(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await setup_entry(hass)
    entry.runtime_data.homekit.look = None
    with pytest.raises(HTTPServiceUnavailable):
        module._homekit(entry)
    await hass.config_entries.async_unload(entry.entry_id)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "look"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
