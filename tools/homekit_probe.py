"""Live probe for the native HomeKit doorbell (#21). Dev tool, not shipped.

Runs on a machine on the Intercom's LAN (or over Teleport for ``tone``):

  tone      Open a Protect talkback session and play a test tone and a
            spoken sentence at the Intercom (Opus over RTP, as Protect asks).
  doorbell  Serve a test HomeKit doorbell: copied live video, Talkback
            forwarded to Protect, a *mock* lock (logs, never unlocks) and
            HKSV with copied fragments. ``kill -USR1 <pid>`` rings it.

Secrets are read from files and never printed: the RTSPS URL, the Protect
API key. Nothing here talks to the Access API, so the Door is never opened.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import logging
import os
import random
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

_LOG = logging.getLogger("probe")
DEFAULT_CONSOLE = "https://192.168.10.1"
DEFAULT_KEY_FILE = "~/.config/access-intercom/protect-token"
DEFAULT_CAMERA_ID = "690f313f01181a03e4000414"


# --------------------------------------------------------------- Protect ---


def _read_secret(path: str) -> str:
    return Path(path).expanduser().read_text().strip()


def open_talkback_session(console: str, key_file: str, camera_id: str) -> dict:
    """POST talkback-session; returns url, codec, samplingRate, bitsPerSample."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # console cert lists only unifi.local
    req = urllib.request.Request(
        f"{console}/proxy/protect/integration/v1/cameras/{camera_id}/talkback-session",
        method="POST",
        headers={"X-API-KEY": _read_secret(key_file), "Accept": "application/json"},
        data=b"",
    )
    with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
        session = json.loads(resp.read())
    target = urlsplit(session["url"])
    _LOG.info(
        "talkback session: scheme=%s host=%s port=%s codec=%s rate=%s (path redacted)",
        target.scheme,
        target.hostname,
        target.port,
        session.get("codec"),
        session.get("samplingRate"),
    )
    return session


