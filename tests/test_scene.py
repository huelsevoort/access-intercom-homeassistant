"""The day's detail in night previews: what is learned and where it shows."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from PIL import Image
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.unifi_access_intercom.day_detail import (
    DayDetail,
    Stage,
    scene_file,
)
from custom_components.unifi_access_intercom.hap.camera_picture import PictureError
from custom_components.unifi_access_intercom.hap.scene import (
    DAY_KEEP,
    DAY_NEEDED,
    HEIGHT,
    MOVED_TIMES,
    NIGHT_KEEP,
    NIGHT_NEEDED,
    NIGHTS_KEEP,
    WIDTH,
    Scene,
)

BLOCK = (slice(400, 640), slice(240, 480))
FAR = (slice(700, 940), slice(20, 220))


def paving(seed: int = 1) -> Any:
    """Return a yard of stones of about 12 pixels, 0..1 grey."""
    stones = np.random.default_rng(seed).uniform(0.3, 0.7, (HEIGHT // 12, WIDTH // 12))
    return np.kron(stones, np.ones((12, 12)))


def jpeg(grey: Any, size: tuple[int, int] | None = None) -> bytes:
    image = Image.fromarray((np.clip(grey, 0, 1) * 255).astype(np.uint8))
    if size:
        image = image.resize(size)
    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=95)
    return out.getvalue()


def night(level: float = 0.18) -> Any:
    """The same yard in the dark: no stones to be seen."""
    return np.full((HEIGHT, WIDTH), level)


def grain(image: bytes, area: tuple[slice, slice]) -> float:
    """How much structure a part of a full-size picture has."""
    return float(np.asarray(Image.open(io.BytesIO(image)).convert("L"))[area].std())


@pytest.fixture
def scene() -> Scene:
    learned = Scene()
    for i in range(DAY_NEEDED):
        assert learned.learn_day(jpeg(paving()), i)
    for i in range(2):
        assert learned.learn_night(jpeg(night()), i, 1)
    return learned


def test_day_detail_shows_in_the_empty_night(scene: Scene) -> None:
    dark = jpeg(night())
    assert grain(dark, BLOCK) < 1
    better = scene.enhance(dark)
    assert grain(better, BLOCK) > 3
    assert scene.pictures == 1
    # Previews come in any size; the shape must be the camera's.
    small = Image.open(io.BytesIO(scene.enhance(jpeg(night(), (360, 480)))))
    assert small.size == (360, 480)
    cropped = jpeg(night(), (480, 480))
    assert scene.enhance(cropped) == cropped


def test_day_detail_stays_off_what_was_not_there(scene: Scene) -> None:
    picture = night()
    picture[BLOCK] = 0.35  # someone
    better = scene.enhance(jpeg(picture))
    inside = (slice(430, 610), slice(270, 450))
    assert grain(better, inside) < 1
    assert grain(better, FAR) > 3


def test_day_detail_yields_to_what_the_night_shows_itself() -> None:
    """A garage open by day: known from both, and still not mixed."""
    scene = Scene()
    for i in range(DAY_NEEDED):
        scene.learn_day(jpeg(paving()), i)
    closed = night()
    closed[BLOCK] = 0.35  # a bright door without the day's structure
    for i in range(2):
        scene.learn_night(jpeg(closed), i, 1)
    better = scene.enhance(jpeg(closed))
    assert grain(better, (slice(460, 580), slice(300, 420))) < 1
    assert grain(better, FAR) > 3


def test_things_that_come_and_go_by_day_leave_no_detail() -> None:
    scene = Scene()
    for i in range(9):
        picture = paving()
        if i in (2, 5):  # twice a car
            picture[BLOCK] = paving(seed=7)[BLOCK]
        picture[FAR] = paving(seed=10 + i)[FAR]  # different every time
        scene.learn_day(jpeg(picture), i)
    for i in range(2):
        scene.learn_night(jpeg(night()), i, 1)
    clean = Scene()
    for i in range(DAY_NEEDED):
        clean.learn_day(jpeg(paving()), i)
    for i in range(2):
        clean.learn_night(jpeg(night()), i, 1)
    dark = jpeg(night())
    better, wanted = (
        np.asarray(Image.open(io.BytesIO(s.enhance(dark))).convert("L"), np.float32)
        for s in (scene, clean)
    )
    assert np.abs(better[BLOCK] - wanted[BLOCK]).mean() < 1
    assert better[FAR].std() < wanted[FAR].std() / 2


def test_a_car_parked_for_one_night_is_not_the_empty_yard(scene: Scene) -> None:
    parked = night()
    parked[BLOCK] = 0.35
    for i in range(3):
        scene.learn_night(jpeg(parked), i * 4 * 3600, 2)
    inside = (slice(430, 610), slice(270, 450))
    assert grain(scene.enhance(jpeg(parked)), inside) < 1
    assert grain(scene.enhance(jpeg(night())), FAR) > 3


def test_the_floodlight_has_its_own_empty_yard(scene: Scene) -> None:
    other = night(0.1)
    # In a light that is not known yet, nothing is added.
    assert scene.lights == 1
    assert scene.enhance(jpeg(other)) == jpeg(other)
    assert scene.learn_night(jpeg(other), 2, 1)
    assert scene.enhance(jpeg(other)) == jpeg(other)
    assert scene.learn_night(jpeg(other), 3, 1)
    assert scene.lights == 2
    assert grain(scene.enhance(jpeg(other)), BLOCK) > 1.5
    assert grain(scene.enhance(jpeg(night())), BLOCK) > 3
    # Known well enough for some hours, in either light.
    assert not scene.learn_night(jpeg(other), 4, 1)
    assert not scene.learn_night(jpeg(night()), 4, 1)
    someone = other.copy()
    someone[BLOCK] = 0.3
    better = scene.enhance(jpeg(someone))
    assert grain(better, (slice(430, 610), slice(270, 450))) < 1
    assert grain(better, FAR) > 1.5


def test_a_moved_camera_is_learned_again(scene: Scene) -> None:
    other = jpeg(paving(seed=3))
    for _ in range(MOVED_TIMES - 1):
        assert not scene.learn_day(other, 0)
        assert scene.looks_changed
    # One picture like the known one: it was fog, not a new view.
    assert scene.learn_day(jpeg(paving()), 0)
    assert not scene.looks_changed
    for _ in range(MOVED_TIMES - 1):
        assert not scene.learn_day(other, 0)
    assert scene.learn_day(other, 0)
    assert (scene.days, scene.nights, scene.ready) == (1, 0, False)


def test_pictures_are_spread_and_limited() -> None:
    scene = Scene()
    for i in range(DAY_KEEP + 2):
        assert scene.day_due(i) is (i < DAY_NEEDED)
        scene.learn_day(jpeg(paving()), i)
    assert scene.days == DAY_KEEP
    assert scene.day_due(3 * 3600)
    assert scene.day_due(0)  # the clock was set back
    for number in range(NIGHTS_KEEP + 1):
        for i in range(NIGHT_KEEP + 1):
            now = i * 4 * 3600.0
            assert scene.night_due(now, number)
            assert scene.learn_night(jpeg(night()), now, number)
            assert scene.night_due(now + 1, number) is (i < 1)
    assert scene.nights == NIGHTS_KEEP * NIGHT_KEEP
    assert scene.complete
    assert scene.share == 1


def test_the_way_to_a_complete_scene() -> None:
    scene = Scene()
    assert scene.share == 0
    for i in range(DAY_KEEP):
        scene.learn_day(jpeg(paving()), i)
    for i in range(NIGHT_KEEP):
        scene.learn_night(jpeg(night()), i, 1)
    assert scene.ready
    # A car parked for this one night still counts as the yard.
    assert not scene.complete
    assert 0.8 < scene.share < 1
    for i in range(NIGHT_NEEDED):
        assert not scene.complete
        scene.learn_night(jpeg(night()), i, 2)
    assert scene.complete


def test_parts_of_the_picture_teach_nothing() -> None:
    scene = Scene()
    assert not scene.learn_day(jpeg(night(), (480, 480)), 0)
    assert not scene.learn_night(jpeg(night(), (480, 480)), 0, 9)


def test_scene_survives_a_restart(scene: Scene, tmp_path: Path) -> None:
    path = tmp_path / "scene.npz"
    scene.save(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["scene.npz"]
    loaded = Scene.load(path)
    dark = jpeg(night())
    assert loaded.enhance(dark) == scene.enhance(dark)
    assert not loaded.night_due(3, 1)
    path.write_bytes(b"broken")
    assert Scene.load(path).days == 0
    assert Scene.load(tmp_path / "none").days == 0
    with patch("custom_components.unifi_access_intercom.hap.scene.FORMAT_VERSION", 99):
        scene.save(path)
    assert Scene.load(path).days == 0


@pytest.fixture
def storage(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    (tmp_path / ".storage").mkdir()
    return tmp_path


def learner(
    hass: HomeAssistant,
    take: Any,
    elevation: Callable[[], float],
    night_live: Callable[[], bool] = lambda: False,
) -> DayDetail:
    return DayDetail(hass, "entry", elevation, take, night_live=night_live)


async def test_learning_by_day_and_night(hass: HomeAssistant, storage: Path) -> None:
    sun = 20.0
    take = AsyncMock(return_value=(jpeg(paving()), False))
    detail = learner(hass, take, lambda: sun)
    await detail.async_start()
    try:
        for _ in range(DAY_NEEDED + 1):
            await detail.async_learn()
        assert detail.stage is Stage.LEARNING
        assert take.await_count == DAY_NEEDED  # the next one is due in hours
        assert detail.scene.days == DAY_NEEDED

        # Twilight: the picture is neither.
        sun = 0
        take.return_value = (jpeg(night()), False)
        await detail.async_learn()
        assert detail.scene.nights == 0
        sun = -20
        # The filter failed: not what the previews look like.
        await detail.async_learn()
        assert detail.scene.nights == 0
        take.return_value = (jpeg(night()), True)
        await detail.async_learn()
        await detail.async_learn()
        assert detail.scene.ready

        take.side_effect = PictureError("no camera")
        with patch.object(detail.scene, "night_due", return_value=True):
            await detail.async_learn()
            stages = [detail.stage]
            for _ in range(2):
                await detail.async_learn()
            stages.append(detail.stage)
        assert stages == [Stage.IMPROVING, Stage.NO_PICTURE]
        assert detail.scene.nights == 2
    finally:
        detail.async_stop()
        detail.async_stop()

    again = learner(hass, take, lambda: sun)
    await again.async_start()
    again.async_stop()
    assert again.scene.ready
    await again.async_forget()
    assert not again.scene.ready
    assert not scene_file(hass, "entry").exists()


async def test_only_one_picture_at_a_time(hass: HomeAssistant, storage: Path) -> None:
    detail: DayDetail

    async def take(_height: int) -> tuple[bytes, bool]:
        await detail.async_learn(dt_util.utcnow() + timedelta(minutes=10))
        return jpeg(paving()), False

    mock = AsyncMock(side_effect=take)
    detail = learner(hass, mock, lambda: 20)
    await detail.async_learn()
    assert mock.await_count == 1
    assert detail.scene.days == 1


async def test_a_look_after_something_moved(
    hass: HomeAssistant, storage: Path, freezer: FrozenDateTimeFactory
) -> None:
    sun = 20.0
    live = False
    take = AsyncMock(return_value=(jpeg(night(0.5)), True))
    detail = learner(hass, take, lambda: sun, lambda: live)
    detail.async_look_afterwards(0)  # not started yet

    async def moved() -> None:
        detail.async_look_afterwards(45)
        detail.async_look_afterwards(45)  # counts from the last movement
        freezer.tick(46)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    await detail.async_start()
    await moved()  # by day nothing special
    assert take.await_count == 0
    sun = -20
    await moved()
    assert take.await_count == 1
    await moved()  # too soon
    assert take.await_count == 1
    freezer.tick(120)
    await moved()
    assert detail.scene.nights == 2
    freezer.tick(120)
    await moved()  # not due, but the light could be another one
    assert take.await_count == 3
    assert detail.scene.nights == 2
    live = True
    freezer.tick(3600)
    await moved()  # somebody watches: not now
    assert take.await_count == 3
    freezer.tick(12 * 3600)
    await moved()  # but once a night, even if that never ends
    assert take.await_count == 4
    detail.async_look_afterwards(45)
    detail.async_stop()
