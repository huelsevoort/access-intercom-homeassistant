"""Live views, Talkback and snapshots of the HomeKit doorbell, without
Home Assistant: what happens when an iPhone or ffmpeg goes away."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import shutil
import socket
import subprocess
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pylibsrtp
import pytest

from custom_components.unifi_access_intercom.hap import accessory as module
from custom_components.unifi_access_intercom.hap import live
from custom_components.unifi_access_intercom.hap.accessory import (
    DoorbellHooks,
    IntercomDoorbell,
    SnapshotError,
)
from custom_components.unifi_access_intercom.hap.ffmpeg import (
    Sources,
    live_args,
    read_errors,
)
from custom_components.unifi_access_intercom.hap.live import (
    LiveView,
    Reception,
    TalkbackReceiver,
    UdpListener,
)
from custom_components.unifi_access_intercom.hap.server import DoorbellServer
from custom_components.unifi_access_intercom.hap.talkback import rtp_header

from .test_hap import HIGH, LOW, MEDIUM, calls, fake_ffmpeg, until

__all__ = ["fake_ffmpeg"]

pytestmark = pytest.mark.usefixtures("socket_enabled", "fake_ffmpeg")

KEY = bytes(range(30))


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def notes() -> list[str]:
    return []


@pytest.fixture
def channels() -> list[Sources]:
    """The channels known now, as the only item; a test may exchange it."""
    return [Sources(HIGH, MEDIUM, LOW)]


@pytest.fixture
async def doorbell(
    tmp_path: Path, notes: list[str], channels: list[Sources]
) -> AsyncGenerator[IntercomDoorbell]:
    """A doorbell that is set up but not served."""
    server = DoorbellServer(
        name="Test",
        sources=lambda: channels[0],
        address="127.0.0.1",
        port=0,
        persist_file=str(tmp_path / "state"),
        hooks=DoorbellHooks(note=notes.append),
        lock=False,
        info=module.AccessoryInfo(),
        loop=asyncio.get_running_loop(),
        on_pairing_changed=lambda _paired: None,
        advertise=False,
    )
    server.setup()
    yield server.accessory
    await server.accessory.stop()


def open_session(
    doorbell: IntercomDoorbell, **config: Any
) -> tuple[UUID, dict[str, Any], dict[str, Any]]:
    """What HAP-python has once the controller asked for a live view."""
    session_id = uuid4()
    receiver = doorbell.create_talkback_receiver(session_id, KEY, False, "127.0.0.1")
    session: dict[str, Any] = {
        "id": session_id,
        "stream_idx": 0,
        "audio_backchannel": receiver,
    }
    doorbell.sessions[session_id] = session
    return (
        session_id,
        session,
        {
            "address": "127.0.0.1",
            "v_port": free_udp_port(),
            "a_port": 9,
            "v_srtp_key": "v",
            "a_srtp_key": "a",
            "width": 640,
            "height": 360,
            "fps": 30,
            "a_payload_type": 110,
            **config,
        },
    )


def report(*, lost: int, share: int, jitter: int) -> bytes:
    """What a controller reports about the video, then asks for a keyframe."""
    block = (5).to_bytes(4) + bytes([share]) + lost.to_bytes(3, signed=True)
    block += bytes(4) + jitter.to_bytes(4) + bytes(8)
    return (
        b"\x81\xc9\0\x07" + bytes(4) + block + b"\x81\xce\0\x02" + bytes(4) + bytes(4)
    )


async def test_diagnostics_say_how_the_video_arrives(
    doorbell: IntercomDoorbell,
) -> None:
    _, session, config = open_session(
        doorbell,
        v_srtp_key=base64.b64encode(KEY).decode(),
        v_max_bitrate=(2000).to_bytes(2, "little"),
    )
    assert await doorbell.start_stream(session, config)
    running = doorbell.status.last_live
    assert running is session["live"]
    phone = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for data in (
            phone.protect_rtcp(report(lost=7, share=64, jitter=2700)),
            phone.protect_rtcp(report(lost=9, share=0, jitter=900)),
            b"\x81\xc9 nothing one could read",
        ):
            sock.sendto(data, ("127.0.0.1", config["v_port"]))
        await until(lambda: running.reception.unreadable == 1)
    running.take_pace('{"seconds": 5.0}')
    running.take_pace("nonsense")
    facts = running.facts()
    assert facts == {
        "asked_for": "640x360@30",
        "asked_for_kbps": 2000,
        "channel": "low",
        "video": "copy",
        "restarts": 0,
        "received": {
            "reports": 2,
            "unreadable": 1,
            "packets_lost": 9,
            "worst_loss_percent": 25,
            "jitter_ms": 10,
            "worst_jitter_ms": 30,
            "keyframe_requests": 2,
        },
        "chip": [{"seconds": 5.0}],
    }
    await doorbell.stop_stream(session)


def test_reports_that_are_cut_off() -> None:
    reception = Reception(KEY)
    phone = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )
    reception.packet(phone.protect_rtcp(b"\x81\xc9\0\x07" + bytes(12)))
    assert reception.reports == reception.unreadable == 0
    assert Reception.of({}) is None


async def test_live_view_ends_once_the_iphone_is_gone(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch, notes: list[str]
) -> None:
    monkeypatch.setattr(module, "CHECK_S", 0.05)
    monkeypatch.setattr(live, "IDLE_S", 0.4)
    session_id, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    running: LiveView = session["live"]
    proc = running.process
    assert proc is not None
    # Never heard: a network may drop the reports, so the view goes on.
    await asyncio.sleep(0.5)
    assert proc.returncode is None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone:
        for _ in range(8):
            phone.sendto(b"\x81\xc9report", ("127.0.0.1", config["v_port"]))
            await asyncio.sleep(0.1)
        assert proc.returncode is None
        assert session_id in doorbell.sessions
    await until(lambda: proc.returncode is not None)
    await until(lambda: session_id not in doorbell.sessions)
    assert doorbell.status.live_abandoned == 1
    assert doorbell.status.live_failed == 0
    assert any("the controller is gone" in note for note in notes)
    # The port is free again.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", config["v_port"]))  # noqa: S104


def test_live_view_nobody_reports_on_ends_after_an_hour() -> None:
    view = LiveView("x", {}, started=100.0)
    assert view.silent_since(100 + live.UNHEARD_S - 1) is None
    assert view.silent_since(100 + live.UNHEARD_S) == "it never reported back"


async def test_live_view_frees_the_session_when_ffmpeg_dies(
    doorbell: IntercomDoorbell,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "rtp")
    session_id, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    await until(lambda: session_id not in doorbell.sessions)
    assert doorbell.status.live_failed == 1
    assert "Live view ffmpeg ended (1): fake failure" in caplog.text
    # Ending it once more changes nothing.
    await doorbell._end_live(session_id)
    assert doorbell.status.live_failed == 1


async def test_live_view_that_cannot_start_leaves_nothing_behind(
    doorbell: IntercomDoorbell, caplog: pytest.LogCaptureFixture
) -> None:
    _, session, config = open_session(doorbell)
    doorbell._ffmpeg = "/nonexistent/ffmpeg"
    assert not await doorbell.start_stream(session, config)
    assert "Live view could not start" in caplog.text
    assert "live" not in session
    assert "audio_backchannel" not in session


async def test_live_view_grows_but_never_shrinks(
    doorbell: IntercomDoorbell,
    fake_ffmpeg: Path,
    channels: list[Sources],
) -> None:
    _, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    await until(lambda: len(calls(fake_ffmpeg)) == 1)
    view: LiveView = session["live"]
    first = view.process
    # A reconfiguration holds only what changes.
    assert await doorbell.reconfigure_stream(session, {"width": 480, "height": 270})
    assert view.process is first
    assert await doorbell.reconfigure_stream(session, {"width": 1280, "height": 720})
    assert view.source == MEDIUM
    await until(lambda: len(calls(fake_ffmpeg)) == 2)
    assert view.process is not first
    second = view.process
    assert await doorbell.reconfigure_stream(session, {"width": 640, "height": 360})
    assert view.process is second
    assert await doorbell.reconfigure_stream(session, {"width": 1200, "height": 1600})
    assert view.source == HIGH
    await until(lambda: len(calls(fake_ffmpeg)) == 3)
    third = view.process
    channels[0] = Sources("rtsps://192.0.2.1:7441/new")
    assert await doorbell.reconfigure_stream(session, {"width": 1200, "height": 1600})
    assert view.process is third
    await doorbell.stop_stream(session)
    args = calls(fake_ffmpeg)
    assert [a[a.index("-seq") + 1] for a in args] == ["0", "16384", "32768"]
    assert args[2][-1] == args[0][-1]
    assert doorbell.status.live_failed == 0


async def test_live_view_growing_can_fail(doorbell: IntercomDoorbell) -> None:
    _, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    doorbell._ffmpeg = "/nonexistent/ffmpeg"
    assert not await doorbell.reconfigure_stream(session, {"height": 720})
    assert "live" not in session


async def test_live_view_works_while_the_report_port_is_taken(
    doorbell: IntercomDoorbell,
) -> None:
    _, session, config = open_session(doorbell)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("0.0.0.0", config["v_port"]))  # noqa: S104
        assert await doorbell.start_stream(session, config)
        assert session["live"].rtcp is None
        await doorbell.stop_stream(session)


async def test_stopping_the_doorbell_ends_its_live_views(
    doorbell: IntercomDoorbell,
) -> None:
    _, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    proc = session["live"].process
    await doorbell.stop()
    assert proc.returncode is not None
    assert not doorbell.sessions
    assert not doorbell._tasks


async def test_stop_right_after_a_write_ends(doorbell: IntercomDoorbell) -> None:
    """HAP-python's own way of waiting for the write would freeze the loop."""
    driver = doorbell.driver
    await driver.async_start()
    written: asyncio.Future[None] = driver.loop.create_future()

    async def stop() -> None:
        # The write is done just before the driver looks for unfinished ones.
        driver.loop.call_soon(written.set_result, None)

    gather, rounds = asyncio.gather, 0

    def counted(*tasks: Any, **kwargs: Any) -> Any:
        nonlocal rounds
        rounds += 1
        assert rounds < 100, "waits for a finished write forever"
        return gather(*tasks, **kwargs)

    with (
        patch.object(driver.loop, "run_in_executor", return_value=written),
        patch.object(doorbell, "stop", stop),
        patch.object(asyncio, "gather", counted),
    ):
        driver.async_persist()
        await driver.async_stop()
    assert written.done()
    assert not driver._persist_tasks


