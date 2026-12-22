"""Zones of the motion detection, and what motion sets off."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.unifi_access_intercom.const import (
    CONF_MOTION_DETECTION,
    CONF_MOTION_SETUP,
    CONF_RTSPS_URL,
    DOMAIN,
)
from custom_components.unifi_access_intercom.hap import motion
from custom_components.unifi_access_intercom.hap.motion import MotionDetector
from custom_components.unifi_access_intercom.hap.zones import (
    MAX_ZONES,
    Alert,
    Mode,
    MotionSetup,
    Zone,
    foot,
)
from custom_components.unifi_access_intercom.homekit import MOTION_RING_S

from .conftest import RTSPS_URL, USER_INPUT, StreamList
from .test_crop import setup_entry
from .test_hap import LOW, Clock
from .test_homekit import (
    SUBENTRY_ID,
    config_dir,  # noqa: F401 - fixture
    fake_ffmpeg_path,  # noqa: F401 - fixture
    free_port,
    homekit_entry,
    local_network,  # noqa: F401 - fixture
    named_targets,  # noqa: F401 - fixture
    setup,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")

LEFT = [[0, 0], [0.5, 0], [0.5, 1], [0, 1]]
RIGHT = [[0.5, 0], [1, 0], [1, 1], [0.5, 1]]
# The ground from row 72 of 120 on.
GROUND = [[0, 0.6], [1, 0.6], [1, 1], [0, 1]]
EVENT_ID = "intercom0000000000000ccf2_motion_event"


def zone(mode: str, points: list[Any], name: str = "Zone 1", **acts: bool) -> Any:
    return {"name": name, "mode": mode, "points": points, **acts}


class Scene:
    """An empty yard, and a detector with zones that sees it."""

    def __init__(self, *zones: Any, **acts: bool) -> None:
        self.clock = Clock()
        self.seen: list[bool] = []
        self.alerts: list[str | None] = []
        self.detector = MotionDetector(
            lambda: LOW,
            self.seen.append,
            setup=MotionSetup.from_dict({"zones": list(zones), **acts}),
            on_alert=self._alert,
            clock=self.clock,
        )
        self.watch(5)

    def _alert(self, alert: Alert) -> None:
        self.alerts.append(alert.zone.name if alert.zone else None)

    def watch(self, seconds: float, person: tuple[int, int] | None = None) -> None:
        """Somebody 30 pixels tall moves with the feet at this row and column."""
        for i in range(round(seconds * motion.FPS)):
            picture = np.full((motion.HEIGHT, motion.WIDTH), 110, np.uint8)
            if person:
                row, column = person
                left = column + i % 2 * 2
                picture[row - 30 : row, left : left + 10] = 60
            self.detector.feed(picture.tobytes())
            self.clock.now += 1 / motion.FPS


def test_without_zones_motion_counts_everywhere() -> None:
    scene = Scene()
    scene.watch(2, (80, 10))
    assert scene.seen == [True]
    assert scene.alerts == [None]


def test_include_zone_limits_motion() -> None:
    scene = Scene(zone("include", RIGHT))
    scene.watch(2, (80, 10))
    assert scene.seen == []
    scene.watch(2, (80, 65))
    assert scene.seen == [True]
    assert scene.alerts == [None, "Zone 1"]


def test_exclude_zone_wins() -> None:
    scene = Scene(zone("exclude", LEFT), zone("include", LEFT, "Zone 2"))
    scene.watch(2, (80, 10))
    assert scene.seen == []
    assert scene.alerts == []


def test_trespass_needs_the_feet_inside() -> None:
    scene = Scene(zone("trespass", GROUND))
    # In front of it only from the camera's view: still motion, no trespass.
    scene.watch(2, (65, 40))
    assert scene.alerts == [None]
    scene.watch(2, (100, 40))
    assert scene.alerts == [None, "Zone 1"]
    # It reports again once the zone was empty for a while.
    scene.watch(5)
    scene.watch(2, (100, 40))
    assert scene.alerts == [None, "Zone 1"]
    scene.watch(motion.HOLD_S + 1)
    assert scene.seen == [True, False]
    scene.watch(2, (100, 40))
    assert scene.alerts == [None, "Zone 1", None, "Zone 1"]


def test_trespass_counts_as_motion_beside_an_include_zone() -> None:
    scene = Scene(zone("trespass", GROUND), zone("include", [*LEFT], "Zone 2"))
    scene.watch(2, (60, 70))
    assert scene.seen == []
    scene.watch(2, (100, 70))
    assert scene.seen == [True]
    assert scene.alerts == [None, "Zone 1"]


def test_somebody_close_fills_a_small_zone() -> None:
    small = [[0.45, 0.6], [0.55, 0.6], [0.55, 0.65], [0.45, 0.65]]
    scene = Scene(zone("include", small))
    scene.watch(2, (90, 40))
    assert scene.seen == [True]


def test_foot_is_the_middle_of_the_lower_edge() -> None:
    spot = np.zeros((20, 20), np.bool_)
    spot[2:12, 4:9] = True
    assert foot(spot) == (11, 6)


GOOD = zone("include", LEFT)


@pytest.mark.parametrize(
    "bad",
    [
        {"zones": "none"},
        {"zones": [zone("include", LEFT, f"Zone {i}") for i in range(MAX_ZONES + 1)]},
        {"zones": [GOOD, {**GOOD, "name": "zone 1"}]},
        {"zones": [{**GOOD, "name": " "}]},
        {"zones": [{**GOOD, "name": None}]},
        {"zones": [{**GOOD, "mode": "watch"}]},
        {"zones": [{**GOOD, "points": LEFT[:2]}]},
        {"zones": [{**GOOD, "points": None}]},
        {"zones": [{**GOOD, "points": [*LEFT, [1.1, 0]]}]},
        {"zones": [{**GOOD, "points": [*LEFT, [float("nan"), 0]]}]},
        {"zones": [{**GOOD, "points": [*LEFT, [0]]}]},
        {"zones": [{**GOOD, "points": [*LEFT, 5]}]},
        {"zones": [{**GOOD, "points": [*LEFT, ["0", 0]]}]},
        {"zones": [{**GOOD, "ring": 1}]},
        {"event": "yes"},
    ],
)
def test_setup_must_make_sense(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - many messages
        MotionSetup.from_dict(bad)


def test_setup_round_trip() -> None:
    raw = {
        "zones": [
            zone("trespass", LEFT, event=True, ring=True),
            zone("exclude", RIGHT, "Street", event=True, ring=True),
        ],
        "event": False,
        "ring": True,
    }
    setup_ = MotionSetup.from_dict(raw)
    assert setup_.fires_events
    # An exclude zone sets nothing off.
    assert setup_.zones[1] == Zone(
        "Street", Mode.EXCLUDE, ((0.5, 0), (1, 0), (1, 1), (0.5, 1))
    )
    assert MotionSetup.from_dict(setup_.as_dict()) == setup_


def options(*zones: Any, **acts: bool) -> dict[str, Any]:
    return {
        CONF_MOTION_DETECTION: True,
        CONF_MOTION_SETUP: {"zones": list(zones), **acts},
    }


async def test_alerts_fire_events_and_ring(
    hass: HomeAssistant,
    named_targets: MagicMock,  # noqa: F811
    mock_stream: StreamList,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    homekit = await setup(
        hass,
        homekit_entry(
            port=free_port(),
            options=options(zone("trespass", GROUND, "Step", event=True, ring=True)),
        ),
    )
    entity_id = entity_registry.async_get_entity_id("event", DOMAIN, EVENT_ID)
    assert entity_id is not None
    acc = homekit.doorbells[SUBENTRY_ID].server.accessory
    step = Zone("Step", Mode.TRESPASS, ())
    street = Zone("Street", Mode.INCLUDE, ())

    def attributes() -> dict[str, Any]:
        state = hass.states.get(entity_id)
        assert state is not None
        return dict(state.attributes)

    now = hass.loop.time()
    with (
        patch.object(acc, "ring") as ring,
        patch.object(hass.loop, "time", side_effect=lambda: now),
    ):
        homekit._handle_alert(Alert(None, event=False, ring=False))
        assert attributes()["event_type"] is None
        homekit._handle_alert(Alert(step, event=True, ring=True))
        assert attributes()["event_type"] == "trespass"
        assert attributes()["zone"] == "Step"
        ring.assert_called_once()
        homekit._handle_alert(Alert(street, event=True, ring=True))
        assert attributes()["event_type"] == "zone_motion"
        ring.assert_called_once()
        now += MOTION_RING_S
        homekit._handle_alert(Alert(None, event=True, ring=True))
        assert attributes()["event_type"] == "motion"
        assert "zone" not in attributes()
        assert ring.call_count == 2
    doorbells = [
        state for state in hass.states.async_all("event") if "ring" in str(state)
    ]
    assert all(state.state == "unknown" for state in doorbells)


@pytest.mark.parametrize(
    "stored",
    [options(ring=True), {**options(event=True), CONF_MOTION_DETECTION: False}],
)
async def test_no_event_entity_without_events(
    hass: HomeAssistant,
    named_targets: MagicMock,  # noqa: F811
    mock_stream: StreamList,
    entity_registry: er.EntityRegistry,
    stored: dict[str, Any],
) -> None:
    await setup(hass, homekit_entry(port=free_port(), options=stored))
    assert entity_registry.async_get_entity_id("event", DOMAIN, EVENT_ID) is None


async def test_broken_stored_zones_are_ignored(
    hass: HomeAssistant,
    named_targets: MagicMock,  # noqa: F811
    mock_stream: StreamList,
    caplog: pytest.LogCaptureFixture,
) -> None:
    homekit = await setup(
        hass, homekit_entry(port=free_port(), options=options(zone("no", LEFT)))
    )
    assert homekit.motion is not None
    assert "Ignoring the stored motion zones" in caplog.text


async def open_zones(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[str, str]:
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "zones"})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    link = re.search(
        r'href="([^"]+)"', (result["description_placeholders"] or {})["link"]
    )
    assert link is not None
    return result["flow_id"], link[1]


async def test_page_saves_zones_and_turns_detection_on(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    entry = await setup_entry(hass)
    flow_id, url = await open_zones(hass, entry)
    web = await hass_client_no_auth()
    page = await web.get(url)
    text = await page.text()
    assert '"detection": false' in text
    assert '"doorbells": false' in text
    for bad in ("nonsense", "{}", "[]", '{"setup": []}', '{"setup": {"zones": 1}}'):
        assert (await web.post(url, data=bad)).status == 400
    wanted = {"zones": [zone("include", LEFT, event=True, ring=False)]}
    assert (await web.post(url, json={"setup": wanted})).status == 204
    await hass.async_block_till_done()
    assert entry.options == {
        CONF_MOTION_DETECTION: True,
        CONF_MOTION_SETUP: {**wanted, "event": False, "ring": False},
    }
    result = await hass.config_entries.options.async_configure(flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (await web.get(url)).status == 404

    # Without zones and actions, nothing is stored.
    _, url = await open_zones(hass, entry)
    assert '"name": "Zone 1"' in await (await web.get(url)).text()
    assert (await web.post(url, json={"setup": {"zones": []}})).status == 204
    assert entry.options == {CONF_MOTION_DETECTION: True}
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_zone_name_cannot_become_part_of_the_page(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_stream: StreamList,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    name = "</script><script>alert(1)</script>"
    entry = await setup_entry(
        hass, {CONF_MOTION_SETUP: {"zones": [zone("include", LEFT, name)]}}
    )
    web = await hass_client_no_auth()
    policies = set()
    for _ in range(2):
        _, url = await open_zones(hass, entry)
        page = await web.get(url)
        text = await page.text()
        assert text.count("<script") == text.count("</script>") == 1
        state = re.search(r"const state = (.*);\n", text)
        assert state is not None
        assert json.loads(state[1])["setup"]["zones"][0]["name"] == name
        # Only the page's own script may run, and nobody can guess its mark.
        nonce = re.search(r'<script nonce="([^"]{20,})">', text)
        assert nonce is not None
        policy = page.headers["Content-Security-Policy"]
        assert f"script-src 'nonce-{nonce[1]}';" in policy
        policies.add(policy)
    assert len(policies) == 2


async def test_page_needs_a_loaded_entry(
    hass: HomeAssistant, mock_client: MagicMock, mock_stream: StreamList
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=USER_INPUT["host"],
        data={**USER_INPUT, CONF_RTSPS_URL: RTSPS_URL},
    )
    entry.add_to_hass(hass)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "zones"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


def test_page_speaks_both_languages() -> None:
    page = Path("custom_components/unifi_access_intercom/motion_zones.html")
    text = page.read_text()
    english, german = (
        set(re.findall(r"(\w+): \"", part))
        for part in re.split(r"\n  de: ", text.split("const lang")[0])
    )
    assert english - german == set()
