"""Live views, Talkback and snapshots of the HomeKit doorbell, without
Home Assistant: what happens when an iPhone or ffmpeg goes away."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import shutil
import socket
import struct
import subprocess
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pylibsrtp
import pytest
from pyhap import camera, tlv

from custom_components.unifi_access_intercom.hap import accessory as module
from custom_components.unifi_access_intercom.hap import live
from custom_components.unifi_access_intercom.hap.accessory import (
    DoorbellHooks,
    IntercomDoorbell,
)
from custom_components.unifi_access_intercom.hap.camera_picture import (
    CameraPicture,
    PictureError,
    Preview,
)
from custom_components.unifi_access_intercom.hap.ffmpeg import (
    Sources,
    live_args,
    read_errors,
)
from custom_components.unifi_access_intercom.hap.live import (
    Reception,
    TalkbackReceiver,
    UdpListener,
)
from custom_components.unifi_access_intercom.hap.server import DoorbellServer
from custom_components.unifi_access_intercom.hap.talkback import rtp_header

from .test_hap import HIGH, LOW, MEDIUM, fake_ffmpeg, until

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
def pids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The log of the processes of the stand-in ffmpeg, see ``runs``."""
    log = tmp_path / "pids.log"
    monkeypatch.setenv("FAKE_FFMPEG_PIDS", str(log))
    return log


def runs(pids: Path) -> list[tuple[int, list[int]]]:
    """Each run of ffmpeg: its process, and which earlier ones still ran."""
    lines = pids.read_text().splitlines() if pids.exists() else []
    return [tuple(json.loads(line)) for line in lines]


def running(pids: Path) -> list[int]:
    return [pid for pid, _ in runs(pids) if Path(f"/proc/{pid}").exists()]


def make_doorbell(
    tmp_path: Path, notes: list[str], *, lock: bool = False, **hooks: Any
) -> IntercomDoorbell:
    server = DoorbellServer(
        name="Test",
        sources=lambda: Sources(HIGH, MEDIUM, LOW),
        address="127.0.0.1",
        port=0,
        persist_file=str(tmp_path / "state"),
        hooks=DoorbellHooks(note=notes.append, **hooks),
        lock=lock,
        pictures=CameraPicture(lambda: Sources(HIGH, MEDIUM, LOW)),
        info=module.AccessoryInfo(),
        loop=asyncio.get_running_loop(),
        on_pairing_changed=lambda _paired: None,
        advertise=False,
    )
    server.setup()
    return server.accessory


@pytest.fixture
async def doorbell(
    tmp_path: Path, notes: list[str]
) -> AsyncGenerator[IntercomDoorbell]:
    """A doorbell that is set up but not served."""
    accessory = make_doorbell(tmp_path, notes)
    yield accessory
    await accessory.stop()


