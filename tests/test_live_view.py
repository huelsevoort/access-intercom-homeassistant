"""The live view by itself, without a HomeKit accessory: a stand-in ffmpeg
sends, and a socket plays the iPhone."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import sys
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from functools import partial
from ipaddress import ip_network
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import pylibsrtp
import pytest

from custom_components.unifi_access_intercom.hap import (
    chip,
    ffmpeg,
    live_view,
    shared_video,
)
from custom_components.unifi_access_intercom.hap import overlay as drawing
from custom_components.unifi_access_intercom.hap.encoder_slot import EncoderSlot
from custom_components.unifi_access_intercom.hap.ffmpeg import Sources
from custom_components.unifi_access_intercom.hap.live import (
    Reception,
    TalkbackReceiver,
)
from custom_components.unifi_access_intercom.hap.live_view import LiveView
from custom_components.unifi_access_intercom.hap.look import Look
from custom_components.unifi_access_intercom.hap.overlay import (
    Card,
    Place,
    Placed,
    VideoFacts,
    View,
)
from custom_components.unifi_access_intercom.hap.prebuffer import TsPrebuffer
from custom_components.unifi_access_intercom.hap.quality import (
    Connection,
    LiveQuality,
    Quality,
    is_outside,
)
from custom_components.unifi_access_intercom.hap.shared_video import LiveShared

from .test_hap import HIGH, LOW, MEDIUM, calls, fake_ffmpeg, until
from .test_hap_live import KEY, free_udp_port, notes, pids, running, runs

__all__ = ["fake_ffmpeg", "notes", "pids"]

pytestmark = pytest.mark.usefixtures("socket_enabled", "fake_ffmpeg")

type Open = Callable[..., LiveView]


@pytest.fixture
def shared(notes: list[str]) -> LiveShared:
    return LiveShared(sources=lambda: Sources(HIGH, MEDIUM, LOW), note=notes.append)


@pytest.fixture
def port() -> int:
    """Where the live view hears the reports of the iPhone."""
    return free_udp_port()


@pytest.fixture
def ended() -> MagicMock:
    """Called when a live view ended by itself."""
    return MagicMock()


@pytest.fixture
async def view(shared: LiveShared, port: int, ended: MagicMock) -> AsyncGenerator[Open]:
    """Open live views; they are stopped after the test."""
    views: list[LiveView] = []

    def new(receiver: TalkbackReceiver | None = None, **config: Any) -> LiveView:
        chosen = {
            "address": "127.0.0.1",
            "v_port": port,
            "a_port": 9,
            "v_srtp_key": "v",
            "a_srtp_key": "a",
            "width": 640,
            "height": 360,
            "fps": 30,
            "a_payload_type": 110,
            **config,
        }
        views.append(LiveView(shared, chosen, ended, receiver))
        return views[-1]

    yield new
    for each in views:
        await each.stop()


async def test_ends_once_the_iphone_is_gone(
    view: Open,
    shared: LiveShared,
    port: int,
    ended: MagicMock,
    pids: Path,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_view, "CHECK_S", 0.05)
    monkeypatch.setattr(live_view, "IDLE_S", 0.4)
    assert await view().start()
    await until(lambda: runs(pids))
    # Never heard: a network may drop the reports, so the view goes on.
    await asyncio.sleep(0.5)
    assert running(pids)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone:
        for _ in range(8):
            phone.sendto(b"\x81\xc9report", ("127.0.0.1", port))
            await asyncio.sleep(0.1)
        assert running(pids)
        ended.assert_not_called()
    await until(lambda: ended.called)
    ended.assert_called_once_with()
    assert not running(pids)
    assert (shared.counters.abandoned, shared.counters.failed) == (1, 0)
    assert any("the controller is gone" in note for note in notes)
    # The port is free again.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", port))  # noqa: S104


def report(*, lost: int, share: int, jitter: int, sent: bytes = bytes(8)) -> bytes:
    """What a controller reports about the video, and other things it says.

    It asks for a keyframe, for 1000 kbit/s, and says something unknown.
    """
    block = (5).to_bytes(4) + bytes([share]) + lost.to_bytes(3, signed=True)
    block += bytes(4) + jitter.to_bytes(4) + sent
    keyframe = b"\x81\xce\0\x02" + bytes(8)
    bitrate = b"\x83\xcd\0\x04" + bytes(12) + (3 << 26 | 125_000 << 9).to_bytes(4)
    unknown = b"\x8f\xce\0\x02" + bytes(8)
    return b"\x81\xc9\0\x07" + bytes(4) + block + keyframe + bitrate + unknown


async def test_diagnostics_say_how_the_video_arrives(
    view: Open, shared: LiveShared, port: int
) -> None:
    shown = view(
        v_srtp_key=base64.b64encode(KEY).decode(),
        v_max_bitrate=(2000).to_bytes(2, "little"),
    )
    assert await shown.start()
    assert shared.counters.recent[0] is shown
    phone = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )

    def received() -> Any:
        return shown.facts()["received"]

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for data in (
            phone.protect_rtcp(report(lost=7, share=64, jitter=2700)),
            phone.protect_rtcp(report(lost=9, share=0, jitter=900)),
            b"\x81\xc9 nothing one could read",
        ):
            sock.sendto(data, ("127.0.0.1", port))
        await until(lambda: received()["unreadable"] == 1)
    assert shown.facts() == {
        "asked_for": "640x360@30",
        "asked_for_kbps": 2000,
        "open": True,
        "channel": "low",
        "channels": [(ANY, "low")],
        "connection": "home",
        "other_network": False,
        "audio_packet_ms": 20,
        "video": "copy",
        "viewers": 1,
        "restarts": 0,
        "received": {
            "reports": 2,
            "unreadable": 1,
            "packets_lost": 9,
            "worst_loss_percent": 25,
            "jitter": 900,
            "worst_jitter": 2700,
            "keyframe_requests": 2,
            "round_trip_ms": None,
            "wanted_kbps": 1000,
            "other_feedback": {"picture 15": 2},
        },
        "keyframes_on_request": 0,  # the camera's own video has its own rhythm
        "from_buffer": False,
        "seconds_until": {},
        "kbps": None,
        "carries_kbps": None,
        "fps": None,
        "pictures_missed": None,
        "chip": [],
    }
    said = shown._facts(30, (360, 480))
    assert (said.fps, said.missing, said.lost) == (30, None, 9)


def test_reports_tell_the_way_there_and_back() -> None:
    reception = Reception.of({"v_srtp_key": base64.b64encode(KEY).decode()})
    assert reception is not None
    phone = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )

    def hears(took: float, share: int = 0) -> Any:
        # ffmpeg's report was sent so long ago, and waited there for 2 s.
        sent = round((time.time() + 2208988800 - 2 - took) * 65536) % (1 << 32)
        times = sent.to_bytes(4) + (2 * 65536).to_bytes(4)
        data = report(lost=1, share=share, jitter=0, sent=times)
        reception.packet(phone.protect_rtcp(data))
        return reception.facts()["round_trip_ms"]

    assert reception.take_loss() is None
    assert hears(0.05) == pytest.approx((50, 50, 50), abs=8)
    assert hears(0.3, 64) == pytest.approx((300, 50, 300), abs=8)
    assert hears(0.1) == pytest.approx((100, 50, 300), abs=8)
    assert hears(60) == pytest.approx((100, 50, 300), abs=8)  # nonsense
    # The worst since it was asked for last.
    assert reception.take_loss() == 25
    assert reception.take_loss() is None
    # One packet in 256 stops the picture as well.
    hears(0.1, 1)
    assert 0 < (reception.take_loss() or 0) < 1


async def test_ends_if_nobody_ever_reports(
    view: Open, ended: MagicMock, notes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_view, "CHECK_S", 0.05)
    monkeypatch.setattr(live_view, "UNHEARD_S", 0.2)
    assert await view().start()
    await until(lambda: ended.called)
    assert "it never reported back" in notes[-1]


async def test_ends_when_ffmpeg_dies(
    view: Open,
    shared: LiveShared,
    ended: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "rtp")
    running_view = view()
    assert await running_view.start()
    await until(lambda: ended.called)
    assert "Live view ffmpeg ended (1): fake failure" in caplog.text
    # Stopping it once more changes nothing.
    await running_view.stop()
    ended.assert_called_once_with()
    assert (shared.counters.sessions, shared.counters.failed) == (1, 1)


async def test_stopped_from_outside_while_it_ends_itself(
    view: Open, ended: MagicMock, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_view, "CHECK_S", 0.05)
    monkeypatch.setattr(live_view, "UNHEARD_S", 0)
    stopping = asyncio.Event()
    stop_process = ffmpeg.stop_process

    async def slow(process: asyncio.subprocess.Process, grace: float) -> None:
        stopping.set()
        await asyncio.sleep(0.1)
        await stop_process(process, grace)

    monkeypatch.setattr(live_view, "stop_process", slow)
    running_view = view()
    assert await running_view.start()
    await stopping.wait()
    assert not await running_view.resize({"height": 1600})
    await running_view.stop()
    assert not running(pids)
    # Whoever stopped it knows.
    ended.assert_not_called()


async def test_that_cannot_start_leaves_nothing_behind(
    view: Open, shared: LiveShared, port: int, ended: MagicMock, notes: list[str]
) -> None:
    shared.ffmpeg = "/nonexistent/ffmpeg"
    shared.encoder = EncoderSlot(lambda: True)
    assert not await view().start()
    assert notes == ["Live view could not start"]
    assert not shared.encoder.active
    assert shared.counters.sessions == 0
    ended.assert_not_called()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", port))  # noqa: S104


async def test_stopped_while_ffmpeg_starts(
    view: Open, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = asyncio.create_subprocess_exec
    running_view = view()

    async def slow(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await create(*args, **kwargs)
        await running_view.stop()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow)
    assert not await running_view.start()
    assert not running(pids)


async def test_grows_but_never_shrinks(
    view: Open, shared: LiveShared, fake_ffmpeg: Path, pids: Path
) -> None:
    growing = view()
    assert await growing.start()
    await until(lambda: len(runs(pids)) == 1)
    # A new size holds only what changes.
    assert await growing.resize({"width": 480, "height": 270})
    assert await growing.resize({"width": 1280, "height": 720})
    await until(lambda: len(runs(pids)) == 2)
    assert await growing.resize({"width": 640, "height": 360})
    assert await growing.resize({"width": 1200, "height": 1600})
    await until(lambda: len(runs(pids)) == 3)
    # Twice is the most: the packet numbers would start over.
    shared.sources = lambda: Sources("rtsps://192.0.2.1:7441/new", HIGH)
    assert await growing.resize({"width": 1200, "height": 1600})
    assert len(running(pids)) == 1
    await growing.stop()
    args = calls(fake_ffmpeg)
    assert len(args) == 3
    assert [next(s for s in (HIGH, MEDIUM, LOW) if s in a) for a in args] == [
        LOW,
        MEDIUM,
        HIGH,
    ]
    assert [a[a.index("-seq") + 1] for a in args] == ["0", "16384", "32768"]
    assert args[2][-1] == args[0][-1]
    # Both use the same ports, so the old one has to be gone.
    assert [before for _, before in runs(pids)] == [[], [], []]
    assert shared.counters.failed == 0


async def test_growing_can_fail(view: Open, shared: LiveShared, pids: Path) -> None:
    growing = view()
    assert await growing.start()
    shared.ffmpeg = "/nonexistent/ffmpeg"
    assert not await growing.resize({"height": 720})
    assert not running(pids)


async def test_works_while_the_report_port_is_taken(
    view: Open, port: int, pids: Path
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("0.0.0.0", port))  # noqa: S104
        assert await view().start()
        await until(lambda: running(pids))


async def test_carries_the_voice_to_the_intercom(
    view: Open, shared: LiveShared
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as intercom:
        intercom.bind(("127.0.0.1", 0))
        intercom.setblocking(False)
        shared.open_talkback = AsyncMock(return_value=intercom.getsockname())
        talking = view()
        assert await talking.start()
        talking.voice(b"opens the session")
        await asyncio.sleep(0.05)
        talking.voice(b"opus")
        assert intercom.recv(100).endswith(b"opus")
    await talking.stop()
    assert shared.counters.talkback_packets == 1
    # What comes late opens no new session.
    talking.voice(b"late")
    await asyncio.sleep(0)
    shared.open_talkback.assert_awaited_once()


async def test_the_voice_is_a_sign_of_life(
    view: Open, ended: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_view, "CHECK_S", 0.05)
    monkeypatch.setattr(live_view, "UNHEARD_S", 0.3)
    receiver = TalkbackReceiver(
        asyncio.get_running_loop(), KEY, "127.0.0.1", lambda _payload: None
    )
    assert await view(receiver).start()
    receiver.start({})
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone:
        phone.sendto(b"\x81\xc9report", ("127.0.0.1", receiver.local_port))
    await asyncio.sleep(0.5)
    ended.assert_not_called()


async def test_talking_without_protect_never_hurts(
    view: Open, caplog: pytest.LogCaptureFixture
) -> None:
    talking = view()
    assert await talking.start()
    talking.voice(b"opus")
    await until(lambda: "no Protect API key" in caplog.text)


# -------------------------------------------------- encoded, with info cards ---


async def test_a_failed_night_picture_is_replaced_by_the_copy(
    view: Open,
    shared: LiveShared,
    ended: MagicMock,
    fake_ffmpeg: Path,
    pids: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_NIGHT_FAIL", "1")
    shared.encoder = EncoderSlot(lambda: True)
    assert await view(height=1600).start()
    await until(lambda: len(runs(pids)) == 2)
    night, copy = calls(fake_ffmpeg)
    assert "-vf" in night
    assert "-vf" not in copy
    assert MEDIUM in night
    assert HIGH in copy
    # The controller must not take the new packets for replayed ones.
    assert copy[copy.index("-seq") + 1] == "16384"
    assert len(running(pids)) == 1
    assert shared.encoder.failures == 1
    assert shared.encoder.paused
    ended.assert_not_called()


def _cards(view: View, _at: float, facts: VideoFacts | None) -> Sequence[Placed]:
    return [(Place(0, 1), Card("video", view, str(facts)))]


async def test_with_cards(
    view: Open,
    shared: LiveShared,
    fake_ffmpeg: Path,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dark = False
    shared.cards = _cards
    shared.encoder = EncoderSlot(lambda: dark, always=True)

    async def args(height: int = 1600) -> list[str]:
        before = len(calls(fake_ffmpeg))
        shown = view(height=height)
        assert await shown.start()
        await until(lambda: len(calls(fake_ffmpeg)) > before)
        await shown.stop()
        return calls(fake_ffmpeg)[-1]

    async def filters(height: int = 1600) -> str:
        used = await args(height)
        assert used[used.index("pipe:0") + 2] == "[layered]"
        return used[used.index("-filter_complex") + 1]

    by_day = await filters()
    assert "fps=15,scale=-2:1280,format=yuv420p[v0]" in by_day
    assert "hqdn3d" not in by_day
    assert "(info cards)" in notes[-1]
    assert "scale=-2:480" in await filters(360)
    dark = True
    # As big as without cards: only their lines cost something.
    assert "scale=-2:1280" in (night := await filters())
    assert "hqdn3d" in night
    assert "(info cards) (night picture)" in notes[-1]
    shared.sources = lambda: Sources(HIGH, None, LOW)
    assert "scale=-2:1024" in await filters()

    shared.look = lambda: Look(denoise=50)
    assert "hqdn3d=12:9:12:9" in await filters()

    # Cards that cannot be drawn never cost the picture.
    monkeypatch.setattr(drawing, "place_cards", MagicMock(side_effect=OSError))
    assert "-vf" in await args()
    assert "(info cards)" not in notes[-1]
    assert "(night picture)" in notes[-1]
    # By day there is nothing left to encode for.
    dark = False
    shared.sources = lambda: Sources(HIGH, MEDIUM, LOW)
    copied = await args()
    assert "-vf" not in copied
    assert HIGH in copied
    assert notes[-1].endswith("from the high channel")


async def test_the_cards_follow_the_channel_that_is_sent(
    view: Open, shared: LiveShared
) -> None:
    seen: list[str | None] = []

    def cards(_view: View, _at: float, facts: VideoFacts | None) -> Sequence[Placed]:
        assert facts
        seen.append(facts.channel)
        return [(Place(0, 1), Card("video", "Video"))]

    shared.cards = cards
    shared.encoder = EncoderSlot(lambda: True)
    growing = view()
    assert await growing.start()
    assert set(seen) == {"low"}
    assert await growing.resize({"width": 1280, "height": 720})
    await growing.stop()
    assert seen[-1] == "medium"


# Reads what Home Assistant says as chip.py does.
READ = f"""
import json, os, sys
sys.path.insert(0, {str(Path(chip.__file__).parent)!r})
import chip
args = sys.argv[1:]
messages = chip.Messages(sys.stdin.buffer)
def tell(what):
    print("pace " + json.dumps(what), file=sys.stderr, flush=True)
