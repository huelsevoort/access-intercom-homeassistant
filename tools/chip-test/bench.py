"""Measure live views on the Pi. Everything it starts is counted (cgroup)."""
import asyncio, io, os, re, socket, subprocess, sys, threading, time
sys.path.insert(0, "/share/chip-test")
from hap import chip, ffmpeg as f
from PIL import Image, ImageDraw

HERE = "/share/chip-test/"
CFG = {"address": "127.0.0.1", "v_port": 50000, "a_port": 50002,
       "v_srtp_key": "A" * 40, "a_srtp_key": "B" * 40, "v_max_bitrate": 4000}
socks = []
for port in (50000, 50002):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", port)); socks.append(s)

def usage():
    """CPU seconds of this session's processes except this one."""
    ticks = 0
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try: stat = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        except OSError: continue
        if int(stat[3]) == os.getsid(0) and int(pid) != os.getpid(): ticks += int(stat[11]) + int(stat[12])
    return ticks / os.sysconf("SC_CLK_TCK")

def card(w, h):
    im = Image.new("RGBA", (w, h)); d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w - 1, h - 1), h // 6, (28, 30, 35, 236), (58, 61, 69, 255), 3)
    d.rounded_rectangle((h // 5, h // 5, h * 4 // 5, h * 4 // 5), 12, (0, 111, 255, 255))
    d.text((h, h // 4), "Nachtvorschau", fill="white", font_size=h // 4)
    return im

def png(im):
    b = io.BytesIO(); im.save(b, "PNG", compress_level=1); return b.getvalue()

def layer(width, bands):
    im = Image.new("RGBA", (width, sum(h for _, h in bands))); y = 0
    for _, h in bands:
        im.paste(card(width // 2, h), (24, y)); y += h
    return png(im)

def run(name, cmd, seconds=15, warm=5, picture=None, message=None):
    err = open(HERE + "err.txt", "wb+")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
    stop = threading.Event()
    def feed():
        try:
            if message: p.stdin.write(message); p.stdin.flush()
            for _ in range(5 if picture else 0): p.stdin.write(picture); p.stdin.flush()
            while picture and not stop.wait(1): p.stdin.write(picture); p.stdin.flush()
        except OSError: pass
    t = threading.Thread(target=feed, daemon=True); t.start()
    time.sleep(warm)
    a, u = time.time(), usage()
    drain = 0
    for s in socks: s.setblocking(False)
    pk = by = 0
    while time.time() - a < seconds:
        time.sleep(0.02)
        try:
            while True: by += len(socks[0].recv(4096)); pk += 1
        except BlockingIOError: pass
        try:
            while True: socks[1].recv(4096)
        except BlockingIOError: pass
    b, v = time.time(), usage()
    alive = p.poll() is None
    stop.set(); p.terminate()
    try: p.wait(5)
    except subprocess.TimeoutExpired: p.kill(); p.wait()
    time.sleep(1)
    err.seek(0); tail = err.read()[-300:].decode(errors="replace").strip()
    print(f"{name:42s} {(v - u) / (b - a) * 100:6.1f} %  video {by * 8 / (b - a) / 1e6:5.2f} Mbit/s  running={alive} {tail}", flush=True)

def ff(video, src, layers=False): return ["ffmpeg", *f.live_args(src, CFG, gain_db=12, video=video)]

day, medium = HERE + "day.ts", HERE + "medium.ts"
c = card(620, 220)
msg = chip.cards_message([chip.Card(560, 1280, 620, 220, c.tobytes())])
four = chip.cards_message([chip.Card(x, y, 560, 200, card(560, 200).tobytes()) for x in (20, 610) for y in (20, 1380)])

if sys.argv[1] == "cpu":
    run("nothing (just the meter)", ["sleep", "100"])
    run("copy 1200x1600@30 (no cards)", ff(None, day))
    chipcmd = f.chip_command(day, CFG, gain_db=12)
    run("chip 1200x1600@30, 1 card", chipcmd, message=msg)
    run("chip 1200x1600@30, 4 cards", chipcmd, message=four)
    def old(night, hw, h, layered=True):
        v = f.encoded_video_args(CFG, height=h, hardware=hw, night=night, bands=[f.Band(h - 270, 220)] if layered else [])
        return ff(v, medium)
    one = lambda h: layer(h * 3 // 4, [(0, 220)])
    run("today: ffmpeg cards 960x1280@15, chip enc", old(False, True, 1280), picture=one(1280))
    run("today: ffmpeg cards 960x1280@15, x264", old(False, False, 1280), picture=one(1280))
    hwdec = ff(f.encoded_video_args(CFG, height=1600, hardware=True, night=False, bands=[f.Band(1330, 220)]), day)
    hwdec = [a.replace("fps=15,scale=-2:1600,", "") for a in hwdec]; hwdec.insert(1, "h264_v4l2m2m"); hwdec.insert(1, "-c:v")
    run("ffmpeg decoder+encoder of the chip @30", hwdec, picture=layer(1200, [(0, 220)]))
elif sys.argv[1] == "night":
    def n(hw, h, bands):
        v = f.encoded_video_args(CFG, height=h, hardware=hw, night=True, bands=[f.Band(t, k) for t, k in bands])
        return ff(v, medium), (layer(h * 3 // 4, bands) if bands else None)
    for hw in (True, False):
        for label, h, bands in (("no cards", 1280, []), ("1 band", 1280, [(1010, 220)]), ("2 bands", 1280, [(24, 220), (1010, 220)]),
                                ("whole picture", 1280, [(0, 1280)]), ("1 band, 1152", 1152, [(900, 200)])):
            cmd, pic = n(hw, h, bands)
            run(f"night {h} {'chip' if hw else 'x264'}: {label}", cmd, picture=pic)
elif sys.argv[1] == "look":
    late = []
    class Timed(chip.Chip):
        def decode(self, coded): self.at = getattr(self, "at", {}); self.at[coded.ms] = time.monotonic(); super().decode(coded)
        def work(self, ready):
            for coded in super().work(ready):
                late.append((time.monotonic() - self.at.pop(coded.ms, time.monotonic())) * 1000); yield coded
    chip.Chip = Timed
    r, w = os.pipe(); os.dup2(r, 0)
    threading.Thread(target=lambda: os.write(w, msg), daemon=True).start()
    started = time.time()
    code = chip.main(["--fps", "30", "--kbps", "6000", "--", "ffmpeg", "-v", "error", "-re", "-t", "8", "-i", day, "-map", "0:v", "-c", "copy", *f.CHIP_OUTPUT,
                      "--", "ffmpeg", "-v", "error", "-y", *f.CHIP_INPUT, "-c", "copy", HERE + "out.mp4"])
    late.sort()
    print("exit", code, "pictures", len(late), "seconds", round(time.time() - started, 1))
    if late: print("delay ms: median %.0f  p95 %.0f  max %.0f" % (late[len(late) // 2], late[len(late) * 95 // 100], late[-1]))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "4", "-i", HERE + "out.mp4", "-frames:v", "1", HERE + "out.png"])
    print(subprocess.run(["ffmpeg", "-hide_banner", "-i", HERE + "out.mp4", "-i", day, "-lavfi", "[0:v]crop=1200:1200:0:0[a];[1:v]crop=1200:1200:0:0[b];[a][b]psnr=shortest=1", "-t", "5", "-f", "null", "-"],
                         capture_output=True, text=True).stderr[-400:])
