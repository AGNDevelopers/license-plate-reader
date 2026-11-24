"""Serve a video file as a local network camera (RTSP), looping forever, to test the Plate Reader's
network-camera path without NX or a real camera. See docs/RTSP_TEST.md.

    python -I tools/rtsp_loop.py outputs/rtsp/cars_loop.mp4
        -> rtsp://127.0.0.1:8554/cars   (paste into Reader -> Network camera)

    --drop-every 300 --drop-for 20   cut the signal for 20 s every 5 min (tests the "signal lost"
                                     alarm and automatic reconnect); drops are logged to --log
    --duration 1800                  stop by itself after 30 min

Runs MediaMTX (RTSP server; offline/mediamtx/mediamtx.exe, or on PATH, or --mediamtx) bound to
127.0.0.1 only, with everything but RTSP switched off, and ffmpeg publishing the file in real time
(-re -stream_loop -1 -c copy: no re-encoding, so the video should be H.264 with regular keyframes,
as tools/make_test_video.py makes). Ctrl+C stops both.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = """logLevel: warn
rtsp: true
rtspAddress: 127.0.0.1:{port}
rtspTransports: [tcp]
rtspEncryption: "no"
rtmp: false
hls: false
webrtc: false
srt: false
api: false
metrics: false
pprof: false
playback: false
paths:
  all_others:
"""


def find_mediamtx(given=None):
    for c in (given, ROOT / "offline" / "mediamtx" / ("mediamtx.exe" if os.name == "nt" else "mediamtx"), shutil.which("mediamtx")):
        if c and Path(c).is_file():
            return str(c)
    sys.exit("MediaMTX not found: unzip it into offline/mediamtx/ or pass --mediamtx (docs/RTSP_TEST.md)")


def wait_port(port, timeout=10):
    import socket
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


class Loop:
    def __init__(self, video, name="cars", port=8554, mediamtx=None, log=None):
        self.video, self.name, self.port = str(video), name, port
        self.mediamtx = find_mediamtx(mediamtx)
        self.ffmpeg = shutil.which("ffmpeg") or sys.exit("ffmpeg not found on PATH")
        self.url = f"rtsp://127.0.0.1:{port}/{name}"
        self.log = Path(log) if log else None
        self.server = self.publisher = None
        self.tmp = tempfile.TemporaryDirectory(prefix="rtsp_loop_")

    def _note(self, **rec):
        rec["at"] = round(time.time(), 1)
        print(f"[{time.strftime('%H:%M:%S')}] " + " ".join(f"{k}={v}" for k, v in rec.items() if k != "at"), flush=True)
        if self.log:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")

    def start_server(self):
        cfg = Path(self.tmp.name) / "mediamtx.yml"
        cfg.write_text(CONFIG.format(port=self.port), encoding="utf-8")
        self.server = subprocess.Popen([self.mediamtx, str(cfg)], cwd=self.tmp.name)
        if not wait_port(self.port):
            self.stop()
            sys.exit(f"MediaMTX didn't start on port {self.port} (already in use?)")

    def start_publisher(self):
        self.publisher = subprocess.Popen([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-re", "-stream_loop", "-1",
                                           "-i", self.video, "-c", "copy", "-f", "rtsp", "-rtsp_transport", "tcp", self.url],
                                          stdin=subprocess.DEVNULL)
        self._note(event="publishing", url=self.url)

    def stop_publisher(self):
        if self.publisher and self.publisher.poll() is None:
            self.publisher.terminate()
            try:
                self.publisher.wait(5)
            except subprocess.TimeoutExpired:
                self.publisher.kill()
        self.publisher = None

    def stop(self):
        self.stop_publisher()
        if self.server and self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(5)
            except subprocess.TimeoutExpired:
                self.server.kill()
        self.server = None

    def run(self, drop_every=0, drop_for=10, duration=0):
        self.start_server()
        self.start_publisher()
        started = time.monotonic()
        next_drop = started + drop_every if drop_every else None
        try:
            while not duration or time.monotonic() - started < duration:
                time.sleep(0.5)
                if self.publisher and self.publisher.poll() is not None:  # ffmpeg died on its own: restart
                    self._note(event="publisher_exited", code=self.publisher.returncode)
                    self.start_publisher()
                if next_drop and time.monotonic() >= next_drop:
                    self._note(event="drop_start", seconds=drop_for)
                    self.stop_publisher()
                    time.sleep(drop_for)
                    self.start_publisher()
                    self._note(event="drop_end")
                    next_drop = time.monotonic() + drop_every
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
            self._note(event="stopped")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("video")
    ap.add_argument("--name", default="cars", help="stream path: rtsp://127.0.0.1:<port>/<name>")
    ap.add_argument("--port", type=int, default=8554)
    ap.add_argument("--mediamtx", help="path to mediamtx(.exe)")
    ap.add_argument("--drop-every", type=float, default=0, help="seconds between simulated signal drops (0 = never)")
    ap.add_argument("--drop-for", type=float, default=10, help="length of each drop in seconds")
    ap.add_argument("--duration", type=float, default=0, help="stop after this many seconds (0 = until Ctrl+C)")
    ap.add_argument("--log", help="append JSON lines of publish/drop events here")
    a = ap.parse_args()
    if not Path(a.video).is_file():
        sys.exit(f"no such video: {a.video}")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    Loop(a.video, a.name, a.port, a.mediamtx, a.log).run(a.drop_every, a.drop_for, a.duration)


if __name__ == "__main__":
    main()