def flows(height, what):
    report = {{"seconds": 5.0, "out": [150], "missing": 0, "left_out": 0}}
    tell({{"height": height, **report, **what}})
def joined(message):
    flows(message.height, {{"joined": [message.height, message.kbps]}})
"""


# Stands in for chip.py: notes its arguments and how many cards it is to show.
CHIP = f"""{READ}
cards = height = None
while cards is None and messages.read():
    for _, message in messages:
        cards = len(message) if isinstance(message, list) else cards
        height = message.height if isinstance(message, chip.Join) else height
report = {{"seconds": 5.0, "out": [148], "missing": 2, "left_out": 1}}
tell({{"height": height, **report}})
print("pace nonsense", file=sys.stderr, flush=True)
with open(os.environ["CHIP_LOG"], "a") as log:
    log.write(json.dumps([args, cards, height]) + "\\n")
if code := os.environ.get("CHIP_CODE"):
    sys.exit(int(code))
sys.stdin.buffer.read()
"""


PHONE = {"width": 1280, "height": 720}
MOBILE = {**PHONE, "a_packet_time": b"\x3c"}
WATCH = {"width": 320, "height": 240, "a_packet_time": b"\x3c"}


@pytest.mark.parametrize(
    ("asked", "connection", "source"),
    [(PHONE, "home", HIGH), (MOBILE, "away", MEDIUM), (WATCH, "watch", LOW)],
)
async def test_each_connection_gets_the_channel_the_owner_chose(
    view: Open,
    shared: LiveShared,
    fake_ffmpeg: Path,
    notes: list[str],
    asked: dict[str, Any],
    connection: str,
    source: str,
) -> None:
    shared.quality = LiveQuality(Quality.HIGH, Quality.MEDIUM)
    shown = view(**asked)
    assert await shown.start()
    await until(lambda: calls(fake_ffmpeg))
    # A later request changes nothing.
    assert await shown.resize({"width": 1920, "height": 1080})
    assert await shown.resize({"width": 640, "height": 360})
    (used,) = calls(fake_ffmpeg)
    assert source in used
    facts = shown.facts()
    assert facts["connection"] == connection
    assert facts["audio_packet_ms"] == (20 if asked is PHONE else 60)
    assert (f"({connection})" in notes[-1]) is (connection != "home")


async def test_every_quality_is_made_by_the_chip_at_the_same_time(
    view: Open,
    shared: LiveShared,
    fake_ffmpeg: Path,
    chip_log: Path,
    notes: list[str],
) -> None:
    chip_log.with_name("chip.py").write_text(ECHO)
    shared.quality = LiveQuality(Quality.HIGH, Quality.MEDIUM)
    views = [view(**asked) for asked in (WATCH, PHONE, MOBILE)]
    for shown, name in zip(views, ("low", "high", "medium"), strict=True):
        assert await shown.start()
        assert f"from the {name} (info cards) (video chip) channel" in notes[-1]
        assert shown.facts()["channel"] == name
        assert shown.facts()["viewers"] == 1
    assert not calls(fake_ffmpeg)
    assert shared.video
    assert [level.viewers for level in shared.video.levels] == [1, 1, 1]
    # Each has its own bitrate, and its own cards.
    assert [each.facts()["kbps"] for each in views] == [540, 2000, 1000]
    await until(lambda: all(each.facts()["chip"] for each in views))
    for shown, size in zip(views, ((360, 480), (1200, 1600), (720, 960)), strict=True):
        joined: Any = shown.facts()["chip"]
        assert [told["joined"] for told in joined] == [[size[1], shown.facts()["kbps"]]]
        assert shown._level
        assert shown._level.facts().size == size
    # One that is not needed any more ends, the others go on.
    low = shared.video.levels[-1]
    await views[0].stop()
    assert low.viewers == 0
    assert views[0].facts()["channel"] == "low"
    assert [level.viewers for level in shared.video.levels] == [1, 1, 0]
    again = view(**WATCH)
    assert await again.start()
    assert again._level is not low


BEGINS = """
def joined(message):
    for news in ("first", "live"):
        tell({"news": news, "to": message.number})
