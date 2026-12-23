"""Still pictures of the Intercom's camera, asked for the way doorbells, Home
Assistant and the night learning do."""

from __future__ import annotations

import asyncio
import io
import shutil
import subprocess
from collections.abc import AsyncGenerator, Callable, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from custom_components.unifi_access_intercom.hap import camera_picture as module
from custom_components.unifi_access_intercom.hap import ffmpeg
from custom_components.unifi_access_intercom.hap.camera_picture import (
    CameraPicture,
    NothingAtHandError,
    PictureError,
)
from custom_components.unifi_access_intercom.hap.crop import Crop
from custom_components.unifi_access_intercom.hap.ffmpeg import Sources
from custom_components.unifi_access_intercom.hap.overlay import (
    Place,
    Placed,
    VideoFacts,
    View,
)
from custom_components.unifi_access_intercom.hap.prebuffer import (
    TsPrebuffer,
    pictures_in,
)
from custom_components.unifi_access_intercom.protect import ProtectError

from .test_crop import CROP, is_green, picture
from .test_hap import (
    HIGH,
    KEY,
    LOW,
    MEDIUM,
    NEXT,
    PAT,
    PMT,
    Clock,
    calls,
    fake_ffmpeg,
    until,
)
from .test_overlay import CARD

__all__ = ["fake_ffmpeg"]

pytestmark = pytest.mark.usefixtures("socket_enabled", "fake_ffmpeg")

FAKE = b"\xff\xd8fake-jpeg\xff\xd9"
PROTECT = b"\xff\xd8from protect"

type Make = Callable[..., CameraPicture]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def buffer(clock: Clock) -> TsPrebuffer:
    """A video buffer that is running but still empty."""
    buffer = TsPrebuffer(HIGH, keep_s=30, clock=clock)
    buffer.feed(PAT + PMT)
    return buffer


@pytest.fixture
async def make(clock: Clock, buffer: TsPrebuffer) -> AsyncGenerator[Make]:
    made: list[CameraPicture] = []

    def build(**options: Any) -> CameraPicture:
        pictures = CameraPicture(
            lambda: Sources(HIGH, MEDIUM, LOW),
            **{"prebuffer": buffer, "clock": clock, **options},
        )
        made.append(pictures)
        return pictures

    yield build
    for pictures in made:
        await pictures.stop()


def look(args: list[str]) -> str:
    return args[args.index("-vf") + 1]


# ---------------------------------------------------------------- sharing ---


async def test_equal_wishes_share_one_picture(
    make: Make, clock: Clock, fake_ffmpeg: Path
) -> None:
    pictures = make()
    # After a Ring every iPhone asks, at two doorbells of the same camera.
    previews = await asyncio.gather(*(pictures.preview(640, 360) for _ in "1234"))
    assert {p.image for p in previews} == {FAKE}
    clock.now += 1
    await pictures.preview(640, 360)
    assert len(calls(fake_ffmpeg)) == 1
    await pictures.preview(640, 480)
    clock.now += 1
    await pictures.preview(640, 360)
    assert len(calls(fake_ffmpeg)) == 3
    assert pictures.status.as_dict() == {
        "made": 3,
        "failed": 0,
        "quick": 0,
        "sources": {"stream": 3},
        "rings": 0,
        "protect_s": None,
        "protect_error": None,
        "plain_previews": {
            "count": 3,
            "average_s": 0,
            "longest_s": 0,
            "longest_wait_s": 0,
            "late": 0,
        },
        "night_previews": module.Durations().as_dict(),
    }
    for height in range(200, 210):
        await pictures.preview(640, height)
    assert len(pictures._kept) == module.KEPT