def open_session(
    doorbell: IntercomDoorbell, stream: int = 0, **config: Any
) -> tuple[UUID, dict[str, Any], dict[str, Any]]:
    """What HAP-python has once the controller asked for a live view."""
    session_id = uuid4()
    receiver = doorbell.create_talkback_receiver(session_id, KEY, False, "127.0.0.1")
    session: dict[str, Any] = {
        "id": session_id,
        "stream_idx": stream,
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


# What controllers paired with the first releases know: the type of each service,
# its number, and how many characteristics follow it.
KNOWN = (
    *(("3E", 1, 6), ("112", 8, 2), ("113", 11, 1), ("110", 13, 7), ("21A", 21, 3)),
    *(("85", 25, 2), ("204", 28, 6), ("129", 35, 3), ("121", 39, 1), ("45", 41, 2)),
)
STREAM = "110"


@pytest.mark.parametrize("lock", [False, True])
async def test_a_paired_controller_finds_everything_where_it_was(
    tmp_path: Path, notes: list[str], *, lock: bool
) -> None:
    doorbell = make_doorbell(tmp_path, notes, lock=lock)
    found = []
    for service in doorbell.to_HAP()["services"]:
        first, characteristics = service["iid"], service["characteristics"]
        numbers = [c["iid"] for c in characteristics]
        # The setting to silence it came later and has a number of its own.
        known_numbers = [n for n in numbers if n != module.MUTE_IID]
        assert known_numbers == list(range(first + 1, first + 1 + len(known_numbers)))
        found.append((service["type"], first, len(known_numbers)))
    known = KNOWN if lock else KNOWN[:-1]
    more = tuple((STREAM, 1000 * i, 7) for i in range(1, module.STREAMS))
    assert tuple(found) == known + more


async def test_what_came_later_leaves_the_known_numbers_alone(
    tmp_path: Path, notes: list[str]
) -> None:
    doorbell = make_doorbell(
        tmp_path,
        notes,
        lock=True,
        hold=AsyncMock(),
        contact_name="Contact",
        night_vision=lambda _on: None,
        status_light=AsyncMock(),
    )
    services = {s["iid"]: s for s in doorbell.to_HAP()["services"]}
    for kind, first, length in KNOWN:
        numbers = [c["iid"] for c in services[first]["characteristics"]]
        assert services[first]["type"] == kind
        assert numbers[:length] == list(range(first + 1, first + 1 + length))
        assert numbers[length:] == {"21A": [900, 910], "121": [901]}.get(kind, [])
    assert services[10000]["type"] == "45"
    assert services[11000]["type"] == "80"


async def test_several_controllers_watch_at_the_same_time(
    doorbell: IntercomDoorbell, pids: Path
) -> None:
    sessions = [open_session(doorbell, stream) for stream in range(module.STREAMS)]
    for _, session, config in sessions:
        assert await doorbell.start_stream(session, config)
    await until(lambda: len(running(pids)) == module.STREAMS)
    _, second, _ = sessions[1]
    await doorbell.stop_stream(second)
    assert len(running(pids)) == module.STREAMS - 1
    assert "live" in sessions[0][1]
    assert "live" in sessions[2][1]


async def test_a_live_view_that_ends_by_itself_frees_the_stream(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "rtp")
    session_id, session, config = open_session(doorbell, 1)
    with patch.object(doorbell, "set_streaming_available") as available:
        assert await doorbell.start_stream(session, config)
        await until(lambda: session_id not in doorbell.sessions)
    available.assert_called_once_with(1)
    assert doorbell.status.live.failed == 1


@pytest.mark.parametrize("started", [False, True])
async def test_a_new_session_with_the_same_id_survives_the_end_of_the_old(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch, *, started: bool
) -> None:
    monkeypatch.setenv("FAKE_FFMPEG_FAIL", "rtp")
    session_id, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    renewed: dict[str, Any] = {"id": session_id, "stream_idx": 0}
    if started:
        renewed["live"] = MagicMock(stop=AsyncMock())
    doorbell.sessions[session_id] = renewed
    with patch.object(doorbell, "set_streaming_available") as available:
        await until(lambda: doorbell.status.live.failed)
        await asyncio.sleep(0.1)
    assert doorbell.sessions[session_id] is renewed
    # Free for a new live view, unless there is one already.
    assert available.called is not started


def ask_for_live_view(doorbell: IntercomDoorbell) -> UUID:
    """Send what an iPhone sends before it starts a live view."""
    session_id = uuid4()
    keys = tlv.encode(
        *(camera.SETUP_SRTP_PARAM["CRYPTO"], b"\0"),
        *(camera.SETUP_SRTP_PARAM["MASTER_KEY"], KEY[:16]),
        *(camera.SETUP_SRTP_PARAM["MASTER_SALT"], KEY[16:]),
    )
    address = tlv.encode(
        *(camera.SETUP_ADDR_INFO["ADDRESS_VER"], b"\0"),
        *(camera.SETUP_ADDR_INFO["ADDRESS"], b"127.0.0.1"),
        *(camera.SETUP_ADDR_INFO["VIDEO_RTP_PORT"], struct.pack("<H", 9)),
        *(camera.SETUP_ADDR_INFO["AUDIO_RTP_PORT"], struct.pack("<H", 9)),
    )
    doorbell.set_endpoints(
        tlv.encode(
            *(camera.SETUP_TYPES["SESSION_ID"], session_id.bytes),
            *(camera.SETUP_TYPES["ADDRESS"], address),
            *(camera.SETUP_TYPES["VIDEO_SRTP_PARAM"], keys),
            *(camera.SETUP_TYPES["AUDIO_SRTP_PARAM"], keys),
            to_base64=True,
        ),
        stream_idx=0,
    )
    return session_id


async def test_live_views_that_never_start_leave_no_open_ports(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Home app was closed, or the iPhone left the network, in between."""
    ask_for_live_view(doorbell)
    before = len(list(Path("/proc/self/fd").iterdir()))
    waiting = ask_for_live_view(doorbell)
    watched = ask_for_live_view(doorbell)
    doorbell.sessions[watched]["live"] = MagicMock(stop=AsyncMock())
    assert len(doorbell.sessions) == 3
    monkeypatch.setattr(module, "UNSTARTED_S", -1)
    for _ in range(20):
        last = ask_for_live_view(doorbell)
    assert waiting not in doorbell.sessions
    assert set(doorbell.sessions) == {watched, last}
    assert len(list(Path("/proc/self/fd").iterdir())) <= before + 1


async def test_asking_twice_starts_one_live_view(
    doorbell: IntercomDoorbell, pids: Path
) -> None:
    _, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    first = session["live"]
    assert await doorbell.start_stream(session, config)
    assert session["live"] is first
    await until(lambda: runs(pids))
    assert len(runs(pids)) == 1


async def test_a_live_view_that_cannot_start_leaves_nothing_behind(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, session, config = open_session(doorbell)
    monkeypatch.setenv("PATH", "/nonexistent")
    assert not await doorbell.start_stream(session, config)
    assert "live" not in session
    assert "audio_backchannel" not in session


async def test_a_live_view_that_cannot_grow_ends(
    doorbell: IntercomDoorbell, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, session, config = open_session(doorbell)
    # A size without a live view starts one.
    assert await doorbell.reconfigure_stream(session, config)
    assert await doorbell.reconfigure_stream(session, {"height": 270})
    monkeypatch.setenv("PATH", "/nonexistent")
    assert not await doorbell.reconfigure_stream(session, {"height": 720})
    assert "live" not in session
    # HAP-python removes the session itself after this answer.
    assert session_id in doorbell.sessions


async def test_stopping_the_doorbell_ends_its_live_views(
    doorbell: IntercomDoorbell, fake_ffmpeg: Path, pids: Path
) -> None:
    _, session, config = open_session(doorbell)
    assert await doorbell.start_stream(session, config)
    await until(lambda: runs(pids))
    await doorbell.stop()
    assert not running(pids)
    assert not doorbell.sessions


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


def test_reports_that_are_cut_off() -> None:
    reception = Reception(KEY)
    phone = pylibsrtp.Session(
        pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND)
    )
    reception.packet(phone.protect_rtcp(b"\x81\xc9\0\x07" + bytes(12)))
    assert reception.reports == reception.unreadable == 0
    assert Reception.of({}) is None


async def test_listener_ignores_other_senders() -> None:
    packets: list[bytes] = []
    listener = UdpListener(asyncio.get_running_loop(), "192.0.2.5", packets.append)
    listener.start()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
        stranger.sendto(b"hello", ("127.0.0.1", listener.port))
    await asyncio.sleep(0.05)
    assert packets == []
    listener.close()


async def test_previews_are_counted_per_doorbell(
    doorbell: IntercomDoorbell, notes: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    pictures = doorbell._pictures = MagicMock(spec=CameraPicture)
    pictures.preview.return_value = Preview(b"new", stale=False)
    size = {"image-width": 640, "image-height": 360}
    assert await doorbell.async_get_snapshot(size) == b"new"
    pictures.preview.assert_awaited_with(640, 360, tile=True)
    assert await doorbell.async_get_snapshot({**size, "reason": 1}) == b"new"
    pictures.preview.assert_awaited_with(640, 360, tile=False)
    pictures.preview.return_value = Preview(b"old", stale=True)
    assert await doorbell.async_get_snapshot({"image-height": 9000}) == b"old"
    pictures.preview.assert_awaited_with(1600, 1600, tile=True)
    pictures.preview.side_effect = PictureError("no camera")
    with pytest.raises(PictureError):
        await doorbell.async_get_snapshot(size)
    status = doorbell.status
    assert status.snapshot_sizes == {
        "640x360": 2,
        "640x360 (event)": 1,
        "Nonex9000": 1,
    }
    assert (status.snapshots_stale, status.snapshots_failed) == (1, 1)
    doorbell.timeline.ring("Ring")
    steps = str(doorbell.timeline.as_diagnostics()[0]["events"])
    assert "Picture 640x360 (event) asked for" in steps
    assert "Picture Nonex9000 ready after 0.0 s, an older one" in steps
    assert "Picture 640x360 failed" in steps
    assert notes == ["No picture for the Home app: no camera"]
    assert "No picture for the Home app: no camera" in caplog.text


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
