"""Info cards in HomeKit's pictures: drawing, texts, the page, live view."""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.unifi_access_intercom import pages as pages_module
from custom_components.unifi_access_intercom.const import (
    CONF_AUDIO_GAIN,
    CONF_NIGHT_PICTURE,
    CONF_OVERLAY,
)
from custom_components.unifi_access_intercom.day_detail import Stage
from custom_components.unifi_access_intercom.hap import ffmpeg
from custom_components.unifi_access_intercom.hap import overlay as drawing
from custom_components.unifi_access_intercom.hap.accessory import IntercomDoorbell
from custom_components.unifi_access_intercom.hap.ffmpeg import Sources
from custom_components.unifi_access_intercom.hap.night import NightView
from custom_components.unifi_access_intercom.hap.overlay import (
    Card,
    LiveLayer,
    Place,
    Placed,
    Tone,
    VideoFacts,
    View,
)
from custom_components.unifi_access_intercom.overlay import (
    InfoCards,
    Kind,
    Layout,
    entry_layout,
)

from .test_crop import picture, setup_entry
from .test_hap import HIGH, LOW, calls, fake_ffmpeg, until  # noqa: F401 - fixture
from .test_hap_live import doorbell, notes  # noqa: F401 - fixtures

CARD = Card("night", "Title", "Some text", Tone.ACTIVE, 0.5)
LAYOUT = {
    "preview": {"learning": {"x": 0.0, "y": 1.0, "scale": 1.0}},
    "live": {"clock": {"x": 1.0, "y": 0.0, "scale": 0.8}},
    "live_by_day": True,
}
LIVE_CONFIG = {
    "address": "127.0.0.1",
    "v_port": 50000,
    "a_port": 50002,
    "v_srtp_key": "vkey",
    "a_srtp_key": "akey",
    "height": 1600,
}


# ---------------------------------------------------------------- drawing ---


@pytest.mark.parametrize("size", [(640, 360), (270, 360), (960, 1280), (90, 120)])
@pytest.mark.parametrize("scale", [0.5, 1, 2.5])
def test_cards_never_leave_the_picture(size: tuple[int, int], scale: float) -> None:
    cards = [(Place(x, y, scale), CARD) for x in (0, 0.5, 1) for y in (0, 1)]
    for image, (x, y) in drawing.place_cards(cards, size):
        assert x >= 0
        assert y >= 0
        assert x + image.width <= size[0]


def test_corners_stay_corners() -> None:
    (left, at_left), (right, at_right) = drawing.place_cards(
        [(Place(0, 0), CARD), (Place(1, 1), CARD)], (640, 360)
    )
    assert at_left == (10, 10)
    assert (at_right[0] + right.width, at_right[1] + right.height) == (630, 350)
    assert left.size == right.size


def test_draws_into_a_jpeg() -> None:
    jpeg = picture()
    assert drawing.draw_on_jpeg(jpeg, []) is jpeg
    with Image.open(
        io.BytesIO(drawing.draw_on_jpeg(jpeg, [(Place(0, 0), Card("name", "A"))]))
    ) as image:
        assert image.size == (120, 160)
        pixel: Any = image.getpixel((8, 12))
        assert max(pixel) < 120  # the dark card on red
        pixel = image.getpixel((60, 150))
        assert pixel[2] > 200


@pytest.mark.parametrize(
    "bad",
    [
        {"x": 2, "y": 0, "scale": 1},
        {"x": 0, "y": 0, "scale": 9},
        {"x": float("nan"), "y": 0, "scale": 1},
        {"x": "0", "y": 0, "scale": 1},
        {"x": True, "y": 0, "scale": 1},
        {"x": 0, "y": 0},
    ],
)
def test_only_places_in_the_picture(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"not (a number|between)"):
        Place.from_dict(bad)
    with pytest.raises(ValueError, match=r"not (a number|between)"):
        Layout.from_dict({"preview": {"clock": bad}})