async def test_live_night_picture_goes_before_new_previews(
    make: Make, clock: Clock, fake_ffmpeg: Path
) -> None:
    watched = True
    pictures = make(night_live=lambda: watched)
    await pictures.preview(640, 360)
    clock.now += 29
    assert not (await pictures.preview(640, 360)).stale
    assert len(calls(fake_ffmpeg)) == 1
    # The visitor has to be in it all the same.
    pictures.ring()
    await pictures.preview(640, 360)
    assert len(calls(fake_ffmpeg)) == 2
    clock.now += 31
    await pictures.preview(640, 360)
    assert len(calls(fake_ffmpeg)) == 3
    watched = False
    clock.now += 3
    await pictures.preview(640, 360)
    assert len(calls(fake_ffmpeg)) == 4


async def test_an_older_picture_is_better_than_none(
    make: Make, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    pictures = make()
    await pictures.preview(640, 360)
    clock.now += 60
    monkeypatch.setattr(module, "ANSWER_S", 0.1)
    monkeypatch.setenv("FAKE_FFMPEG_IMAGE_S", "0.4")
    assert await pictures.preview(640, 360) == (FAKE, True)
    # The new one is still made, and there next time.
    await until(lambda: pictures.status.made == 2)
    assert await pictures.preview(640, 360) == (FAKE, False)
    clock.now += module.STALE_S
    monkeypatch.setattr(module, "QUICK_AFTER_S", 0.05)
    with pytest.raises(PictureError, match="it takes over"):
        await pictures.preview(640, 360)


async def test_no_picture_says_why(make: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    pictures = make()
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "image2")
    with pytest.raises(PictureError, match="ffmpeg made none"):
        await pictures.preview(640, 360)
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2")
    monkeypatch.setattr(module, "FFMPEG_TIMEOUT", 0.2)
    with pytest.raises(PictureError, match="took over"):
        await pictures.preview(640, 360)
    with pytest.raises(PictureError, match="did not start"):
        await make(ffmpeg="/nonexistent/ffmpeg").to_learn_from(960)
    assert pictures.status.failed == 2


async def test_stopping_ends_what_is_being_made(
    make: Make, monkeypatch: pytest.MonkeyPatch, fake_ffmpeg: Path
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2")
    pictures = make()
    asked = [
        asyncio.create_task(pictures.preview(640, 360)),
        asyncio.create_task(pictures.to_learn_from(960)),
        asyncio.create_task(pictures.to_learn_from(960)),  # still waits
    ]
    await until(lambda: len(calls(fake_ffmpeg)) == 2)
    await pictures.stop()
    for error in await asyncio.gather(*asked, return_exceptions=True):
        assert isinstance(error, PictureError)
        assert "stopped" in str(error)
    assert pictures.status.failed == 0
    pictures.ring()
    for ask in (pictures.preview(640, 360), pictures.plain()):
        with pytest.raises(PictureError, match="stopped"):
            await ask


async def test_two_at_once_and_apple_home_first(
    make: Make, buffer: TsPrebuffer, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer.feed(KEY + NEXT)
    pictures = make()
    running: list[list[str]] = []
    now = most = 0
    go_on = asyncio.Semaphore(0)

    async def run(args: list[str], data: bytes | None) -> bytes:
        nonlocal now, most
        running.append(args)
        now += 1
        most = max(most, now)
        await go_on.acquire()
        now -= 1
        return FAKE

    monkeypatch.setattr(pictures, "_run", run)
    asked = [
        asyncio.create_task(ask)
        for ask in (
            pictures.to_learn_from(101),
            pictures.to_learn_from(102),
            pictures.to_learn_from(103),
            pictures.plain(),
            pictures.preview(640, 360),
        )
    ]
    for _ in asked:
        await asyncio.sleep(0.01)
        go_on.release()
    await asyncio.gather(*asked)
    assert most == 2
    assert [look(args).split(":")[1] for args in running[:2]] == ["101", "102"]
    assert "360" in look(running[2])
    assert "1600" in look(running[3])
    assert "103" in look(running[4])


async def test_giving_up_in_the_queue_loses_no_place() -> None:
    places = module._Places(1)
    order = module._Order.LEARNING

    async def take() -> None:
        async with places.take(order):
            pass

    async with places.take(order):
        early, late = asyncio.create_task(take()), asyncio.create_task(take())
        await asyncio.sleep(0)
        early.cancel()
        await asyncio.sleep(0)
    # ``late`` has the place, but goes away before it notices.
    late.cancel()
    await asyncio.gather(early, late, return_exceptions=True)
    await asyncio.wait_for(take(), 1)


# ---------------------------------------------------------------- sources ---


async def test_buffer_then_protect_then_stream(
    make: Make, clock: Clock, buffer: TsPrebuffer, fake_ffmpeg: Path
) -> None:
    fetch = AsyncMock(return_value=PROTECT)
    pictures = make(fetch=fetch)
    await pictures.preview(480, 480)
    assert "mjpeg" in calls(fake_ffmpeg)[-1][:6]
    fetch.side_effect = RuntimeError("offline")
    clock.now += 5
    await pictures.preview(480, 480)
    # The medium channel has the 1280 lines that a sharp preview gets.
    assert MEDIUM in calls(fake_ffmpeg)[-1]
    assert pictures.status.protect_error == "RuntimeError"
    fetch.reset_mock()
    buffer.feed(KEY + NEXT)
    clock.now += 5
    await pictures.preview(480, 480)
    assert "mpegts" in calls(fake_ffmpeg)[-1]
    fetch.assert_not_awaited()
    assert pictures.status.sources == {"protect": 1, "stream": 1, "buffer": 1}


async def test_small_picture_from_protect_only_instead_of_a_stream(
    make: Make, clock: Clock, buffer: TsPrebuffer, fake_ffmpeg: Path
) -> None:
    small = AsyncMock(return_value=PROTECT)
    fetch = AsyncMock(side_effect=ProtectError("only small pictures"))
    pictures = make(fetch=fetch, fetch_small=small)
    pictures.ring()
    await pictures.preview(640, 360)
    assert pictures.status.sources == {"protect_small": 1}
    assert pictures.status.protect_error is None
    # Whoever learns from it or has a stream of their own needs a big one.
    with pytest.raises(NothingAtHandError):
        await pictures.plain()
    await pictures.to_learn_from(480)
    assert pictures.status.sources == {"protect_small": 1, "stream": 1}
    # The buffer is sharper.
    clock.now += 3
    buffer.feed(KEY + NEXT * 6)
    clock.now += 0.5
    pictures.ring()
    await until(lambda: pictures.status.made == 3)
    assert pictures.status.sources["buffer_now"] == 1
    small.assert_awaited_once()


async def test_plain_picture_never_opens_a_stream(
    make: Make, clock: Clock, buffer: TsPrebuffer, fake_ffmpeg: Path
) -> None:
    with pytest.raises(NothingAtHandError):
        await make(prebuffer=None).plain()
    pictures = make(fetch=AsyncMock(return_value=picture()))
    assert await pictures.plain() == picture()
    assert is_green(await pictures.plain(Crop.from_dict(CROP)))
    assert calls(fake_ffmpeg) == []
    clock.now += 5
    buffer.feed(KEY + NEXT)
    assert await pictures.plain() == FAKE
    assert look(calls(fake_ffmpeg)[0]) == "scale=-2:1600"
    assert pictures.status.failed == 0


async def test_protect_that_hangs_is_not_waited_for(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "FETCH_TIMEOUT", 0.01)

    async def hang() -> bytes:
        await asyncio.sleep(60)
        return PROTECT

    pictures = make(fetch=hang)
    with pytest.raises(NothingAtHandError):
        await pictures.plain()
    assert pictures.status.protect_error == "TimeoutError"


# ------------------------------------------------------------ after a Ring ---


async def test_after_a_ring_the_visitor_is_in_the_picture(
    make: Make, clock: Clock, buffer: TsPrebuffer, fake_ffmpeg: Path
) -> None:
    fetch = AsyncMock(return_value=PROTECT)
    pictures = make(fetch=fetch)
    buffer.feed(KEY + NEXT)
    await pictures.preview(640, 360)
    await pictures.plain()
    clock.now += 1
    # The keyframe is from before the Ring, and so are the fresh pictures.
    pictures.ring()
    await until(lambda: pictures.status.sources["protect"] == 1)
    assert await pictures.plain() == PROTECT
    assert (pictures.status.rings, pictures.status.protect_s) == (1, 0)
    assert pictures.status.protect_error is None
    # Without Protect the video is decoded up to now.
    fetch.side_effect = ProtectError("192.0.2.1 is gone", kind="ClientError")
    clock.now += 3
    buffer.feed(NEXT * 6)
    await pictures.preview(640, 360)
    assert look(calls(fake_ffmpeg)[-1]).startswith("select='gte(n,5)',")
    assert pictures.status.sources["buffer_now"] == 1
    assert pictures.status.protect_error == "ClientError"
    # Unless it ended before the Ring: then only the stream itself is left.
    clock.now += module.NOW_S + 1
    await pictures.preview(640, 360)
    assert HIGH in calls(fake_ffmpeg)[-1]
    # A keyframe from after the Ring is as good as ever.
    buffer.feed(KEY + NEXT)
    clock.now += 2
    await pictures.preview(640, 360)
    assert "mpegts" in calls(fake_ffmpeg)[-1]
    assert "select" not in look(calls(fake_ffmpeg)[-1])


async def test_a_ring_does_not_wait_for_an_older_picture(
    make: Make, clock: Clock, fake_ffmpeg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pictures = make()
    pictures.ring()  # nobody asked for a picture yet
    await asyncio.sleep(0)
    assert not pictures._making
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2")
    before = asyncio.create_task(pictures.preview(640, 360))
    await until(lambda: calls(fake_ffmpeg))
    monkeypatch.delenv("FAKE_FFMPEG_HANG")
    clock.now += 1
    pictures.ring()
    assert await pictures.preview(640, 360) == (FAKE, False)
    assert not before.done()
    await pictures.stop()
    with pytest.raises(PictureError, match="stopped"):
        await before


@pytest.mark.parametrize("fails", [True, False])
async def test_quick_picture_when_the_night_look_takes_too_long(
    make: Make,
    clock: Clock,
    buffer: TsPrebuffer,
    fake_ffmpeg: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fails: bool,
) -> None:
    monkeypatch.setattr(module, "QUICK_AFTER_S", 0.2)
    monkeypatch.setattr(module, "ANSWER_S", 1)
    pictures = make(dark=lambda: True)
    buffer.feed(KEY + NEXT)
    clock.now += 3
    buffer.feed(NEXT)
    await pictures.preview(640, 360)
    assert "image2pipe" in calls(fake_ffmpeg)[-1]
    clock.now += 1
    if fails:
        run = pictures._run

        async def no_filter(args: list[str], data: bytes | None) -> bytes:
            if data is None or "image2pipe" in args:
                msg = "no filter"
                raise PictureError(msg)
            return await run(args, data)

        monkeypatch.setattr(pictures, "_run", no_filter)
    else:
        monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2pipe")
    pictures.ring()
    assert await pictures.preview(640, 360) == (FAKE, False)
    assert "image2" in calls(fake_ffmpeg)[-1]
    if not fails:
        assert pictures.status.quick == 1


async def test_quick_picture_when_there_is_no_older_one(
    make: Make,
    clock: Clock,
    buffer: TsPrebuffer,
    fake_ffmpeg: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody rang, the last picture is long ago and the Pi is busy."""
    monkeypatch.setattr(module, "QUICK_AFTER_S", 0.2)
    monkeypatch.setattr(module, "ANSWER_S", 1)
    pictures = make(dark=lambda: True)
    buffer.feed(KEY + NEXT)
    clock.now += 3
    buffer.feed(NEXT)
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2pipe")
    assert await pictures.preview(640, 360) == (FAKE, False)
    assert "image2" in calls(fake_ffmpeg)[-1]
    assert pictures.status.quick == 1


async def test_a_night_picture_is_worth_waiting_for(
    make: Make, clock: Clock, buffer: TsPrebuffer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The quick one is almost black, and there is still time."""
    monkeypatch.setattr(module, "QUICK_AFTER_S", 0.1)
    pictures = make(dark=lambda: True)
    buffer.feed(KEY + NEXT)
    clock.now += 3
    buffer.feed(NEXT)

    async def run(args: list[str], _data: bytes | None) -> bytes:
        if "image2pipe" not in args:
            return b"black"
        await until(lambda: pictures.status.quick)
        return b"night"

    monkeypatch.setattr(pictures, "_run", run)
    assert await pictures.preview(640, 360) == (b"night", False)
    assert pictures.status.quick == 1


async def test_how_long_night_previews_take(
    make: Make, clock: Clock, buffer: TsPrebuffer, monkeypatch: pytest.MonkeyPatch
) -> None:
    pictures = make(dark=lambda: True)
    buffer.feed(KEY + NEXT)
    clock.now += 3
    buffer.feed(NEXT)
    run = pictures._run

    async def slow(args: list[str], data: bytes | None) -> bytes:
        clock.now += 5
        return await run(args, data)

    monkeypatch.setattr(pictures, "_run", slow)
    await pictures.preview(640, 360)
    assert pictures.status.plain_previews.count == 0
    assert pictures.status.night_previews.as_dict() == {
        "count": 1,
        "average_s": 5,
        "longest_s": 5,
        "longest_wait_s": 0,
        "late": 1,
    }


async def test_nothing_from_before_the_ring_even_if_all_fails(
    make: Make, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    monkeypatch.setattr(module, "QUICK_AFTER_S", 0.01)
    pictures = make(dark=lambda: True)
    await pictures.preview(640, 360)
    clock.now += 1
    pictures.ring()
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "image2,image2pipe")
    with pytest.raises(PictureError, match="ffmpeg made none"):
        await pictures.preview(640, 360)


# ------------------------------------------------------------------ looks ---


async def test_preview_is_cut_from_a_big_enough_channel(
    make: Make, fake_ffmpeg: Path
) -> None:
    await make().preview(640, 360)
    crop = Crop.from_dict({**CROP, "height": 0.4})
    await make(crop=lambda: crop).preview(640, 360)
    whole, cut = calls(fake_ffmpeg)
    # Home fills a wide tile with the portrait picture: its width counts.
    assert HIGH in whole
    assert look(whole) == "scale=-2:'max(360,min(ih,1706))'"
    assert HIGH in cut
    assert look(cut) == (
        "crop=iw*1.0000:ih*0.4000:iw*0.0000:ih*0.2500,scale=-2:'max(360,min(ih,720))'"
    )


def striped(width: int, height: int) -> bytes:
    """A portrait whose middle, as a 16:9 tile shows it, is green."""
    image = Image.new("RGB", (width, height), "red")
    lines = round(width * 9 / 16)
    image.paste("green", (0, (height - lines) // 2, width, (height + lines) // 2))
    out = io.BytesIO()
    image.save(out, "JPEG")
    return out.getvalue()


@pytest.mark.parametrize("dark", [False, True])
async def test_tile_gets_the_middle_in_its_shape(
    make: Make, buffer: TsPrebuffer, monkeypatch: pytest.MonkeyPatch, *, dark: bool
) -> None:
    drawn_on: list[tuple[int, int]] = []

    def draw(image: bytes, _cards: Sequence[Placed]) -> bytes:
        with Image.open(io.BytesIO(image)) as opened:
            drawn_on.append(opened.size)
        return image

    monkeypatch.setattr(module, "draw_on_jpeg", draw)
    pictures = make(
        cards=lambda *_: [(Place(0, 0), CARD)],
        dark=lambda: dark,
        fetch=AsyncMock(return_value=PROTECT),
    )
    run = AsyncMock(return_value=striped(640, 853))
    monkeypatch.setattr(pictures, "_run", run)
    tile = (await pictures.preview(640, 360, tile=True)).image
    assert look(run.await_args_list[0].args[0]).startswith("scale=-2:853")
    with Image.open(io.BytesIO(tile)) as image:
        assert image.size == (640, 360)
        for y in (3, 180, 356):
            red, green, _ = image.crop((320, y, 321, y + 1)).tobytes()
            assert green > red
    # Cards have their places in the whole picture.
    assert drawn_on == [(640, 853)]
    # A notification shares nothing with a tile: it shows the whole picture.
    whole = (await pictures.preview(640, 360)).image
    assert whole == striped(640, 853)
    assert run.await_count == 2


async def test_tile_gets_a_picture_that_cannot_be_cut(
    make: Make, caplog: pytest.LogCaptureFixture
) -> None:
    assert (await make().preview(640, 360, tile=True)).image == FAKE
    assert "The tile gets the whole picture" in caplog.text


async def test_tile_that_is_not_wide_or_has_a_crop(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    pictures = make()
    monkeypatch.setattr(pictures, "_run", AsyncMock(return_value=picture()))
    assert (await pictures.preview(360, 480, tile=True)).image == picture()
    pictures = make(crop=lambda: Crop.from_dict(CROP))
    monkeypatch.setattr(pictures, "_run", AsyncMock(return_value=picture()))
    assert (await pictures.preview(640, 360, tile=True)).image == picture()


async def test_night_look(
    make: Make,
    clock: Clock,
    buffer: TsPrebuffer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The day's detail fits only the whole picture, so the crop comes last."""
    whole = picture()
    seen: list[list[str]] = []
    scene = MagicMock(ready=True)
    scene.enhance.side_effect = lambda image: image
    pictures = make(
        fetch=AsyncMock(return_value=PROTECT),
        dark=lambda: True,
        scene=lambda: scene,
        crop=lambda: Crop.from_dict(CROP),
    )

    async def run(args: list[str], data: bytes | None) -> bytes:
        seen.append(args)
        return whole

    monkeypatch.setattr(pictures, "_run", run)
    # Without the video buffer: Protect's picture, smoothed in itself.
    assert is_green((await pictures.preview(640, 360)).image)
    assert "nlmeans" in look(seen[-1])
    buffer.feed(KEY + NEXT)
    clock.now += 3
    buffer.feed(NEXT)
    assert is_green((await pictures.preview(640, 360)).image)
    assert "mpegts" in seen[-1]
    assert look(seen[-1]).startswith("scale=-2:720,")
    scene.enhance.assert_called_with(whole)
    # Learning gets the whole picture at the size it asked for, as it is.
    scene.enhance.reset_mock()
    assert await pictures.to_learn_from(960) == (whole, True)
    assert look(seen[-1]).startswith("scale=-2:960,")
    scene.enhance.assert_not_called()
    # Home Assistant gets it without the night look.
    assert await pictures.plain() == whole
    assert look(seen[-1]) == "scale=-2:1600"
    scene.enhance.side_effect = ValueError("odd picture")
    clock.now += 3
    assert is_green((await pictures.preview(640, 360)).image)
    assert "goes without the day's detail" in caplog.text


async def test_night_previews_prefer_the_smaller_channel(
    make: Make, clock: Clock, buffer: TsPrebuffer, monkeypatch: pytest.MonkeyPatch
) -> None:
    medium = TsPrebuffer("medium", 12, clock=clock)
    pictures = make(dark=lambda: True, night_buffer=medium)
    seen: list[bytes | None] = []

    async def run(_args: list[str], data: bytes | None) -> bytes:
        seen.append(data)
        return picture()

    monkeypatch.setattr(pictures, "_run", run)
    buffer.feed(KEY + NEXT)
    await pictures.preview(640, 360)
    assert seen[-1] == buffer.recent(2)
    clock.now += 3
    medium.feed(PAT + PMT + KEY + NEXT * 2)
    await pictures.preview(640, 360)
    assert seen[-1] == medium.recent(2) != buffer.recent(2)
    # Whoever wants the camera's picture gets the large one.
    await pictures.plain()
    assert seen[-1] == buffer.last_keyframe()


async def test_night_look_filters_only_the_last_two_seconds(
    make: Make, buffer: TsPrebuffer, clock: Clock, fake_ffmpeg: Path
) -> None:
    """The keyframe before them can be 5 s older; filtering all that takes long."""
    buffer.feed(KEY + NEXT * 9)
    clock.now += 3
    buffer.feed(NEXT)
    pictures = make(dark=lambda: True)
    assert (await pictures.to_learn_from(960))[1]
    assert look(calls(fake_ffmpeg)[-1]).startswith("scale=")
    buffer.feed(NEXT * 95)  # 105 are complete, the newest still arrives
    clock.now += 3
    assert (await pictures.to_learn_from(960))[1]
    assert look(calls(fake_ffmpeg)[-1]).startswith("select='gte(n,75)',scale=")


async def test_failed_night_filter_still_leaves_a_picture(
    make: Make,
    buffer: TsPrebuffer,
    clock: Clock,
    fake_ffmpeg: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer.feed(KEY + NEXT)
    clock.now += 13  # too old for a keyframe
    buffer.feed(NEXT * 3)
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "image2pipe")
    image, filtered = await make(dark=lambda: True).to_learn_from(960)
    assert (image, filtered) == (FAKE, False)
    assert "select" in look(calls(fake_ffmpeg)[-1])


async def test_previews_get_cards_last(
    make: Make, buffer: TsPrebuffer, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    seen: list[Any] = []

    def cards(view: View, at: float, facts: VideoFacts | None) -> Sequence[Placed]:
        seen.append((view, facts))
        if len(seen) > 1:
            raise RuntimeError
        return [(Place(0, 0), CARD)]

    pictures = make(cards=cards)
    monkeypatch.setattr(pictures, "_run", AsyncMock(return_value=picture()))
    monkeypatch.setattr(buffer, "rate", lambda: (30, 6000.0))
    assert (await pictures.preview(640, 360)).image != picture()
    assert seen == [(View.PREVIEW, VideoFacts(30, kbps=6000.0))]
    # The scene learns from pictures without cards.
    assert await pictures.to_learn_from(960) == (picture(), False)
    assert len(seen) == 1
    clock.now += 5
    assert (await pictures.preview(640, 360)).image == picture()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_decoding_up_to_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of a real video that gets brighter, the end is used, not the keyframe."""
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    real = shutil.which("ffmpeg")
    assert real is not None
    source = "color=black:s=120x160:r=10,geq=lum='20+4*N':cb=128:cr=128"
    encode = "-frames:v 40 -c:v libx264 -g 40 -bf 0 -pix_fmt yuv420p"
    video = subprocess.run(  # noqa: S603
        [
            *(real, "-loglevel", "error", "-f", "lavfi", "-i", source),
            *encode.split(),
            *("-mpegts_start_pid", "0x100", "-f", "mpegts", "-"),
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert pictures_in(video) == 40

    def brightness(skip: int) -> int:
        args = ffmpeg.snapshot_args(list(ffmpeg.TS_INPUT), 160, skip=skip)
        jpeg = subprocess.run(  # noqa: S603
            [real, *args], input=video, capture_output=True, check=True
        ).stdout
        with Image.open(io.BytesIO(jpeg)) as image:
            return int(image.convert("L").getpixel((60, 80)))  # type: ignore[arg-type]

    assert brightness(0) < 20
    assert brightness(38) > 160
