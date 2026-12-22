"""How the bitrate of a live view follows what arrives."""

from __future__ import annotations

from custom_components.unifi_access_intercom.hap.bandwidth import (
    LEAST_KBPS,
    Bandwidth,
)


def test_starts_low_and_gets_everything_within_seconds() -> None:
    view = Bandwidth(1000, 6000)
    assert view.kbps == 1000
    assert [view.adapt(0) for _ in range(4)] == [2000, 4000, 6000, 6000]
    # A small picture is not worth more than this.
    assert Bandwidth(2000, 1500).kbps == 1500


def test_gets_less_when_packets_are_lost() -> None:
    view = Bandwidth(2000, 6000)
    view.adapt(0)
    assert view.adapt(1) == 4000  # a few: it stays
    assert view.adapt(10) == 3000
    assert view.adapt(10) == 3000  # those were on their way before
    assert view.adapt(10) == 2250
    assert [view.adapt(100) for _ in range(20)][-1] == LEAST_KBPS


def test_stays_below_what_did_not_arrive() -> None:
    view = Bandwidth(4000, 6000)
    assert view.adapt(20) == 2800
    # Back to 85 % of it soon, and from there on slowly.
    assert [view.adapt(0) for _ in range(5)] == [3024, 3266, 3400, 3434, 3468]
    for _ in range(15):
        slow = view.adapt(0)
    assert slow == 4026
    # The connection has become better.
    assert view.adapt(0) == round(slow * 1.08)
    assert [view.adapt(0) for _ in range(9)][-1] == 6000


def test_a_controller_that_never_reports_gets_everything() -> None:
    view = Bandwidth(1000, 6000)
    assert [view.adapt(None) for _ in range(3)] == [2000, 4000, 6000]
    # One that stops to report keeps what it has.
    quiet = Bandwidth(1000, 6000)
    quiet.adapt(0)
    assert [quiet.adapt(None) for _ in range(3)] == [2000] * 3