def fetch_camera(console: str, key_file: str, camera_id: str) -> dict:
    """GET the Protect camera (read-only): name, type (model), mac."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # console cert lists only unifi.local
    req = urllib.request.Request(
        f"{console}/proxy/protect/integration/v1/cameras/{camera_id}",
        headers={"X-API-KEY": _read_secret(key_file), "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
        return json.loads(resp.read())


def accessory_info(args: argparse.Namespace) -> dict[str, str]:
    """HomeKit AccessoryInformation from Protect, CLI values win.

    Neither the Access developer API nor the Protect integration API reports
    the device firmware, so FirmwareRevision is only set by ``--firmware-revision``.
    The MAC is UniFi's serial number (the Access device id is the same MAC).
    """
    info = {"manufacturer": "Ubiquiti"}
    try:
        camera = fetch_camera(args.console, args.key_file, args.camera_id)
    except Exception as err:  # noqa: BLE001 - info is cosmetic, keep serving
        _LOG.warning("accessory info: Protect camera not read (%s)", type(err).__name__)
    else:
        if camera.get("type"):
            info["model"] = str(camera["type"])
        if camera.get("mac"):
            info["serial_number"] = str(camera["mac"]).replace(":", "").upper()
    for key in ("model", "serial_number", "firmware_revision"):
        if value := getattr(args, key):
            info[key] = value
    _LOG.info("accessory info: %s", ", ".join(sorted(info)))
    return info


# ------------------------------------------------------------------ tone ---


def cmd_tone(args: argparse.Namespace) -> int:
    session = open_talkback_session(args.console, args.key_file, args.camera_id)
    url = session["url"]
    with tempfile.TemporaryDirectory() as tmp:
        speech = Path(tmp) / "speech.aiff"
        sources = ["-f", "lavfi", "-i", "sine=frequency=880:duration=1.5"]
        if sys.platform == "darwin":
            subprocess.run(
                ["say", "-v", args.voice, "-o", str(speech), args.text], check=True
            )
            sources += ["-i", str(speech)]
            filt = "[0:a][1:a]concat=n=2:v=0:a=1,arealtime[a]"
        else:
            filt = "[0:a]arealtime[a]"
        # --encode-rate 24000 mimics what iOS sends (Opus 24 kHz), i.e. the
        # passthrough path; RTP for Opus always runs on a 48 kHz clock.
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            *sources,
            "-filter_complex",
            filt,
            "-map",
            "[a]",
            "-c:a",
            "libopus",
            "-application",
            "voip",
            "-ac",
            "1",
            "-ar",
            str(args.encode_rate),
            "-b:a",
            "32k",
            "-frame_duration",
            "20",
            "-payload_type",
            "111",
            "-f",
            "rtp",
            url,
        ]
        listen = None
        if args.listen_rtsp_file:
            # Self-check without a person at the door: record the Intercom's own
            # microphone while the tone plays (echo cancelling may hide it).
            wav = Path(args.listen_out).expanduser()
            listen = subprocess.Popen(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-rtsp_transport",
                    "tcp",
                    "-tls_verify",
                    "0",
                    "-i",
                    _read_secret(args.listen_rtsp_file),
                    "-map",
                    "0:a:0",
                    "-t",
                    "15",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    str(wav),
                ]
            )
            time.sleep(3)
        _LOG.info("sending tone + speech, Opus encoded at %s Hz", args.encode_rate)
        started = time.time()
        rc = subprocess.run(cmd, check=False).returncode
        _LOG.info("sent in %.1f s, rc=%s", time.time() - started, rc)
        if listen:
            listen.wait(timeout=30)
            _LOG.info(
                "Intercom mic recording: %s (tone starts ~3 s in, 880 Hz, 1.5 s)",
                args.listen_out,
            )
        return rc


# -------------------------------------------------------------- doorbell ---


def _tlv_int(value: object, default: int) -> int:
    """HAP-python hands some stream values over as raw little-endian bytes."""
    if value is None:
        return default
    if isinstance(value, (bytes, bytearray)):
        return int.from_bytes(value, "little")
    return int(value)  # type: ignore[call-overload]


class TalkbackForwarder:
    """Re-packetize HomeKit's Opus payloads into the Protect talkback session."""

    def __init__(self, args: argparse.Namespace, packet_ms: int) -> None:
        self._args = args
        self._step = 48 * packet_ms  # Opus RTP clock is always 48 kHz
        self._sock: socket.socket | None = None
        self._target: tuple[str, int] | None = None
        self._seq = random.randint(0, 0xFFFF)
        self._ts = random.randint(0, 0xFFFFFFFF)
        self._ssrc = random.randint(1, 0xFFFFFFFF)
        self.packets = 0

    def _open(self) -> None:
        session = open_talkback_session(
            self._args.console, self._args.key_file, self._args.camera_id
        )
        target = urlsplit(session["url"])
        if target.scheme not in ("rtp", "udp"):
            msg = f"unsupported talkback scheme {target.scheme!r}"
            raise RuntimeError(msg)
        self._target = (target.hostname, target.port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(self, payload: bytes) -> None:
        if self._sock is None:
            self._open()
        header = struct.pack(
            "!BBHII", 0x80, 111, self._seq & 0xFFFF, self._ts & 0xFFFFFFFF, self._ssrc
        )
        self._sock.sendto(header + payload, self._target)
        self._seq += 1
        self._ts += self._step
        self.packets += 1
        if self.packets in (1, 50) or self.packets % 500 == 0:
            _LOG.info("talkback: %d packets forwarded", self.packets)

    def close(self) -> None:
        if self._sock:
            self._sock.close()
        self._sock = None


TS_PACKET = 188


def _open_dump(directory: str):
    """Open a local file for the exact bytes sent to the hub (never uploaded)."""
    folder = Path(directory).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    return (folder / time.strftime("hksv-%Y%m%d-%H%M%S.mp4")).open("wb")


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    """Stop an ffmpeg whose output nobody reads any more.

    A graceful SIGTERM can block on the full stdout pipe, so it is killed
    after a short grace period; stdin is closed first so a pipe input ends.
    """
    if proc.stdin and not proc.stdin.is_closing():
        proc.stdin.close()
    if proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except TimeoutError:
            proc.kill()
            await proc.wait()


class TsPrebuffer:
    """Keep the last seconds of the Intercom stream as MPEG-TS, keyframe-indexed.

    ffmpeg copies RTSPS to MPEG-TS on stdout (video PID 0x100, audio 0x101).
    The ring holds (time, chunk, starts_keyframe); PAT/PMT are cached and put
    in front of every replay so a consumer can start at any keyframe.
    """

    def __init__(self, rtsp_in: list[str], keep_s: float) -> None:
        self._rtsp_in = rtsp_in
        self._keep_s = keep_s
        self._ring: collections.deque[tuple[float, bytes, bool]] = collections.deque()
        self._pat = b""
        self._pmt = b""
        self._pmt_pid = -1
        self._subscribers: list[asyncio.Queue[bytes | None]] = []
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        self._ring.clear()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            self._proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                *self._rtsp_in,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c",
                "copy",
                "-f",
                "mpegts",
                "-pat_period",
                "0.5",
                "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            _LOG.info("prebuffer: pulling the stream (keep %.0f s)", self._keep_s)
            try:
                await self._read(self._proc.stdout)
            finally:
                if self._proc.returncode is None:
                    self._proc.terminate()
                    await self._proc.wait()
            _LOG.warning("prebuffer: stream ended, reopening in %.0f s", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _read(self, reader: asyncio.StreamReader) -> None:
        chunk = bytearray()
        chunk_key = False
        while True:
            try:
                pkt = await reader.readexactly(TS_PACKET)
            except asyncio.IncompleteReadError:
                return
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            pusi = bool(pkt[1] & 0x40)
            if pid == 0:
                self._pat = pkt
                # PAT: pointer, table header, first program's PMT PID
                off = 5 + pkt[4]
                self._pmt_pid = ((pkt[off + 10] & 0x1F) << 8) | pkt[off + 11]
                continue
            if pid == self._pmt_pid:
                self._pmt = pkt
                continue
            key = (
                pid == 0x100
                and pusi
                and bool(pkt[3] & 0x20)
                and pkt[4] > 0
                and bool(pkt[5] & 0x40)  # random_access_indicator
            )
            if key or (pid == 0x100 and pusi and len(chunk) > 64 * TS_PACKET):
                self._push(bytes(chunk), chunk_key)
                chunk = bytearray()
                chunk_key = key
            chunk += pkt

    def _push(self, data: bytes, key: bool) -> None:
        if not data:
            return
        now = time.monotonic()
        self._ring.append((now, data, key))
        while self._ring and now - self._ring[0][0] > self._keep_s:
            self._ring.popleft()
        for q in self._subscribers:
            q.put_nowait(data)

    def subscribe(
        self, back_s: float
    ) -> tuple[bytes, asyncio.Queue[bytes | None], float]:
        """Replay from the first keyframe after ``now - back_s``, then follow live.

        Returns the replay (headers + buffered chunks), a queue of live chunks
        and how many seconds the replay actually reaches back.
        """
        # Start at the first keyframe inside the window, so the first fragment
        # is never longer than ``back_s`` (a 5.9 s first fragment made the hub
        # drop the clip); fall back to the newest keyframe.
        now = time.monotonic()
        start = None
        for i, (t, _data, key) in enumerate(self._ring):
            if key:
                start = i
                if t >= now - back_s:
                    break
        replay = bytearray(self._pat + self._pmt)
        reach = 0.0
        if start is not None:
            items = list(self._ring)[start:]
            reach = now - items[0][0]
            for _t, data, _key in items:
                replay += data
        q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._subscribers.append(q)
        return bytes(replay), q, reach

    def unsubscribe(self, q: asyncio.Queue[bytes | None]) -> None:
        with contextlib.suppress(ValueError):
            self._subscribers.remove(q)


def build_doorbell(args: argparse.Namespace):
    from pyhap import hksv_recording
    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.camera import (
        VIDEO_CODEC_PARAM_LEVEL_TYPES,
        VIDEO_CODEC_PARAM_PROFILE_ID_TYPES,
        Camera,
    )
    from pyhap.const import CATEGORY_VIDEO_DOOR_BELL
    from pyhap.hds_recording import fmp4_recording_packets

    if args.fake_source:
        # Reproducible test feed instead of the Intercom (see make-fake).
        rtsp_in = ["-re", "-stream_loop", "-1", "-i", args.fake_source]
        _LOG.info("using fake source %s", args.fake_source)
    else:
        rtsp = _read_secret(args.rtsp_file)
        rtsp_in = ["-rtsp_transport", "tcp", "-tls_verify", "0", "-i", rtsp]

    prebuffer = (
        TsPrebuffer(rtsp_in, keep_s=args.prebuffer_ms / 1000 + 7)
        if args.prebuffer_ms
        else None
    )

    class Recorder:
        """HKSV producer: copied video, AAC audio, optional H.264 prebuffer."""

        prebuffer_ms = args.prebuffer_ms

        async def set_armed(self, armed: bool) -> None:
            _LOG.info("HKSV %s by the hub", "armed" if armed else "disarmed")
            if prebuffer is not None:
                await (prebuffer.start() if armed else prebuffer.stop())

        async def record(self, selected, audio: bool):  # noqa: PLR0912, PLR0915
            rate = {0: 8000, 1: 16000, 2: 24000, 3: 32000, 4: 44100, 5: 48000}.get(
                int(selected.audio.sample_rate), 24000
            )
            v = selected.video
            _LOG.info(
                "HKSV recording: %sx%s@%s, iframe %s ms, fragment %s ms, mode=%s",
                v.attributes[0].width,
                v.attributes[0].height,
                v.attributes[0].frame_rate,
                v.iframe_interval_ms,
                selected.general.media_containers[0].fragment_length_ms
                if hasattr(selected, "general")
                else "?",
                args.record_mode,
            )
            if args.record_mode == "copy":
                video = ["-c:v", "copy"]
            else:
                fps = v.attributes[0].frame_rate
                video = [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-tune",
                    "zerolatency",
                    "-bf",
                    "0",
                    "-pix_fmt",
                    "yuv420p",
                    "-r",
                    str(fps),
                    "-g",
                    str(int(fps * v.iframe_interval_ms / 1000)),
                    "-sc_threshold",
                    "0",
                    "-b:v",
                    f"{v.bitrate_kbps}k",
                ]
            feed = None
            source = rtsp_in
            if prebuffer is not None and prebuffer.running:
                # Like Scrypted: replay further back and drop the first media
                # fragment, which ffmpeg often emits broken from a TS input.
                back_s = (
                    self.prebuffer_ms / 1000 * (2.5 if args.skip_first_fragment else 1)
                )
                replay, queue, reach = prebuffer.subscribe(back_s)
                _LOG.info("HKSV replay reaches back %.1f s", reach)
                source = ["-f", "mpegts", "-i", "pipe:0"]
                feed = (replay, queue)
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "warning",
                *source,
                "-map",
                "0:v:0",
                *video,
                "-map",
                "0:a:0",
                "-c:a",
                "aac",
                "-profile:a",
                "aac_low",
                "-ac",
                "1",
                "-ar",
                str(rate),
                "-b:a",
                "32k",
                "-f",
                "mp4",
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof+skip_trailer",
                "-",
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if feed else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            feeder = None
            if feed:

                async def _feed(replay: bytes, queue: asyncio.Queue) -> None:
                    try:
                        proc.stdin.write(replay)
                        while (data := await queue.get()) is not None:
                            proc.stdin.write(data)
                            await proc.stdin.drain()
                    except OSError:  # broken pipe when ffmpeg ends
                        pass

                feeder = asyncio.get_running_loop().create_task(_feed(*feed))
            started = time.monotonic()
            count = 0
            dump = None
            if args.dump_dir:
                dump = _open_dump(args.dump_dir)
                _LOG.info("HKSV dump to %s", dump.name)
            try:
                skip = bool(feed) and args.skip_first_fragment
                async for packet in fmp4_recording_packets(proc.stdout):
                    count += 1
                    if skip and count == 2:  # packet 1 is the init segment
                        _LOG.info(
                            "HKSV skipping first fragment, %d bytes", len(packet.data)
                        )
                        continue
                    if count <= 4:
                        _LOG.info(
                            "HKSV packet %d after %.1f s, %d bytes",
                            count,
                            time.monotonic() - started,
                            len(packet.data),
                        )
                    if dump:
                        dump.write(packet.data)
                    yield packet
            finally:
                _LOG.info("HKSV recording ended after %d packets", count)
                if dump:
                    dump.close()
                if feed:
                    prebuffer.unsubscribe(feed[1])
                if feeder:
                    feeder.cancel()
                await _stop_process(proc)

        async def close(self) -> None:
            pass

    class ProbeDoorbell(Camera):
        category = CATEGORY_VIDEO_DOOR_BELL

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            bell = self.add_preload_service("Doorbell")
            self.bell = bell.configure_char("ProgrammableSwitchEvent")
            if args.doorbell_trigger and self._recording_service is not None:
                # Let the hub treat a Ring itself as a recording event.
                self._recording_service.add_linked_service(bell)
            sw = self.add_preload_service("StatelessProgrammableSwitch")
            self.switch = sw.configure_char(
                "ProgrammableSwitchEvent", valid_values={"SinglePress": 0}
            )
            self._talkback: TalkbackForwarder | None = None
            if not args.no_lock:
                lock = self.add_preload_service("LockMechanism")
                self.lock_current = lock.configure_char("LockCurrentState", value=1)
                self.lock_target = lock.configure_char(
                    "LockTargetState", value=1, setter_callback=self._lock_set
                )
            self._clear: asyncio.TimerHandle | None = None

        def _lock_set(self, value: int) -> None:
            # Mock: log only. The real integration calls Access unlock here.
            _LOG.warning(
                "LOCK: Home app asked for target state %s (mock, nothing opened)", value
            )
            self.lock_current.set_value(value)
            if value == 0:
                self.driver.loop.call_later(
                    5,
                    lambda: (
                        self.lock_target.set_value(1),
                        self.lock_current.set_value(1),
                    ),
                )

        def ring(self) -> None:
            _LOG.info("RING: doorbell event + HKSV motion")
            self.bell.set_value(0)
            self.switch.set_value(0)
            self.set_motion_detected(True)
            if self._clear:
                self._clear.cancel()
            self._clear = self.driver.loop.call_later(
                30, lambda: self.set_motion_detected(False)
            )

        def _default_recording_configs(self, options):
            general, video, audio = super()._default_recording_configs(options)
            if args.doorbell_trigger:
                general.event_triggers = (
                    hksv_recording.EventTrigger.MOTION
                    | hksv_recording.EventTrigger.DOORBELL
                )
            return general, video, audio

        def get_snapshot(self, image_size):
            out = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    *rtsp_in,
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale=-2:{image_size['image-height']}",
                    "-f",
                    "image2",
                    "-c:v",
                    "mjpeg",
                    "-",
                ],
                capture_output=True,
                check=False,
                timeout=15,
            )
            _LOG.info("snapshot %s bytes", len(out.stdout))
            return out.stdout

        async def start_stream(self, session_info, stream_config):
            c = stream_config
            _LOG.info(
                "LIVE start: %sx%s@%s profile %s level %s mtu %s, audio %s %s kHz, "
                "packet %s ms",
                c["width"],
                c["height"],
                c["fps"],
                c.get("v_profile_id"),
                c.get("v_level"),
                c.get("v_max_mtu"),
                c.get("a_codec"),
                c.get("a_sample_rate"),
                c.get("a_packet_time"),
            )
            srtp = "AES_CM_128_HMAC_SHA1_80"
            mtu = _tlv_int(c.get("v_max_mtu"), 1378)
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "warning",
                *rtsp_in,
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-bsf:v",
                "dump_extra",
                "-payload_type",
                str(_tlv_int(c.get("v_payload_type"), 99)),
                "-ssrc",
                str(_tlv_int(c["v_ssrc"], 0)),
                "-f",
                "rtp",
                "-srtp_out_suite",
                srtp,
                "-srtp_out_params",
                c["v_srtp_key"],
                (
                    f"srtp://{c['address']}:{c['v_port']}?rtcpport={c['v_port']}"
                    f"&localrtcpport={c['v_port']}&pkt_size={mtu}"
                ),
                "-map",
                "0:a:0",
                # The Intercom mic is quiet: fixed gain plus a limiter, no
                # lookahead normaliser (latency). Live path only, not HKSV.
                "-af",
                "volume=12dB,alimiter=limit=0.9:level=false",
                "-c:a",
                "libopus",
                "-application",
                "lowdelay",
                "-ac",
                "1",
                "-ar",
                str(_tlv_int(c.get("a_sample_rate"), 24) * 1000),
                "-b:a",
                f"{_tlv_int(c.get('a_max_bitrate'), 24)}k",
                "-frame_duration",
                str(_tlv_int(c.get("a_packet_time"), 20)),
                "-payload_type",
                str(_tlv_int(c.get("a_payload_type"), 110)),
                "-ssrc",
                str(_tlv_int(c["a_ssrc"], 0)),
                "-f",
                "rtp",
                "-srtp_out_suite",
                srtp,
                "-srtp_out_params",
                c["a_srtp_key"],
                (
                    f"srtp://{c['address']}:{c['a_port']}?rtcpport={c['a_port']}"
                    f"&localrtcpport={c['a_port']}&pkt_size=512"
                ),
            ]
            # stderr goes to a file: an unread pipe can stall ffmpeg.
            errlog = Path(f"live-{session_info['id']}.log").open("wb")  # noqa: SIM115, ASYNC230
            session_info["process"] = proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=errlog
            )
            errlog.close()

            async def _watch() -> None:
                await asyncio.sleep(5)
                if proc.returncode is not None:
                    _LOG.error(
                        "LIVE ffmpeg exited early: rc=%s, see %s",
                        proc.returncode,
                        errlog.name,
                    )
                else:
                    _LOG.info("LIVE ffmpeg still running after 5 s")

            asyncio.get_running_loop().create_task(_watch())
            if args.talkback_forward:
                self._talkback = TalkbackForwarder(
                    args, _tlv_int(c.get("a_packet_time"), 20)
                )
            return True

        async def reconfigure_stream(self, session_info, stream_config):
            # pyhap's default calls start_stream again: a second ffmpeg on the
            # same ports fails ("Address in use") and orphans the running one.
            # The copied stream does not depend on the new size.
            _LOG.info(
                "LIVE reconfigure to %sx%s@%s: keeping the running ffmpeg",
                stream_config.get("width"),
                stream_config.get("height"),
                stream_config.get("fps"),
            )
            return True

        async def stop_stream(self, session_info):
            _LOG.info("LIVE stop")
            if self._talkback:
                _LOG.info("talkback total: %d packets", self._talkback.packets)
                self._talkback.close()
                self._talkback = None
            await super().stop_stream(session_info)

        def talkback_audio_received(self, session_id, payload):
            if self._talkback is None:
                if not getattr(self, "_tb_logged", False):
                    _LOG.info("talkback audio arrives (forwarding off)")
                    self._tb_logged = True
                return
            try:
                self._talkback.send(payload)
            except Exception:  # noqa: BLE001 - probe keeps the stream alive
                _LOG.exception("talkback forward failed")
                self._talkback = None

    options = {
        "video": {
            "codec": {
                "profiles": [
                    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["BASELINE"],
                    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["MAIN"],
                    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["HIGH"],
                ],
                "levels": [
                    VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_1"],
                    VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_2"],
                    VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE4_0"],
                ],
            },
            "resolutions": [
                [1200, 1600, 30],
                [1080, 1440, 30],
                [720, 960, 30],
                [1920, 1080, 30],
                [1280, 720, 30],
                [640, 360, 30],
                [320, 240, 15],
            ],
        },
        "audio": {
            "codecs": [
                {"type": "OPUS", "samplerate": 24},
                {"type": "OPUS", "samplerate": 16},
            ]
        },
        "srtp": True,
        "address": args.address,
        "talkback": True,
        "recording": {"delegate": Recorder()},
    }
    state = Path(args.state).expanduser()
    driver = AccessoryDriver(
        port=args.port, persist_file=str(state), address=args.address
    )
    acc = ProbeDoorbell(options, driver, args.name)
    acc.set_info_service(**accessory_info(args))
    driver.add_accessory(acc)
    return driver, acc