@pytest.mark.parametrize(
    "bad",
    [{"live": []}, {"live": {"clock": 1}}, {"live": {"no": {}}}, {"live_by_day": 1}],
)
def test_only_known_cards(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"."):
        Layout.from_dict(bad)


# ------------------------------------------------------------- live layer ---


class Pipe:
    """A StreamWriter that ends after some pictures."""

    def __init__(self, after: int, *, error: bool = False) -> None:
        self.sent: list[bytes] = []
        self._after = after
        self._error = error

    def is_closing(self) -> bool:
        return not self._error and len(self.sent) >= self._after

    def write(self, data: bytes) -> None:
        self.sent.append(data)

    async def drain(self) -> None:
        if self._error and len(self.sent) >= self._after:
            raise BrokenPipeError


@pytest.mark.parametrize("error", [True, False])
async def test_live_cards_are_drawn_for_when_they_are_seen(*, error: bool) -> None:
    asked: list[float] = []

    def cards(at: float) -> list[Placed]:
        asked.append(at)
        if at == 1003:
            msg = "no text today"
            raise RuntimeError(msg)
        return [(Place(0, 1), Card("clock", "1" if at < 1002 else "2"))]

    layer = LiveLayer(cards, (960, 1280), clock=lambda: 1000.0)
    assert await layer.async_prepare()
    assert layer.top > 1000
    assert layer.top % 2 == 0
    pipe = Pipe(4, error=error)
    # All of these are due at once: they are sent ahead.
    async with asyncio.timeout(2):
        await layer.async_feed(pipe)  # type: ignore[arg-type]
    assert asked[:5] == [1000, 1000, 1001, 1002, 1003]
    first, second, third, fourth = pipe.sent
    assert first == second != third == fourth
    with Image.open(io.BytesIO(first)) as image:
        assert image.size[0] == 960
        assert image.size[1] < 280
    assert not await LiveLayer(lambda _at: [], (960, 1280)).async_prepare()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
async def test_real_ffmpeg_lays_the_cards_over_the_video() -> None:
    layer = LiveLayer(lambda _at: [(Place(0, 1), CARD)], (960, 1280))
    assert await layer.async_prepare()
    config = {**LIVE_CONFIG, "v_srtp_key": "k", "a_srtp_key": "k"}
    video = ffmpeg.encoded_video_args(
        config, height=1280, hardware=False, night=False, layer_top=layer.top
    )
    args = ffmpeg.live_args("src", config, gain_db=0, video=video)
    # A drawn source instead of RTSP and a picture instead of the RTP output.
    start, end = args.index("src") + 1, args.index("-filter_complex")
    source = ["-f", "lavfi", "-i", "color=c=lime:size=960x1280:rate=30"]
    out = ["-frames:v", "1", "-f", "image2", "-c:v", "mjpeg", "-"]
    proc = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-loglevel", "error", *source, *args[start : end + 2], *out),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    feed = asyncio.create_task(layer.async_feed(proc.stdin))
    async with asyncio.timeout(20):
        jpeg = await proc.stdout.read()
        await proc.wait()
        await feed
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.size == (960, 1280)
        above: Any = image.getpixel((40, 600))
        card: Any = image.getpixel((40, 1130))
    assert above[1] > 200
    assert max(card) < 100


def _cards(view: View, _at: float, facts: VideoFacts | None) -> Sequence[Placed]:
    return [(Place(0, 1), Card("video", view, str(facts)))]