"""


async def test_a_larger_picture_needs_no_new_start_on_the_chip(
    view: Open, shared: LiveShared, chip_log: Path
) -> None:
    chip_log.with_name("chip.py").write_text(READ + BEGINS + LISTEN)
    shown = view()
    assert await shown.start()
    await until(lambda: shown.facts()["seconds_until"])
    assert shown.facts()["channel"] == "medium"
    assert await shown.resize({"width": 1200, "height": 1600})
    assert (shown.facts()["channel"], shown.facts()["restarts"]) == ("high", 0)
    # It is closed at the same moment.
    await shown.stop()
    assert shared.video is None


async def test_a_weak_connection_gets_a_smaller_picture_and_costs_nobody_else(
    view: Open,
    shared: LiveShared,
    chip_log: Path,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_view, "ADAPT_S", 0.02)
    chip_log.with_name("chip.py").write_text(READ + BEGINS + LISTEN)
    shared.quality = LiveQuality(Quality.HIGH)
    weak, strong = view(**PHONE), view(**PHONE)
    assert await weak.start()
    # It has no picture yet that could change.
    assert weak._level
    assert not weak._change(weak._level)
    lost = 0
    reports: Any = MagicMock(reports=0, round_trip_ms=None)
    reports.take_loss.side_effect = lambda: lost
    weak._reception = reports
    assert await strong.start()
    await until(lambda: weak.facts()["kbps"] == strong.facts()["kbps"] == 6000)
    assert shared.video
    high, medium, low = shared.video.levels
    lost = 30
    await until(lambda: weak.facts()["channel"] == "medium")
    assert (high.viewers, medium.viewers) == (1, 1)
    await until(lambda: weak.facts()["channel"] == "low")
    await until(lambda: strong.facts()["kbps"] == 6000)
    assert medium.viewers == 0
    told: Any = low.pace
    await until(lambda: any("moved" in each for each in told))
    # iOS asks for a larger one, but that would not arrive.
    assert await weak.resize({"width": 1920, "height": 1080})
    assert weak.facts()["channel"] == "low"
    lost = 0
    await until(lambda: weak.facts()["channel"] == "high")
    names = [name for _, name in weak.facts()["channels"]]  # type: ignore[attr-defined]
    assert names == ["high", "medium", "low", "medium", "high"]
    assert [name for _, name in strong.facts()["channels"]] == ["high"]  # type: ignore[attr-defined]
    assert [each.facts()["restarts"] for each in (weak, strong)] == [0, 0]
    assert "from the medium (info cards) (video chip) channel" in notes[-2]


async def test_a_size_without_room_is_replaced_by_one_that_is_there(
    view: Open, shared: LiveShared, chip_log: Path, notes: list[str], ended: MagicMock
) -> None:
    full = """
