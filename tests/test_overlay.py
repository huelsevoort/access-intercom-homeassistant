"""Info cards in HomeKit's pictures: drawing, texts, the page, live view."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from itertools import pairwise
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.unifi_access_intercom import overlay as module
from custom_components.unifi_access_intercom import pages as pages_module
from custom_components.unifi_access_intercom.const import (
    CONF_AUDIO_GAIN,
    CONF_NIGHT_PICTURE,
    CONF_OVERLAY,
)
from custom_components.unifi_access_intercom.day_detail import Stage
from custom_components.unifi_access_intercom.hap import ffmpeg
from custom_components.unifi_access_intercom.hap import overlay as drawing
from custom_components.unifi_access_intercom.hap.chip import Messages
from custom_components.unifi_access_intercom.hap.encoder_slot import EncoderSlot, Making
from custom_components.unifi_access_intercom.hap.overlay import (
    Card,
    ChipLayer,
    LiveLayer,
    Place,
    Placed,
    Tone,
    VideoFacts,
    View,
    card_bands,
)
from custom_components.unifi_access_intercom.overlay import (
    InfoCards,
    Kind,
    Layout,
    entry_layout,
)

from .test_crop import picture, setup_entry
from .test_hap import (  # noqa: F401 - fixture
    HIGH,
    LOW,
    MEDIUM,
    calls,
    fake_ffmpeg,
    until,
)

CARD = Card("night", "Title", "Some text", Tone.ACTIVE, 0.5)
DIAL = Card("dial", "Title", "30 fps", Tone.ACTIVE, dial=True, room="99 fps, 9999")
BLUE = drawing.TILES[Tone.ACTIVE]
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
    [
        {"live": []},
        {"live": {"clock": 1}},
        {"live": {"no": {}}},
        {"live_by_day": 1},
        # A preview does not move.
        {"preview": {"flow": {"x": 0, "y": 0, "scale": 1}}},
    ],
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
    [band] = layer.bands
    assert band.top > 1000
    pipe = Pipe(4, error=error)
    # All of these are due at once: they are sent ahead.
    async with asyncio.timeout(2):
        await layer.async_feed(pipe)  # type: ignore[arg-type]
    assert asked[:5] == [1000, 1000, 1001, 1002, 1003]
    first, second, third, fourth = pipe.sent
    assert first == second != third == fourth
    with Image.open(io.BytesIO(first)) as image:
        assert image.size == (960, band.height)
        assert image.size[1] < 280
    assert not await LiveLayer(lambda _at: [], (960, 1280)).async_prepare()


@pytest.mark.parametrize("size", [(360, 480), (768, 1024), (960, 1280)])
@pytest.mark.parametrize("text", ["", "a text much too long for the picture " * 3])
@pytest.mark.parametrize("scale", [0.5, 1.15, 2.5])
def test_every_card_is_in_a_band(
    size: tuple[int, int], text: str, scale: float
) -> None:
    places = [Place(0, y / 7, scale) for y in range(8)]
    for some in (places, places[::3], places[-1:]):
        bands = card_bands(some, size)
        assert all(band.top % 2 == band.height % 2 == 0 for band in bands)
        assert all(a.top + a.height < b.top for a, b in pairwise(bands))
        assert bands[-1].top + bands[-1].height <= size[1]
        card = Card("clock", "1", text)
        for image, (_, y) in drawing.place_cards([(p, card) for p in some], size):
            assert any(
                band.top <= y and y + image.height <= band.top + band.height
                for band in bands
            )


def _read(data: bytes, height: int) -> Any:
    """Return what ``chip.py`` is told for a size."""
    source, target = os.pipe()
    os.set_blocking(target, False)
    messages = []
    with os.fdopen(source, "rb", 0) as pipe:
        reader = Messages(pipe)
        for start in range(0, len(data), 1 << 16):
            os.write(target, data[start : start + (1 << 16)])
            reader.read()
        messages += list(reader)
    os.close(target)
    ((told, message),) = messages
    assert told == height
    return message


async def test_chip_gets_the_cards_only_when_they_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter(range(100))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def cards(_at: float) -> list[Placed]:
        second = next(times)
        # Odd corners: the chip's colours have half the resolution.
        spots = [(Place(0.5, 0.501), Card("clock", str(second // 5)))]
        return spots if second < 10 else []

    layer = ChipLayer(cards, (1200, 1600))
    assert await layer.async_prepare()
    pipe = Pipe(3)
    async with asyncio.timeout(5):
        await layer.async_feed(pipe)  # type: ignore[arg-type]
    shown = [_read(data, 1600) for data in pipe.sent]
    assert [len(cards or ()) for cards in shown] == [1, 1, 0]
    assert shown[0]
    [first] = shown[0]
    assert not any(value % 2 for value in first[:4])
    image = Image.frombytes("RGBA", (first.width, first.height), first.rgba)
    [(drawn, at)] = drawing.place_cards(
        [(Place(0.5, 0.501), Card("clock", "0"))], (1200, 1600)
    )
    assert at[1] % 2 == 1
    assert image.getpixel((40, 41)) == drawn.getpixel((40 - at[0] % 2, 40))


@pytest.mark.parametrize("place", [Place(1, 0.5, 0.8), Place(0.3, 0.2), Place(0, 1, 3)])
async def test_the_dial_is_where_the_card_has_it(
    monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    size = (960, 1280)
    texts = iter(["30 fps", "30 fps", "30 fps, 12"])

    def cards(_at: float) -> list[Placed]:
        clock = (Place(0, 0), Card("clock", "1"))
        return [clock, (place, replace(DIAL, text=next(texts)))]

    layer = ChipLayer(cards, size)
    assert await layer.async_prepare()
    pipe = Pipe(3)
    async with asyncio.timeout(5):
        await layer.async_feed(pipe)  # type: ignore[arg-type]
    # The first picture of the video waits for the cards, but not for the dial.
    first, turning, second = pipe.sent
    dial = _read(turning, size[1])
    assert len(dial.turns) == drawing.TURNS
    assert not any(value % 2 for value in dial[:3])
    for data in (first, second):
        shown = _read(data, size[1])[1]
        image = Image.frombytes("RGBA", (shown.width, shown.height), shown.rgba)
        # The corners of the dial are tile, on the card as well.
        for x in (0, dial.size - 1):
            for y in (0, dial.size - 1):
                at = dial.x + x - shown.x, dial.y + y - shown.y
                assert image.getpixel(at) == BLUE


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
async def test_real_ffmpeg_turns_the_dial() -> None:
    layer = LiveLayer(lambda _at: [(Place(1, 0.5), DIAL)], (960, 1280))
    assert await layer.async_prepare()
    assert layer.dial
    assert layer.sheet
    x, y, size = layer.dial[:3]
    config = {**LIVE_CONFIG, "v_srtp_key": "k", "a_srtp_key": "k"}
    video = ffmpeg.encoded_video_args(
        *(config,),
        height=1280,
        hardware=False,
        night=True,
        bands=layer.bands,
        sheet=layer.sheet,
    )
    fps = ffmpeg.NIGHT_FPS
    out = ["-frames:v", str(fps + 1), "-f", "rawvideo", "-pix_fmt", "gray", "-c:v"]
    raw = await _run_ffmpeg(layer, config, video, [*out, "rawvideo", "-"])
    pictures = np.frombuffer(raw, np.uint8).reshape(-1, 1280, 960)
    dials = pictures[:, y : y + size, x : x + size].astype(int)
    assert len(dials) == fps + 1
    # Each picture has a turn of its own, and after a second it starts again.
    turns = drawing.dial_turns(size, BLUE)
    grey = [np.asarray(Image.fromarray(turn).convert("L"), int) for turn in turns]
    away = [[np.abs(dial - turn).mean() for turn in grey] for dial in dials]
    assert [int(np.argmin(row)) for row in away] == [
        *(i * drawing.TURNS // fps for i in range(fps)),
        0,
    ]


async def _run_ffmpeg(
    layer: LiveLayer, config: dict[str, Any], video: list[str], out: list[str]
) -> bytes:
    """Put a drawn source in for RTSP, and ``out`` for the RTP output."""
    args = ffmpeg.live_args("src", config, gain_db=0, video=video)
    start, end = args.index("src") + 1, args.index("-filter_complex")
    source = ["-f", "lavfi", "-i", "color=c=lime:size=960x1280:rate=30"]
    proc = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-loglevel", "error", *source, *args[start : end + 2], *out),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    feed = asyncio.create_task(layer.async_feed(proc.stdin))
    async with asyncio.timeout(20):
        data = await proc.stdout.read()
        await proc.wait()
        await feed
    return data


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
async def test_real_ffmpeg_lays_the_cards_over_the_video() -> None:
    # One above and one below; between them the video stays as it is.
    layer = LiveLayer(
        lambda _at: [(Place(0, 1), CARD), (Place(1, 0.1), CARD)], (960, 1280)
    )
    assert await layer.async_prepare()
    assert len(layer.bands) == 2
    config = {**LIVE_CONFIG, "v_srtp_key": "k", "a_srtp_key": "k"}
    video = ffmpeg.encoded_video_args(
        config, height=1280, hardware=False, night=False, bands=layer.bands
    )
    out = ["-frames:v", "1", "-f", "image2", "-c:v", "mjpeg", "-"]
    jpeg = await _run_ffmpeg(layer, config, video, out)
    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.size == (960, 1280)
        pixels: list[Any] = [
            image.getpixel(at) for at in ((40, 600), (40, 1130), (900, 180), (40, 180))
        ]
    between, below, above, beside = pixels
    assert max(below) < 100
    assert max(above) < 100
    assert between[1] > 200
    assert beside[1] > 200


async def test_by_day_only_if_wanted() -> None:
    view = EncoderSlot(lambda: False)
    assert view.claim("a") is Making.COPY
    view = EncoderSlot(lambda: True, night=False, always=True)
    assert not view.dark
    assert view.claim("a") is Making.CARDS
    assert view.claim("b") is Making.COPY
    view.failed("a")
    assert view.paused
    assert view.claim("a") is Making.COPY


# ------------------------------------------------------------------ texts ---


def _homekit(entry: MockConfigEntry, **scene: Any) -> MagicMock:
    stage = scene.pop("stage", Stage.LEARNING)
    detail = MagicMock(stage=stage, scene=MagicMock(**scene))
    homekit = MagicMock(day_detail=detail, encoder=MagicMock(paused=False))
    entry.runtime_data.homekit = homekit
    return homekit


@pytest.mark.parametrize(
    ("language", "text"),
    [("en", "Shown on 2 devices"), ("de", "Auf 2 Geräten zu sehen")],
)
async def test_what_one_of_several_devices_asked_for_is_not_shown_to_all(
    hass: HomeAssistant, mock_client: MagicMock, language: str, text: str
) -> None:
    entry = await setup_entry(hass, {CONF_OVERLAY: LAYOUT})
    hass.config.language = language
    facts = VideoFacts(30, (1200, 1600), channel="high", viewers=2)
    video = InfoCards(hass, entry).card(Kind.VIDEO, 0, facts)
    assert video is not None
    assert (video.title, video.more) == ("Video: High", text)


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
    homekit.encoder.paused = True
    assert learning().text == "Paused in live view"

    assert cards.card(Kind.CLOCK, at, None) == Card("clock", "23:16", "Mon 21 Dec")
    assert cards.card(Kind.NAME, at, None) == Card("name", "Front Door")
    assert cards.card(Kind.VIDEO, at, None) is None
    facts = VideoFacts(15, (960, 1280), 6120)
    video = cards.card(Kind.VIDEO, at, facts)
    assert video == Card("video", "Video", "960 × 1280, 15 fps, 6.1 Mbit/s")  # noqa: RUF001
    video = cards.card(Kind.VIDEO, at, replace(facts, channel="medium", kbps=None))
    assert video == Card("video", "Video: Medium", "960 × 1280, 15 fps")  # noqa: RUF001
    asked = replace(facts, asked=(1280, 720), connection="home", quality="auto")
    video = cards.card(Kind.VIDEO, at, asked)
    assert video is not None
    assert video.more == "At home: Automatic, asked for 1280 × 720"  # noqa: RUF001
    assert cards.card(Kind.FLOW, at, None) is None
    flow = cards.card(Kind.FLOW, at, facts)
    assert flow is not None
    assert (flow.text, flow.more, flow.dial) == ("15 fps", "", True)

    hass.config.language = "de"
    german = InfoCards(hass, entry)
    homekit.encoder.paused = False
    homekit.day_detail.stage = Stage.IMPROVING
    assert learning(german).text == "Aktiv, wird noch besser"
    video = german.card(
        Kind.VIDEO, at, replace(asked, connection="away", quality="high")
    )
    assert video is not None
    assert video.more == "Unterwegs: High, angefragt 1280 × 720"  # noqa: RUF001
    for missing in (0, 412):
        flow = german.card(Kind.FLOW, at, replace(facts, missing=missing, lost=3))
        assert flow is not None
        assert flow.text == f"15 fps, {missing} Bilder fehlen"
        assert flow.more == "3 Pakete verloren"
        assert flow.room == "99 fps, 9999 Bilder fehlen"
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
        "chip": False,
        "scale": [0.5, 2.5],
        "unit": 4,
    }
    with patch.object(
        pages_module, "async_get_stream_image", AsyncMock(return_value=picture())
    ):
        assert await (await web.get(f"{url}/image")).read() == picture()
    for view in View:
        for kind in Kind:
            if (view, kind) == (View.PREVIEW, Kind.FLOW):
                continue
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


async def test_page_knows_the_video_chip(
    hass: HomeAssistant,
    mock_client: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not needed so far: it is enough that there is one.
    entry = await setup_entry(hass, {CONF_NIGHT_PICTURE: True})
    monkeypatch.setattr(module, "present", lambda: True)
    assert await module._async_has_chip(hass, entry)
    homekit = _homekit(entry)
    homekit.encoder.chip = False
    assert await module._async_has_chip(hass, entry)
    # Cards by day are on: what counts is whether it worked.
    hass.config_entries.async_update_entry(entry, options={CONF_OVERLAY: LAYOUT})
    assert not await module._async_has_chip(hass, entry)
    homekit.encoder.chip = True
    assert await module._async_has_chip(hass, entry)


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
