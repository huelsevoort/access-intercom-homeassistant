"""The timeline of a Ring in the diagnostics."""

from __future__ import annotations

import logging

import pytest

from custom_components.unifi_access_intercom.hap.timeline import (
    AFTER_S,
    BEFORE_S,
    EVENTS,
    RINGS,
    RingTimeline,
)

from .test_hap import Clock


def _events(timeline: RingTimeline, ring: int = -1) -> list[str]:
    events = timeline.as_diagnostics()[ring]["events"]
    assert isinstance(events, list)
    return events


def test_a_ring_keeps_what_is_close_to_it() -> None:
    clock = Clock()
    timeline = RingTimeline(clock)
    timeline.add("long before")
    clock.now += BEFORE_S
    timeline.add("Motion on (person)")
    assert timeline.as_diagnostics() == []
    clock.now += 3.3
    timeline.ring("Ring")
    clock.now += AFTER_S
    timeline.add("Motion off")
    clock.now += 0.1
    timeline.add("long after")
    assert _events(timeline) == [
        "-3.3 s Motion on (person)",
        "+0.0 s Ring",
        "+60.0 s Motion off",
    ]
    assert str(timeline.as_diagnostics()[0]["at"]).endswith("+00:00")


def test_two_rings_close_together_are_in_both_timelines() -> None:
    clock = Clock()
    timeline = RingTimeline(clock)
    timeline.ring("first")
    clock.now += 5
    timeline.ring("second")
    assert _events(timeline, 0) == ["+0.0 s first", "+5.0 s second"]
    assert _events(timeline, 1) == ["-5.0 s first", "+0.0 s second"]


def test_the_timeline_is_bounded() -> None:
    timeline = RingTimeline(Clock())
    for _ in range(RINGS + 1):
        timeline.ring("Ring")
    assert len(timeline.as_diagnostics()) == RINGS
    for _ in range(3 * EVENTS):
        timeline.add("event")
    assert len(_events(timeline)) == 2 * EVENTS


def test_controllers_are_numbered(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    timeline = RingTimeline(Clock())
    assert timeline.controller("192.0.2.1") == "controller 1"
    assert timeline.controller("192.0.2.2") == "controller 2"
    assert timeline.controller("192.0.2.1") == "controller 1"
    assert caplog.text.count("Controller 1 is 192.0.2.1") == 1