def joined(message):
    if message.height == 480:
        why = "no memory"
        tell({"gone": message.number, "why": why, "room": False})
"""
    chip_log.with_name("chip.py").write_text(READ + full + LISTEN)
    shared.quality = LiveQuality(Quality.HIGH, Quality.MEDIUM)
    phone, mobile, watch = view(**PHONE), view(**MOBILE), view(**WATCH)
    for shown in (phone, mobile, watch):
        assert await shown.start()
    video = shared.video
    assert video
    await until(lambda: watch.facts()["restarts"])
    assert "No room for the low channel as well: no memory" in notes
    await until(lambda: watch.facts()["viewers"] == 2)
    assert watch.facts()["channel"] == "medium"
    # It stays there, and a third one goes there right away.
    assert await watch.resize({"width": 1920, "height": 1080})
    other = view(**WATCH)
    assert await other.start()
    for shown in (watch, other):
        assert shown.facts()["channel"] == "medium"
    assert (watch.facts()["restarts"], other.facts()["restarts"]) == (1, 0)
    assert (shared.counters.failed, shared.encoder.paused) == (0, False)
    ended.assert_not_called()
    # A size that ends may leave room for it.
    assert [level.full for level in video.levels] == [False, False, True]
    await phone.stop()
    assert [level.full for level in video.levels] == [False] * 3


async def test_high_goes_through_the_chip_but_not_at_night(
    view: Open, shared: LiveShared, chip_log: Path, notes: list[str]
) -> None:
    shared.quality = LiveQuality(Quality.HIGH)
    drawn = view(height=360)
    assert await drawn.start()
    await until(lambda: chip_log.exists() and chip_log.read_text())
    assert json.loads(chip_log.read_text())[2] == 1600
    await drawn.stop()
    # The processor filters the night picture, and full size is too much for it.
    shared.encoder = EncoderSlot(lambda: True)
    assert await view(height=360).start()
    assert "from the medium" in notes[-1]


@pytest.mark.parametrize(
    ("address", "outside"),
    [
        ("192.168.10.7", False),
        ("192.168.2.7", True),
        ("fd00::7", False),
        ("fd01::7", True),
        ("fe80::7", False),
        ("127.0.0.1", False),
        ("nonsense", False),
    ],
)
def test_other_networks_count_as_away_if_the_owner_says_so(
    address: str, *, outside: bool
) -> None:
    networks = [ip_network("192.168.10.0/24"), ip_network("fd00::/64")]
    assert is_outside(networks, address) is outside
    assert not is_outside([], address)
    config = {**PHONE, "address": address}
    expected = Connection.AWAY if outside else Connection.HOME
    quality = LiveQuality(others_away=True, is_other=partial(is_outside, networks))
    assert quality.connection(config) is expected
    # A home can have several networks.
    quality = LiveQuality(is_other=partial(is_outside, networks))
    assert quality.connection(config) is Connection.HOME


@pytest.mark.parametrize("stopped", [False, True])
async def test_a_view_right_after_a_restart_waits_for_the_chip(
    view: Open,
    shared: LiveShared,
    notes: list[str],
    chip_log: Path,
    *,
    stopped: bool,
) -> None:
    shared.encoder.chip = False
    probe = asyncio.create_task(shared.encoder.probe())
    await asyncio.sleep(0)
    shown = view()
    starting = asyncio.create_task(shown.start())
    await asyncio.sleep(0)
    if stopped:
        await shown.stop()
    assert await starting is not stopped
    assert shared.encoder.active is not stopped
    assert stopped or "(info cards) (video chip)" in notes[-1]
    await probe
    assert chip_log.exists()


# Says what it was.
LISTEN = """
while messages.read():
    for height, message in messages:
        if isinstance(message, chip.Join):
            joined(message)
        elif isinstance(message, chip.Move):
            flows(message.height, {"moved": [message.number, message.kbps]})
        elif isinstance(message, (chip.Refresh, chip.Bitrate)):
            flows(height, {type(message).__name__: [*message]})