def cmd_doorbell(args: argparse.Namespace) -> int:
    driver, acc = build_doorbell(args)
    print(
        f"Setup code: {driver.state.pincode.decode()}  (pid {os.getpid()})", flush=True
    )
    with contextlib.suppress(Exception):
        print(acc.xhm_uri(), flush=True)
    signal.signal(signal.SIGUSR1, lambda *_: driver.loop.call_soon_threadsafe(acc.ring))
    driver.start()
    return 0


def cmd_make_fake(args) -> int:
    """Write an Intercom-like test feed: H.264 High 1200x1600@30 + AAC mono.

    ``moving`` overlays a person-sized block crossing the frame, ``static``
    is a still grey frame; both carry a quiet tone so audio is never empty.
    """
    fps = 30
    if args.content == "moving":
        video = (
            f"testsrc2=s=1200x1600:r={fps}[bg];"
            "color=c=0x8a5a3c:s=260x700[p];"
            "[bg][p]overlay=x='mod(t*220,1460)-260':y=650:shortest=1[v]"
        )
    else:
        video = f"color=c=gray:s=1200x1600:r={fps}[v]"
    gop = int(fps * args.gop_s)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-filter_complex",
        f"{video};sine=frequency=440:sample_rate=48000,volume=0.1[a]",
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-t",
        str(args.seconds),
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "veryfast",
        "-bf",
        "0",
        "-g",
        str(gop),
        "-keyint_min",
        str(gop),
        "-sc_threshold",
        "0",
        "-b:v",
        "4M",
        "-c:a",
        "aac",
        "-ac",
        "1",
        "-b:a",
        "64k",
        args.out,
    ]
    return subprocess.run(cmd, check=False).returncode


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--console", default=DEFAULT_CONSOLE)
    p.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    p.add_argument("--camera-id", default=DEFAULT_CAMERA_ID)
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tone")
    t.add_argument(
        "--encode-rate", type=int, default=48000, choices=(16000, 24000, 48000)
    )
    t.add_argument("--text", default="Test der Gegensprechanlage. Eins, zwei, drei.")
    t.add_argument("--voice", default="Anna")
    t.add_argument(
        "--listen-rtsp-file",
        help="file holding the RTSPS URL; records the Intercom mic meanwhile",
    )
    t.add_argument("--listen-out", default="./talkback-selfcheck.wav")
    d = sub.add_parser("doorbell")
    d.add_argument("--rtsp-file", help="file holding the RTSPS URL")
    d.add_argument(
        "--fake-source", help="loop this file (from make-fake) instead of RTSPS"
    )
    d.add_argument(
        "--dump-dir", help="save each HKSV recording as sent, locally, for ffprobe"
    )
    d.add_argument(
        "--skip-first-fragment",
        action="store_true",
        help="with a prebuffer, replay 2.5x further back and drop fragment 1",
    )
    d.add_argument(
        "--doorbell-trigger",
        action="store_true",
        help="advertise the HKSV doorbell event trigger",
    )
    d.add_argument("--address", required=True, help="this machine's LAN IPv4")
    d.add_argument("--port", type=int, default=21199)
    d.add_argument("--name", default="Klingel Test")
    d.add_argument("--state", default="~/.config/access-intercom/homekit-probe.state")
    d.add_argument("--record-mode", choices=("copy", "transcode"), default="copy")
    d.add_argument(
        "--prebuffer-ms", type=int, default=0, help="HKSV prebuffer, e.g. 4000"
    )
    d.add_argument("--talkback-forward", action="store_true")
    d.add_argument("--no-lock", action="store_true")
    d.add_argument("--model", help="HomeKit model (default: Protect camera type)")
    d.add_argument("--serial-number", help="HomeKit serial (default: the camera's MAC)")
    d.add_argument(
        "--firmware-revision", help="HomeKit firmware, x.y.z (no API reports it)"
    )
    f = sub.add_parser("make-fake", help="write a reproducible test feed")
    f.add_argument("--out", required=True)
    f.add_argument("--content", choices=("moving", "static"), default="moving")
    f.add_argument("--gop-s", type=float, default=4.0, help="keyframe interval")
    f.add_argument("--seconds", type=int, default=60)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if args.cmd == "doorbell" and not (args.rtsp_file or args.fake_source):
        p.error("doorbell needs --rtsp-file or --fake-source")
    if args.cmd == "make-fake":
        return cmd_make_fake(args)
    return cmd_tone(args) if args.cmd == "tone" else cmd_doorbell(args)


if __name__ == "__main__":
    sys.exit(main())