async def test_voice_is_decrypted_on_the_event_loop() -> None:
    heard = 0
    payloads: list[bytes] = []

    def on_heard() -> None:
        nonlocal heard
        heard += 1

    receiver = TalkbackReceiver(
        asyncio.get_running_loop(), KEY, "127.0.0.1", payloads.append
    )
    receiver.on_heard = on_heard
    receiver.start({})
    phone_srtp = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )
    target = ("127.0.0.1", receiver.local_port)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone:
        for seq in range(3):
            packet = rtp_header(seq, seq * 480, 7) + bytes([seq]) * 40
            phone.sendto(phone_srtp.protect(packet), target)
        phone.sendto(b"\x81\xc9report", target)
        phone.sendto(b"\x80\x6e" + bytes(60), target)  # wrong key
        phone.sendto(b"?", target)
        await until(lambda: heard == 6)
    assert payloads == [bytes([seq]) * 40 for seq in range(3)]
    assert receiver.rejected == 2
    receiver.stop()
    receiver.stop()


async def test_listener_ignores_other_senders() -> None:
    packets: list[bytes] = []
    listener = UdpListener(asyncio.get_running_loop(), "192.0.2.5", packets.append)
    listener.start()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
        stranger.sendto(b"hello", ("127.0.0.1", listener.port))
    await asyncio.sleep(0.05)
    assert packets == []
    listener.close()