"""
ECHO = READ + LISTEN


@pytest.fixture
def chip_log(
    shared: LiveShared, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The live view runs on a Pi whose video chip draws the cards."""
    program = tmp_path / "chip.py"
    program.write_text(CHIP)
    log = tmp_path / "chip.log"
    monkeypatch.setattr(ffmpeg, "CHIP_PROGRAM", program)
    monkeypatch.setenv("CHIP_LOG", str(log))
    shared.cards = _cards
    shared.encoder = EncoderSlot(lambda: False, always=True)
    shared.encoder.chip = True
    return log


@pytest.mark.parametrize(
    ("height", "shows", "asked"),
    [(1600, 1600, {}), (360, 960, {}), (1600, 1600, {"a_packet_time": b"\x3c"})],
)
async def test_the_chip_draws_cards_into_the_full_picture(
    view: Open,
    shared: LiveShared,
    notes: list[str],
    chip_log: Path,
    height: int,
    shows: int,
    asked: dict[str, Any],
) -> None:
    shown = view(height=height, **asked)
    assert await shown.start()
    await until(lambda: chip_log.exists() and chip_log.read_text())
    assert shared.encoder.active
    assert "(info cards) (video chip)" in notes[-1]
    await until(lambda: shown.facts()["chip"])
    assert (shown.facts()["fps"], shown.facts()["pictures_missed"]) == (29.6, None)
    await shown.stop()
    assert not shared.encoder.active
    # It starts with little, and with less when away.
    assert shown.facts()["kbps"] == (1000 if asked else 2000)
    args, cards, made = json.loads(chip_log.read_text())
    assert args[:5] == ["--fps", "30", "--heights", "1600x960x480", "--"]
    # Every size is made of the largest one.
    assert HIGH in args
    assert (cards, made) == (1, shows)


# Says what the buffer has, then that a picture was sent.
STARTED = f"""{READ}
def joined(message):
    who, height = message.number, message.height
    stored = os.read(int(args[args.index("--start") + 1]), 1 << 20)
    tell({{"news": "first", "to": who}})
    flows(height, {{"missing": 1, "left_out": 42}})
    tell({{"news": "live", "to": who}})
    flows(height, {{"missing": 1, "left_out": 42}})
    flows(height, {{"stored": len(stored), "missing": 1, "left_out": 2}})
{LISTEN}"""


