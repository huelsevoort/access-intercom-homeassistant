"""The live view by itself, without a HomeKit accessory: a stand-in ffmpeg
sends, and a socket plays the iPhone."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from collections.abc import AsyncGenerator, Callable, Sequence
from functools import partial
from ipaddress import ip_network
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pylibsrtp
import pytest

from custom_components.unifi_access_intercom.hap import chip, ffmpeg, live_view
from custom_components.unifi_access_intercom.hap import overlay as drawing
from custom_components.unifi_access_intercom.hap.encoder_slot import EncoderSlot
from custom_components.unifi_access_intercom.hap.ffmpeg import Sources
from custom_components.unifi_access_intercom.hap.live import TalkbackReceiver
from custom_components.unifi_access_intercom.hap.live_view import LiveShared, LiveView
from custom_components.unifi_access_intercom.hap.look import Look
from custom_components.unifi_access_intercom.hap.overlay import (
    Card,
    Place,
    Placed,
    VideoFacts,
    View,
)
from custom_components.unifi_access_intercom.hap.quality import (
    Connection,
    LiveQuality,
    Quality,
    is_outside,
)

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


def report(*, lost: int, share: int, jitter: int) -> bytes:
    """What a controller reports about the video, and other things it says.

    It asks for a keyframe, for 1000 kbit/s, and says something unknown.
    """
    block = (5).to_bytes(4) + bytes([share]) + lost.to_bytes(3, signed=True)
    block += bytes(4) + jitter.to_bytes(4) + bytes(8)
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
    assert shared.counters.newest is shown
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
        "channel": "low",
        "connection": "home",
        "other_network": False,
        "audio_packet_ms": 20,
        "video": "copy",
        "restarts": 0,
        "received": {
            "reports": 2,
            "unreadable": 1,
            "packets_lost": 9,
            "worst_loss_percent": 25,
            "jitter": 900,
            "worst_jitter": 2700,
            "keyframe_requests": 2,
            "wanted_kbps": 1000,
            "other_feedback": {"picture 15": 2},
        },
        "keyframes_on_request": 0,  # the camera's own video has its own rhythm
        "chip": [],
    }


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
    assert "hqdn3d=12:0:12:0" in await filters()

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


# Stands in for chip.py: notes its arguments and what comes on stdin.
CHIP = """
import json, os, sys
with open(os.environ["CHIP_LOG"], "a") as log:
    data = sys.stdin.buffer.read1()
    print('pace {"seconds": 5.0}\\npace nonsense', file=sys.stderr, flush=True)
    log.write(json.dumps([sys.argv[1:], len(data)]) + "\\n")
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


async def test_a_view_that_stays_small_leaves_the_chip_to_others(
    view: Open, shared: LiveShared, fake_ffmpeg: Path, chip_log: Path
) -> None:
    shared.quality = LiveQuality(away=Quality.LOW)
    for small in (view(**WATCH), view(**MOBILE)):
        assert await small.start()
        assert not shared.encoder.active
    await until(lambda: len(calls(fake_ffmpeg)) == 2)
    assert all(LOW in used and "-vf" not in used for used in calls(fake_ffmpeg))
    assert not chip_log.exists()
    # At night such a picture is filtered like any other.
    shared.encoder = EncoderSlot(lambda: True)
    night = view(**WATCH)
    assert await night.start()
    assert shared.encoder.active
    await night.stop()
    # Without the Low channel nothing is small.
    shared.encoder = EncoderSlot(lambda: False, always=True)
    shared.encoder.chip = True
    shared.sources = lambda: Sources(HIGH, MEDIUM)
    assert await view(**WATCH).start()
    assert shared.encoder.active


async def test_high_goes_through_the_chip_but_not_at_night(
    view: Open, shared: LiveShared, chip_log: Path, notes: list[str]
) -> None:
    shared.quality = LiveQuality(Quality.HIGH)
    drawn = view(height=360)
    assert await drawn.start()
    await until(lambda: chip_log.exists() and chip_log.read_text())
    assert HIGH in json.loads(chip_log.read_text())[0]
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


# Says so when it is asked for a keyframe; reads what comes as chip.py does.
ECHO = f"""
import sys
sys.path.insert(0, {str(Path(chip.__file__).parent)!r})
import chip
data, asked = bytearray(), 0
while block := sys.stdin.buffer.read1():
    data += block
    while data:
        if data.startswith(chip.KEYFRAME_MESSAGE):
            del data[:len(chip.KEYFRAME_MESSAGE)]
            asked += 1
            print('pace {{"keyframe": %d}}' % asked, file=sys.stderr, flush=True)
        elif chip.read_cards(data) is None:
            break
"""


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
    ("height", "source", "kbps"), [(1600, HIGH, 6000), (360, MEDIUM, 3840)]
)
async def test_the_chip_draws_cards_into_the_full_picture(
    view: Open,
    shared: LiveShared,
    notes: list[str],
    chip_log: Path,
    height: int,
    source: str,
    kbps: int,
) -> None:
    shown = view(height=height)
    assert await shown.start()
    await until(lambda: chip_log.exists() and chip_log.read_text())
    assert shared.encoder.active
    assert "(info cards) (video chip)" in notes[-1]
    await until(lambda: shown.facts()["chip"] == [{"seconds": 5.0}])
    await shown.stop()
    assert not shared.encoder.active
    args, cards = json.loads(chip_log.read_text())
    assert args[:4] == ["--fps", "30", "--kbps", str(kbps)]
    assert source in args
    assert cards > 1000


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
        monkeypatch.setattr(live_view, "REFRESH_S", 0)
        asks(1)
        await until(lambda: facts()["keyframes_on_request"] == 2)
    await until(lambda: facts()["chip"] == [{"keyframe": n} for n in (1, 2)])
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
