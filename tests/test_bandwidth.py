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


def test_a_smaller_picture_is_better_than_a_large_one_with_few_bits() -> None:
    view = Bandwidth(2000, 6000)
    # The start is low on purpose.
    assert not any(view.too_little(2160) for _ in range(9))
    for _ in range(3):
        view.adapt(0)
    seconds = 0
    while not view.too_little(2160):
        view.adapt(20 if view.kbps > 2500 else 0)
        seconds += 1
    assert seconds < 20
    assert view.kbps < 2160 * 1.25
    view.resize(2160)
    assert view.kbps <= 2160
    # What it gets there is enough, so it stays.
    for _ in range(9):
        view.adapt(0)
        assert not view.too_little(540)
    # A short dip is no reason.
    view.adapt(100)
    view.adapt(0)
    assert not view.too_little(1500)
    # The smallest picture needs less than any other.
    view.resize(540)
    assert [view.adapt(100) for _ in range(20)][-1] == 180


def test_who_comes_back_to_the_others_takes_nothing_from_them() -> None:
    view = Bandwidth(6000, 6000)
    view.adapt(50)
    view.resize(2160, 1500)
    assert view.kbps == 2160
    view.resize(6000, 5000)
    assert view.kbps == 5000
    assert view.adapt(0) == 6000


def test_a_larger_picture_is_tried_less_often_each_time() -> None:
    view = Bandwidth(540, 540)

    def seconds() -> int:
        """Return after how many seconds a larger one is worth a try."""
        for second in range(1, 1000):
            view.adapt(0)
            if view.plenty():
                return second
        return 0

    assert seconds() == 10
    waits = []
    for _ in range(7):
        view.resize(2160)
        # It starts anew, quickly.
        assert view.adapt(0) == 1080
        view.adapt(90)
        view.resize(540)
        assert not view.plenty()
        waits.append(seconds())
    assert waits == [20, 40, 80, 160, 320, 320, 320]


def test_a_controller_that_never_reports_gets_everything() -> None:
    view = Bandwidth(1000, 6000)
    assert [view.adapt(None) for _ in range(3)] == [2000, 4000, 6000]
    # One that stops to report keeps what it has.
    quiet = Bandwidth(1000, 6000)
    quiet.adapt(0)
    assert [quiet.adapt(None) for _ in range(3)] == [2000] * 3