@pytest.mark.parametrize("height", [1600, 720])
async def test_a_view_starts_with_the_video_buffer(
    view: Open,
    shared: LiveShared,
    chip_log: Path,
    monkeypatch: pytest.MonkeyPatch,
    height: int,
) -> None:
    monkeypatch.setattr(live_view, "ADAPT_S", 0.02)
    chip_log.with_name("chip.py").write_text(STARTED)
    keyframe = bytes((0x47, 0x41, 0, 0x30, 1, 0x40)).ljust(188, b"\xff")
    shared.buffer = TsPrebuffer(HIGH, 12)
    shown = view(height=height)
    assert await shown.start()
    assert not shown.facts()["from_buffer"]  # it is empty
    await shown.stop()

    # Every size is made of the buffer's High.
    shared.buffer.feed(keyframe)
    shown = view(height=height)
    assert await shown.start()
    most = 6000 if height == 1600 else 2160

    def facts() -> Any:
        return shown.facts()

    def rates() -> list[int]:
        return [told["Bitrate"][0] for told in facts()["chip"] if "Bitrate" in told]

    await until(lambda: rates()[-1:] == [most])
    assert facts()["kbps"] == most
    assert facts()["from_buffer"]
    assert list(facts()["seconds_until"]) == ["first", "live"]
    assert 0 < facts()["seconds_until"]["first"] < 10
    assert facts()["chip"][2]["stored"] == 188
    # Those that the start in fast motion left out do not count.
    assert facts()["pictures_missed"] == 3
    assert shown._level
    said = shown._level.facts()
    assert (said.fps, said.missing, said.lost, said.kbps) == (30, 3, None, most)
    assert (said.asked, said.connection, said.quality) == (
        (640, height),
        "home",
        "auto",
    )
    assert rates() == ([4000, most] if most > 4000 else [most])
    assert shared.buffer.pull.watched
    await shown.stop()
    assert not shared.buffer.pull.watched
    shown.told("first")  # one more on its way