async def test_pictures_are_shared_and_kept(
    doorbell: IntercomDoorbell, fake_ffmpeg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = {"image-width": 640, "image-height": 360}
    # After a Ring every iPhone asks at the same moment: one ffmpeg.
    images = await asyncio.gather(*(doorbell.async_get_snapshot(size) for _ in "1234"))
    assert set(images) == {images[0]}
    assert await doorbell.async_get_snapshot(size) == images[0]
    assert len(calls(fake_ffmpeg)) == 1
    assert doorbell.status.snapshots == 1
    # A Ring makes a new one right away, before anybody asks.
    doorbell.ring()
    await until(lambda: doorbell.status.snapshots == 2)
    # The next one takes too long: the last one is better than none.
    monkeypatch.setattr(module, "SNAPSHOT_FRESH_S", 0.0)
    monkeypatch.setattr(module, "SNAPSHOT_ANSWER_S", 0.1)
    monkeypatch.setenv("FAKE_FFMPEG_IMAGE_S", "0.5")
    assert await doorbell.async_get_snapshot(size) == images[0]
    assert doorbell.status.snapshots_stale == 1
    # It is still made, and there next time.
    await until(lambda: doorbell.status.snapshots == 3)
    monkeypatch.delenv("FAKE_FFMPEG_IMAGE_S")
    monkeypatch.setattr(module, "SNAPSHOT_ANSWER_S", 5.0)
    for height in range(200, 206):
        await doorbell.async_get_snapshot({"image-height": height})
    assert len(doorbell._images) == module.SNAPSHOT_HEIGHTS


async def test_no_picture_says_why(
    doorbell: IntercomDoorbell,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    size = {"image-width": 640, "image-height": 360}
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "image2")
    with pytest.raises(SnapshotError, match="ffmpeg made none"):
        await doorbell.async_get_snapshot(size)
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2")
    monkeypatch.setattr(module, "SNAPSHOT_TIMEOUT", 0.2)
    with pytest.raises(SnapshotError, match="took over"):
        await doorbell.async_get_snapshot(size)
    monkeypatch.setattr(module, "SNAPSHOT_ANSWER_S", 0.05)
    with pytest.raises(SnapshotError, match="it takes over"):
        await doorbell.async_get_snapshot(size)
    doorbell._ffmpeg = "/nonexistent/ffmpeg"
    monkeypatch.setattr(module, "SNAPSHOT_ANSWER_S", 5.0)
    await until(lambda: not doorbell._imaging)
    with pytest.raises(SnapshotError, match="did not start"):
        await doorbell.async_get_snapshot(size)
    assert doorbell.status.snapshots_failed == 4
    assert caplog.text.count("No picture for the Home app") == 4


async def test_picture_request_of_a_stopping_doorbell(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_HANG", "image2")
    request = asyncio.create_task(doorbell.async_get_snapshot({}))
    await until(lambda: doorbell._imaging)
    await doorbell.stop()
    with pytest.raises(SnapshotError, match="the doorbell stopped"):
        await request


async def test_picture_from_protect_before_the_stream(
    doorbell: IntercomDoorbell, fake_ffmpeg: Path
) -> None:
    async def fetch() -> bytes:
        return b"\xff\xd8protect"

    doorbell.hooks.fetch_image = fetch
    assert await doorbell.async_get_snapshot({"image-height": 360})
    args = calls(fake_ffmpeg)[0]
    assert args[args.index("-i") - 1 : args.index("-i") + 2] == [
        "mjpeg",
        "-i",
        "pipe:0",
    ]

    async def refuse() -> bytes:
        msg = "offline"
        raise RuntimeError(msg)

    doorbell.hooks.fetch_image = refuse
    assert await doorbell.async_get_snapshot({"image-height": 480})
    # The low channel has the 480 lines, but previews get twice as many.
    assert MEDIUM in calls(fake_ffmpeg)[1]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs a real ffmpeg")
def test_a_restarted_stream_is_not_taken_for_a_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SRTP receivers drop packets with sequence numbers they are past."""
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    real = shutil.which("ffmpeg")
    assert real is not None

    controller = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND)
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(10)
        config: dict[str, object] = {
            "address": "127.0.0.1",
            "v_port": sock.getsockname()[1],
            "a_port": 9,
            "v_srtp_key": base64.b64encode(KEY).decode(),
            "a_srtp_key": "a",
            "v_ssrc": 5,
        }
        for restarts in range(3):
            args = live_args("x", config, gain_db=0, restarts=restarts)
            video = args[args.index("-payload_type") : args.index("-map", 20)]
            proc = subprocess.Popen(  # noqa: S603
                [
                    *(real, "-loglevel", "error", "-re", "-f", "lavfi"),
                    *("-i", "testsrc2=s=320x240:r=30:d=3"),
                    *("-c:v", "libx264", "-preset", "ultrafast"),
                    *video,
                ]
            )
            for _ in range(20):
                data = sock.recv(2048)
                if data[1] not in live.RTCP_TYPES:
                    controller.unprotect(data)  # raises for a replayed packet
            proc.kill()
            proc.wait()
            sock.setblocking(False)
            with contextlib.suppress(BlockingIOError):
                while sock.recv(2048):
                    pass
            sock.settimeout(10)


async def test_reports_of_the_chip_are_no_errors() -> None:
    stream = asyncio.StreamReader()
    for part in (b"first\npace 1\npa", b"ce 2\nlast"):
        stream.feed_data(part)
    stream.feed_eof()
    paces: list[str] = []
    assert await read_errors(stream, paces.append) == "first | last"
    assert paces == ["1", "2"]