@pytest.mark.usefixtures("socket_enabled")
async def test_live_view_with_cards(
    doorbell: IntercomDoorbell,  # noqa: F811
    fake_ffmpeg: Path,  # noqa: F811
    notes: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dark = False
    doorbell.hooks.cards = _cards
    doorbell.hooks.night = NightView(lambda: dark, always=True)

    async def filters(height: int = 1600) -> str:
        session: dict[str, Any] = {"id": "s"}
        before = len(calls(fake_ffmpeg)) if fake_ffmpeg.exists() else 0
        assert await doorbell.start_stream(session, {**LIVE_CONFIG, "height": height})
        await until(lambda: fake_ffmpeg.exists() and len(calls(fake_ffmpeg)) > before)
        await doorbell.stop_stream(session)
        args = calls(fake_ffmpeg)[-1]
        assert args[args.index("pipe:0") + 2] == "[layered]"
        return args[args.index("-filter_complex") + 1]

    by_day = await filters()
    assert "fps=15,scale=-2:1280,format=yuv420p[v]" in by_day
    assert "hqdn3d" not in by_day
    assert "(info cards)" in notes[-1]
    assert "scale=-2:480" in await filters(360)
    dark = True
    # A Pi has no time to spare for cards on top of the night look.
    assert "scale=-2:1152" in (night := await filters())
    assert "hqdn3d" in night
    assert "(info cards) (night picture)" in notes[-1]
    doorbell.sources = Sources(HIGH, None, LOW)
    assert "scale=-2:896" in await filters()

    # Cards that cannot be drawn never cost the picture.
    monkeypatch.setattr(drawing, "place_cards", MagicMock(side_effect=OSError))
    session: dict[str, Any] = {"id": "s"}
    assert await doorbell.start_stream(session, LIVE_CONFIG)
    assert "(info cards)" not in notes[-1]
    await doorbell.stop_stream(session)


async def test_by_day_only_if_wanted() -> None:
    view = NightView(lambda: False)
    assert not view.claim("a")
    view = NightView(lambda: True, night=False, always=True)
    assert not view.dark
    assert view.claim("a")
    assert not view.claim("b")
    view.failed("a")
    assert view.paused
    assert not view.claim("a")


async def test_previews_get_cards_last(
    doorbell: IntercomDoorbell,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doorbell, "_run_image", AsyncMock(return_value=picture()))
    monkeypatch.setattr(doorbell.recorder.prebuffer, "rate", lambda: (30, 6000.0))
    seen: list[Any] = []

    def cards(view: View, at: float, facts: VideoFacts | None) -> Sequence[Placed]:
        seen.append((view, facts))
        return [(Place(0, 0), CARD)]

    doorbell.hooks.cards = cards
    size = {"image-width": 640, "image-height": 360}
    assert await doorbell.async_get_snapshot(size) != picture()
    assert seen == [(View.PREVIEW, VideoFacts(30, kbps=6000.0))]
    # The scene learns from pictures without cards.
    assert (await doorbell.async_take_picture(960))[0] == picture()
    doorbell._images.clear()
    doorbell.hooks.cards = MagicMock(side_effect=RuntimeError)
    assert await doorbell.async_get_snapshot(size) == picture()


# ------------------------------------------------------------------ texts ---


def _homekit(entry: MockConfigEntry, **scene: Any) -> MagicMock:
    stage = scene.pop("stage", Stage.LEARNING)
    detail = MagicMock(stage=stage, scene=MagicMock(**scene))
    homekit = MagicMock(day_detail=detail, night=MagicMock(paused=False))
    entry.runtime_data.homekit = homekit
    return homekit


async def test_what_the_cards_say(hass: HomeAssistant, mock_client: MagicMock) -> None:
    entry = await setup_entry(hass, {CONF_OVERLAY: LAYOUT})
    await hass.config.async_set_time_zone("Europe/Berlin")
    at = 1797891360.0  # 2026-12-21 22:16 UTC
    cards = InfoCards(hass, entry)

    def learning(info: InfoCards = cards) -> Card:
        card = info.card(Kind.LEARNING, at, None)
        assert card is not None
        return card

    assert learning() == Card("night", "Night picture", "Turned off")
    homekit = _homekit(entry, days=9, nights=1, share=0.526)
    assert learning() == Card(
        "night", "Night preview", "Learning: day 5/5, night 1/2", Tone.ACTIVE, 0.53
    )
    homekit.day_detail.stage = Stage.COMPLETE
    assert learning().tone is Tone.GOOD
    homekit.day_detail.stage = Stage.VIEW_CHANGED
    assert learning() == Card(
        "warning", "Night preview", "The view has changed", Tone.WARNING
    )
    homekit.night.paused = True
    assert learning().text == "Paused in live view"

    assert cards.card(Kind.CLOCK, at, None) == Card("clock", "23:16", "Mon 21 Dec")
    assert cards.card(Kind.NAME, at, None) == Card("name", "Front Door")
    assert cards.card(Kind.VIDEO, at, None) is None
    facts = VideoFacts(15, (960, 1280), 6120)
    video = cards.card(Kind.VIDEO, at, facts)
    assert video == Card("video", "Video", "960 × 1280, 15 fps, 6.1 Mbit/s")  # noqa: RUF001

    hass.config.language = "de"
    german = InfoCards(hass, entry)
    homekit.night.paused = False
    homekit.day_detail.stage = Stage.IMPROVING
    assert learning(german).text == "Aktiv, wird noch besser"
    assert german.card(Kind.CLOCK, at, None) == Card("clock", "23:16", "Mo. 21. Dez.")
    assert [c.icon for _, c in german.cards(View.LIVE, at, None)] == ["clock"]
    assert [c.icon for _, c in german.cards(View.PREVIEW, at, None)] == ["night"]


async def test_damaged_layout_means_no_cards(
    hass: HomeAssistant, mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await setup_entry(hass, {CONF_OVERLAY: {"live": {"clock": {}}}})
    assert entry_layout(entry).empty
    assert "Ignoring the stored info cards" in caplog.text
    assert not Layout.from_dict({"live_by_day": True}).encodes_by_day
    assert Layout.from_dict(LAYOUT).encodes_by_day
    assert Layout.from_dict(LAYOUT).as_dict() == LAYOUT


# --------------------------------------------------------------- the page ---


async def test_place_on_the_page(
    hass: HomeAssistant,
    mock_client: MagicMock,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    entry = await setup_entry(hass, {CONF_AUDIO_GAIN: 9.0, CONF_NIGHT_PICTURE: True})
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "overlay"})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "overlay_page"
    placeholders = result["description_placeholders"] or {}
    link = re.search(r'href="([^"]+)"', placeholders["link"])
    assert link is not None
    url = link[1]
    web = await hass_client_no_auth()

    page = await (await web.get(url)).text()
    state = re.search(r"const state = (.*);", page)
    assert state is not None
    assert json.loads(state[1]) == {
        "layout": None,
        "crop": None,
        "night": True,
        "scale": [0.5, 2.5],
        "unit": 4,
    }
    with patch.object(
        pages_module, "async_get_stream_image", AsyncMock(return_value=picture())
    ):
        assert await (await web.get(f"{url}/image")).read() == picture()
    for view in View:
        for kind in Kind:
            card = await web.get(f"{url}/card/{view}/{kind}")
            assert card.headers["Content-Type"] == "image/png"
    assert (await web.get(f"{url}/card/live/nonsense")).status == 404
    # The token opens this page only.
    assert (await web.get(url.replace("/overlay/", "/crop/"))).status == 404

    for bad in ("nonsense", "{}", json.dumps({"overlay": {"live": {"no": {}}}})):
        assert (await web.post(url, data=bad)).status == 400
    assert (await web.post(url, json={"overlay": LAYOUT})).status == 204
    assert entry.options[CONF_OVERLAY] == LAYOUT
    assert entry.options[CONF_AUDIO_GAIN] == 9.0
    await hass.async_block_till_done()
    result = await flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_OVERLAY] == LAYOUT
    assert (await web.get(f"{url}/card/live/clock")).status == 404


async def test_page_needs_a_running_entry(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await setup_entry(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "overlay"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