@pytest.mark.usefixtures("chip_log")
async def test_a_stream_that_cannot_be_read_in_haste_gets_more_time(
    view: Open,
    shared: LiveShared,
    chip_log: Path,
    ended: MagicMock,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chip_log.with_name("chip.py").write_text(ARGS + "sys.exit(3)")
    shared.buffer = TsPrebuffer(HIGH, 12)
    shared.buffer.feed(bytes((0x47, 0x41, 0, 0x30, 1, 0x40)).ljust(188, b"\xff"))
    # The program ends by itself.
    real = asyncio.create_subprocess_exec

    async def started(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real(*args, **kwargs)
        assert process.stdin is not None
        process.stdin.close()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", started)
    monkeypatch.setattr(shared, "cards", lambda *_: [])
    shared.look = lambda: Look(brightness=30)
    shared.encoder.tones = True
    assert await view(height=1600).start()
    # Without haste there is nothing else to try: the camera is not there.
    await until(lambda: ended.called)
    hasty, patient = chip_log.read_text().split("]][[")
    assert "500000" in hasty
    assert "500000" not in patient
    assert "--start" in patient
    assert sum("needs more time" in note for note in notes) == 1
    assert not shared.hasty
    assert not shared.encoder.paused


@pytest.mark.usefixtures("chip_log")
async def test_nothing_is_left_behind_if_the_chip_cannot_start(
    view: Open, shared: LiveShared, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared.buffer = TsPrebuffer(HIGH, 12)
    shared.buffer.feed(bytes((0x47, 0x41, 0, 0x30, 1, 0x40)).ljust(188, b"\xff"))
    monkeypatch.setattr(sys, "executable", "/nonexistent/python")

    def files() -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    before = files()
    assert not await view(height=1600).start()
    assert files() <= before
    assert not shared.buffer.pull.watched


# Without cards nothing comes on stdin at first.
ARGS = """
import json, os, sys
with open(os.environ["CHIP_LOG"], "a") as log:
    log.write(json.dumps([sys.argv[1:]]))
sys.stdin.buffer.read()
"""


async def test_the_chip_gives_the_video_its_look(
    view: Open, shared: LiveShared, notes: list[str], chip_log: Path
) -> None:
    chip_log.with_name("chip.py").write_text(ARGS)

    async def args() -> list[str]:
        chip_log.unlink(missing_ok=True)
        shown = view()
        assert await shown.start()
        await until(lambda: chip_log.exists() and chip_log.read_text())
        await shown.stop()
        used: list[str] = json.loads(chip_log.read_text())[0]
        return used

    shared.look = lambda: Look(brightness=30)
    # The chip was tried and cannot do it: cards only.
    assert "--tone" not in await args()
    shared.encoder.tones = True
    assert "--tone" in await args()
    # The look alone is reason enough, unless it changes nothing.
    shared.cards = lambda _view, _at, _facts: []
    assert "--tone" in await args()
    assert "(info cards)" not in notes[-1]
    assert "(video chip)" in notes[-1]
    shared.look = lambda: Look(sharpness=30)
    shown = view()
    assert await shown.start()
    assert shown.facts()["video"] == "copy"


@pytest.mark.usefixtures("chip_log")
async def test_a_larger_picture_does_not_interrupt_the_chip(
    view: Open, pids: Path
) -> None:
    shown = view(height=360)
    assert await shown.start()
    assert await shown.resize({"width": 1280, "height": 720})
    facts = shown.facts()
    assert facts["restarts"] == 0
    assert facts["asked_for"] == "1280x720@30"


async def test_the_chip_makes_a_keyframe_on_request(
    view: Open, chip_log: Path, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    chip_log.with_name("chip.py").write_text(ECHO)
    shown = view(v_srtp_key=base64.b64encode(KEY).decode())
    assert await shown.start()
    phone = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )

    def asks(times: int) -> None:
        for _ in range(times):
            data = phone.protect_rtcp(report(lost=1, share=1, jitter=0))
            sock.sendto(data, ("127.0.0.1", port))

    def facts() -> Any:
        return shown.facts()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # Two at once are one keyframe.
        asks(2)
        await until(lambda: facts()["received"]["keyframe_requests"] == 2)
        assert facts()["keyframes_on_request"] == 1
        monkeypatch.setattr(shared_video, "REFRESH_S", 0)
        # The first one can still be on its way.
        assert shown._reception
        shown._reception.round_trip_ms = (60_000, 60_000, 60_000)
        asks(1)
        await until(lambda: facts()["received"]["keyframe_requests"] == 3)
        assert facts()["keyframes_on_request"] == 1
        shown._reception.round_trip_ms = (0, 0, 0)
        asks(1)
        await until(lambda: facts()["keyframes_on_request"] == 2)
    await until(
        lambda: ["Refresh" in told for told in facts()["chip"]][1:] == [True] * 2
    )
    await shown.stop()
    shown._refresh()  # one more on its way
    assert facts()["keyframes_on_request"] == 2


@pytest.mark.usefixtures("chip_log")
@pytest.mark.parametrize("code", [0, 1])
async def test_a_broken_chip_never_costs_the_live_view(
    view: Open,
    shared: LiveShared,
    ended: MagicMock,
    pids: Path,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    # However long it worked.
    monkeypatch.setattr(live_view, "EARLY_FAILURE_S", 0)
    monkeypatch.setenv("CHIP_CODE", str(code))
    assert await view(height=1600).start()
    if code:
        await until(lambda: running(pids))
        assert notes[-1].endswith("from the high channel")
        assert shared.encoder.paused
        ended.assert_not_called()
    else:  # it is the camera that has nothing more to send
        await until(lambda: ended.called)
        assert not shared.encoder.paused


async def test_a_chip_that_had_worked_gets_one_more_try(
    view: Open,
    shared: LiveShared,
    chip_log: Path,
    ended: MagicMock,
    notes: list[str],
) -> None:
    fails = """
def joined(message):
    tell({"news": "live", "to": message.number})
    if message.height == 1600:
        sys.exit("the reason")
"""
    chip_log.with_name("chip.py").write_text(READ + fails + LISTEN)
    shared.quality = LiveQuality(Quality.HIGH, Quality.MEDIUM)
    other = view(**MOBILE)
    assert await other.start()
    await until(lambda: other.facts()["seconds_until"])
    shown = view(**PHONE)
    assert await shown.start()
    # At first all of them start again, then they get the camera's own video.
    await until(lambda: shared.encoder.paused)
    failed = [note for note in notes if "Encoding failed" in note]
    assert failed == [
        "Encoding failed, trying again",
        "Encoding failed, going on with the normal picture",
    ]
    assert "Live view ffmpeg ended (1): the reason" in notes
    await until(lambda: other.facts()["video"] == shown.facts()["video"] == "copy")
    assert shared.encoder.failures == 2
    ended.assert_not_called()


async def test_a_chip_that_hangs_costs_only_the_cards(
    view: Open,
    shared: LiveShared,
    chip_log: Path,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A program that waits for the chip inside of the kernel cannot be killed."""
    slot = shared.encoder = EncoderSlot(lambda: False, always=True)
    slot.chip = True
    first = view()
    assert await first.start()
    await until(chip_log.exists)
    freed = asyncio.Event()
    stop = ffmpeg.stop_process

    async def hang(proc: asyncio.subprocess.Process, grace: float) -> None:
        await freed.wait()
        await stop(proc, grace)

    monkeypatch.setattr(shared_video, "stop_process", hang)
    monkeypatch.setattr(shared_video, "STUCK_S", 0.05)
    await first.stop()
    assert notes[-1] == "The video chip hangs"
    # Nobody else may use it, so the next one gets the camera's own video.
    second = view()
    assert await second.start()
    assert second.facts()["video"] == "copy"
    await second.stop()
    assert slot.active
    owner = slot._owner
    assert isinstance(owner, shared_video.SharedVideo)
    assert owner._process is not None
    await stop(owner._process)
    await until(lambda: not slot.active)
    assert notes[-1] == "The video chip is free again"


async def test_devices_share_what_the_chip_makes(
    view: Open,
    shared: LiveShared,
    chip_log: Path,
    notes: list[str],
    ended: MagicMock,
) -> None:
    chip_log.with_name("chip.py").write_text(ECHO)
    shared.quality = LiveQuality(Quality.MEDIUM, Quality.MEDIUM)
    first, second = view(**PHONE), view(**MOBILE)
    assert await first.start()
    assert first.facts()["kbps"] == 2000
    assert await second.start()
    assert shared.video
    level: Any = shared.video.level_for(1280)
    assert "(info cards) (video chip) (2 viewers)" in notes[-1]

    def said() -> list[Any]:
        return [told.get("joined") or told["Bitrate"] for told in level.pace]

    # What arrives everywhere is right for all.
    await until(lambda: said() == [[960, 2000], [960, 1000]])
    assert first.facts()["kbps"] == second.facts()["kbps"] == 1000
    about = level.facts()
    assert (about.viewers, about.asked, about.connection) == (2, None, None)
    # The one that opened it can go.
    await first.stop()
    assert first.facts()["viewers"] == 2
    assert shared.encoder.active
    about = level.facts()
    assert (about.viewers, about.asked, about.connection) == (1, (1280, 720), "away")
    # Nobody has to go twice.
    await level.leave(1)
    await second.stop()
    assert not shared.encoder.active
    assert not shared.video
    assert not level.refresh(-60)
    ended.assert_not_called()


async def test_devices_can_come_and_go_while_the_chip_starts(
    view: Open, shared: LiveShared, chip_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chip_log.with_name("chip.py").write_text(ECHO)
    go_on = asyncio.Event()
    create = asyncio.create_subprocess_exec
    started = 0

    async def slow(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        nonlocal started
        started += 1
        await go_on.wait()
        return await create(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow)
    first, second, third = view(**PHONE), view(**PHONE), view(**PHONE)
    starting = [asyncio.create_task(each.start()) for each in (first, second)]
    await until(lambda: started)
    leaving = asyncio.create_task(first.stop())
    await asyncio.sleep(0)
    go_on.set()
    assert await asyncio.gather(*starting) == [False, True]
    await leaving
    assert (started, second.facts()["viewers"]) == (1, 2)
    # One that opens while the last one goes waits until the chip is free.
    video = shared.video
    assert video
    leaving = asyncio.create_task(second.stop())
    await asyncio.sleep(0)
    assert video.closing
    assert not video.closed.is_set()
    assert await third.start()
    assert video.closed.is_set()
    await leaving
    assert started == 2
    assert third.facts()["video"] == "chip"


async def test_a_device_that_gets_nothing_starts_again_without_the_others(
    view: Open, shared: LiveShared, chip_log: Path, ended: MagicMock
) -> None:
    gone = """
def joined(message):
    if message.number > 1:
        tell({"gone": message.number, "why": "no route"})
"""
    chip_log.with_name("chip.py").write_text(READ + gone + LISTEN)
    first, second = view(**PHONE), view(**PHONE)
    assert await first.start()
    assert await second.start()
    # It tries that twice.
    await until(lambda: ended.called)
    ended.assert_called_once_with()
    assert (first.facts()["restarts"], second.facts()["restarts"]) == (0, 2)
    video = shared.video
    assert video
    assert video.level_for(1280).viewers == 1
    assert shared.counters.failed == 3
    assert not shared.encoder.paused
    video._report('{"gone": 9, "why": "it left before"}')
    assert shared.counters.failed == 3


async def test_devices_share_the_night_picture(
    view: Open, shared: LiveShared, chip_log: Path, notes: list[str]
) -> None:
    dark = False
    slot = shared.encoder = EncoderSlot(lambda: dark, always=True)
    slot.chip = slot.chip_night = True
    shared.look = lambda: Look(denoise=50)

    async def args(**config: Any) -> tuple[LiveView, list[str]]:
        chip_log.unlink(missing_ok=True)
        shown = view(**config)
        assert await shown.start()
        await until(lambda: chip_log.exists() and chip_log.read_text())
        return shown, json.loads(chip_log.read_text())[0]

    by_day, used = await args(height=720)
    assert "--raw" not in used
    # The chip shows one video: who comes after dusk sees what the others see.
    dark = True
    late = view(height=720)
    assert await late.start()
    assert late.facts()["video"] == "chip"
    for each in (by_day, late):
        await each.stop()
    first, used = await args(height=360)
    assert used[:6] == ["--fps", "15", "--heights", "1280x480", "--raw", "960x1280"]
    assert MEDIUM in used
    assert "fps=15,scale=960:1280," in (filters := used[used.index("-vf") + 1])
    assert "hqdn3d=12:9:12:9" in filters
    assert "--tone" not in used
    assert "(info cards) (night picture) (video chip)" in notes[-1]
    second = view(height=1600)
    assert await second.start()
    assert "(night picture) (video chip) (2 viewers)" in notes[-1]
    for shown in (first, second):
        facts = shown.facts()
        assert (facts["video"], facts["channel"]) == ("chip_night", "medium")
        assert (facts["viewers"], facts["pictures_missed"]) == (2, None)
    # A small one is worth more than by day: there is always grain.
    watch = view(**WATCH)
    assert await watch.start()
    assert (watch.facts()["channel"], watch.facts()["kbps"]) == ("low", 1500)
    for each in (first, second, watch):
        await each.stop()

    # From High the processor can only make a smaller one.
    shared.sources = lambda: Sources(HIGH, None, LOW)
    shown, used = await args(height=1600)
    assert HIGH in used
    assert used[3:6] == ["1024x480", "--raw", "768x1024"]
    assert shown.facts()["channel"] == "high"


async def test_the_chip_decodes_the_high_channel_for_the_night_picture(
    view: Open, shared: LiveShared, chip_log: Path, notes: list[str]
) -> None:
    fails = """
import time
def joined(message):
    if "--filter" in args:
        tell({"news": "live", "to": message.number})
        # They count from the second report on.
        flows(message.height, {})
        flows(message.height, {"missing": 1, "left_out": 2})
        time.sleep(0.2)
        sys.exit("the reason")
"""
    program = chip_log.with_name("chip.py")
    shared.encoder = EncoderSlot(lambda: True)
    shared.encoder.chip_night = shared.encoder._chip_fine = True
    # The buffer of the high channel, by night as well.
    shared.buffer = TsPrebuffer(HIGH, 12)
    shared.buffer.feed(bytes((0x47, 0x41, 0, 0x30, 1, 0x40)).ljust(188, b"\xff"))
    shown = view(height=1600)
    assert await shown.start()
    await until(lambda: chip_log.exists() and chip_log.read_text())
    used = json.loads(chip_log.read_text())[0]
    assert used[:6] == ["--fps", "15", "--heights", "1280x480", "--raw", "960x1280"]
    assert {"--filter", "--start", HIGH} < {*used}
    facts = shown.facts()
    assert (facts["video"], facts["channel"]) == ("chip_night", "high")
    assert facts["from_buffer"]
    await shown.stop()

    # If that fails, the medium channel is still there.
    program.write_text(READ + fails + LISTEN)
    shown = view(height=1600)
    assert await shown.start()
    await until(lambda: shown.facts()["pictures_missed"] == 3)
    await until(lambda: shown.facts()["channel"] == "medium")
    assert "Encoding failed, going on with the medium channel" in notes
    assert "Live view ffmpeg ended (1): the reason" in notes
    assert shown.facts()["video"] == "chip_night"
    assert not shared.encoder.paused


async def test_the_night_picture_starts_with_its_own_buffer(
    view: Open, shared: LiveShared, chip_log: Path
) -> None:
    chip_log.with_name("chip.py").write_text(STARTED)
    shared.encoder = EncoderSlot(lambda: True)
    shared.encoder.chip_night = True
    keyframe = bytes((0x47, 0x41, 0, 0x30, 1, 0x40)).ljust(188, b"\xff")
    # The other one holds a channel that is too large for the processor.
    shared.buffer = TsPrebuffer(HIGH, 12)
    shared.buffer.feed(keyframe)
    shared.night_buffer = TsPrebuffer(MEDIUM, 12)

    async def from_buffer() -> bool:
        shown = view()
        assert await shown.start()
        buffered = bool(shown.facts()["from_buffer"])
        if buffered:
            await until(lambda: "live" in str(shown.facts()["seconds_until"]))
        await shown.stop()
        return buffered

    assert not await from_buffer()
    shared.night_buffer.feed(keyframe)
    assert await from_buffer()
    assert not shared.night_buffer.pull.watched
    assert not shared.night_buffer._replays
    # Without the medium channel it has nothing to offer.
    shared.sources = lambda: Sources(HIGH, None, LOW)
    assert not await from_buffer()


async def test_the_night_picture_needs_no_cards(
    view: Open, shared: LiveShared, chip_log: Path, notes: list[str]
) -> None:
    chip_log.with_name("chip.py").write_text(ARGS)
    shared.encoder = EncoderSlot(lambda: True)
    shared.encoder.chip_night = True
    shared.cards = lambda _view, _at, _facts: []
    shown = view()
    assert await shown.start()
    assert "(night picture) (video chip)" in notes[-1]
    assert "(info cards)" not in notes[-1]
    assert shared.encoder.active
