"""Long unattended test of the network-camera path: a looping test video served as RTSP
(tools/rtsp_loop.py, with scheduled signal drops), the Plate Reader in its own data folder, and a
viewer that reads the stream like the browser does. Reports plates logged vs the video's labels,
signal drops injected vs detected, reconnect times and the reader's memory over time.

    python -I tools/long_test.py --minutes 30 --drop-every 300 --drop-for 20
        -> outputs/long_test/<stamp>/report.json + report.txt (and the reader's events/captures)

Needs MediaMTX + ffmpeg (docs/RTSP_TEST.md). Uses its own ports (RTSP 8654, reader 8799) and data
folder, so it doesn't touch a reader you have running. psutil (dev requirement) adds memory/CPU.
"""
import argparse
import csv
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
MATCH_WINDOW = 4.0   # seconds: an event's first sighting must fall within a labelled pass


def load_labels(path):
    with open(path, newline="", encoding="utf-8") as f:
        return [{"time": float(r["time"]), "plate": r["plate"].strip().upper(), "note": r.get("note", "")} for r in csv.DictReader(f)]


def video_length(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def kill_tree(p):
    """Stop a process and everything it started. On Windows terminate() kills only the process itself,
    which orphaned rtsp_loop's MediaMTX + ffmpeg (and a venv launcher's real python)."""
    if p.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        p.terminate()
    try:
        p.wait(15)
    except subprocess.TimeoutExpired:
        p.kill()


def wait_http(url, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return True
        except OSError:
            time.sleep(0.5)
    return False


class Viewer(threading.Thread):
    """Reads /stream like the browser (keeps the reader's camera loop running); polls /api/events."""

    def __init__(self, base, src, session, every):
        super().__init__(daemon=True)
        self.url = f"{base}/stream?src={urllib.request.quote(src, safe='')}&session={session}&every={every}"
        self.base, self.session = base, session
        self.frames = 0
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                with urllib.request.urlopen(self.url, timeout=30) as r:
                    while not self.stop.is_set():
                        chunk = r.read1(65536)
                        if not chunk:
                            break
                        self.frames += chunk.count(b"--frame")
            except OSError:
                pass
            if not self.stop.is_set():  # connection to the reader ended: re-attach (as the page does)
                time.sleep(2)
                self.url = self.url.replace("&resume=1", "") + "&resume=1"

    def poll(self, since):
        r = json.loads(urllib.request.urlopen(f"{self.base}/api/events?session={self.session}&since={since}", timeout=10).read())
        return r


def score(events, labels, publishes, loop_len, drops):
    """Match each logged event to a labelled pass: video position = (first sighting - last publish start) mod loop."""
    per_label = {}
    matched, wrong, unread, unmatched = [], [], [], []
    for e in events:
        first = e.get("epoch") or e["envelope"]["context"].get("first_seen")
        pub = max((p for p in publishes if p <= first), default=None)
        if pub is None:
            unmatched.append(e)
            continue
        pos = (first - pub) % loop_len
        lab = min(labels, key=lambda lb: min(abs(lb["time"] - pos), loop_len - abs(lb["time"] - pos)))
        dist = min(abs(lab["time"] - pos), loop_len - abs(lab["time"] - pos))
        if dist > MATCH_WINDOW:
            unmatched.append(e)
            continue
        key = (lab["plate"], lab["note"])
        stat = per_label.setdefault(key, {"correct": 0, "wrong": 0, "unreadable": 0})
        if e.get("unread"):
            stat["unreadable"] += 1
            unread.append(e)
        elif e["plate"] == lab["plate"]:
            stat["correct"] += 1
            matched.append(e)
        else:
            stat["wrong"] += 1
            wrong.append((e["plate"], lab["plate"]))
    return per_label, matched, wrong, unread, unmatched


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--video", default=str(ROOT / "outputs" / "rtsp" / "cars_loop.mp4"))
    ap.add_argument("--labels", help="default: <video>.labels.csv")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--drop-every", type=float, default=300)
    ap.add_argument("--drop-for", type=float, default=20)
    ap.add_argument("--every", type=int, default=2, help="reader checks every Nth frame (as the page's setting)")
    ap.add_argument("--rtsp-port", type=int, default=8654)
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--out", help="default: outputs/long_test/<stamp>")
    a = ap.parse_args()

    video = Path(a.video)
    if not video.is_file():
        sys.exit(f"{video} missing: run tools/make_test_video.py first")
    labels = load_labels(a.labels or video.with_suffix(".labels.csv"))
    loop_len = video_length(video)
    out = Path(a.out or ROOT / "outputs" / "long_test" / time.strftime("%Y%m%d_%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    (out / "lpr_config.json").write_text("{}", encoding="utf-8")
    duration = a.minutes * 60
    for port in (a.rtsp_port, a.port):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                sys.exit(f"port {port} is in use")

    drops_log = out / "rtsp_loop.jsonl"
    loop = subprocess.Popen([PY, "-I", str(ROOT / "tools" / "rtsp_loop.py"), str(video), "--port", str(a.rtsp_port),
                             "--drop-every", str(a.drop_every), "--drop-for", str(a.drop_for), "--duration", str(duration + 60),
                             "--log", str(drops_log)], stdout=open(out / "rtsp_loop.log", "w"), stderr=subprocess.STDOUT)
    reader = subprocess.Popen([PY, "-I", "-u", str(ROOT / "lpr_web.py"), "--port", str(a.port), "--data", str(out),
                               "--config", str(out / "lpr_config.json")],
                              stdout=open(out / "reader.log", "w"), stderr=subprocess.STDOUT, cwd=str(ROOT))
    base = f"http://127.0.0.1:{a.port}"
    proc = None
    try:
        if not wait_http(base + "/api/health"):
            sys.exit("reader didn't start; see reader.log")
        time.sleep(2)
        try:
            import psutil
            proc = psutil.Process(reader.pid)
            kids = proc.children(recursive=True)  # a venv's python.exe on Windows is a launcher: measure the real one
            proc = max([proc] + kids, key=lambda p: p.memory_info().rss)
            proc.cpu_percent(None)
        except ImportError:
            pass
        viewer = Viewer(base, f"rtsp://127.0.0.1:{a.rtsp_port}/cars", "longtest", a.every)
        viewer.start()
        started, since, events, states, samples = time.time(), 0, [], [], []
        next_sample = next_print = 0  # seconds since start (a busy CPU makes exact-second checks miss)
        last_state = None
        print(f"long test: {a.minutes:.0f} min, drop {a.drop_for:.0f} s every {a.drop_every:.0f} s -> {out}", flush=True)
        while time.time() - started < duration:
            time.sleep(1)
            try:
                r = viewer.poll(since)
            except OSError as e:
                states.append({"at": time.time(), "state": f"poll failed: {e}"})
                continue
            since = r["next"]
            events += r["events"]
            cam = r.get("camera") or {}
            if cam.get("state") != last_state:
                states.append({"at": round(time.time(), 1), "state": cam.get("state"), "drops": cam.get("drops")})
                last_state = cam.get("state")
            elapsed = time.time() - started
            if proc and elapsed >= next_sample:
                next_sample += 30
                samples.append({"t": round(time.time() - started), "rss_mb": round(proc.memory_info().rss / 2**20, 1),
                                "cpu": proc.cpu_percent(None)})
            if elapsed >= next_print + 60:
                next_print += 60
                logged = sum(1 for e in events if not e.get("unread"))
                print(f"  {int((time.time() - started) / 60):>3} min: {logged} plates logged, {len(events) - logged} unreadable, "
                      f"camera {last_state}, drops {cam.get('drops')}", flush=True)
        viewer.stop.set()
        final = viewer.poll(0)
    finally:
        for p in (reader, loop):
            kill_tree(p)

    recs = [json.loads(line) for line in drops_log.read_text(encoding="utf-8").splitlines()] if drops_log.is_file() else []
    publishes = [r["at"] for r in recs if r["event"] == "publishing"]
    injected = [r["at"] for r in recs if r["event"] == "drop_start" and r["at"] < started + duration]
    cam = final.get("camera") or {}
    outages = cam.get("outages", [])
    per_label, matched, wrong, unread, unmatched = score(events, labels, publishes, loop_len, injected)
    passes = int(duration // loop_len) * len(labels)
    report = {
        "minutes": a.minutes, "loop_seconds": round(loop_len, 1), "cars_per_loop": len(labels),
        "car_passes_approx": passes, "viewer_frames": viewer.frames,
        "events": len(events), "correct": len(matched), "wrong": len(wrong), "unreadable": len(unread),
        "unmatched": len(unmatched), "wrong_reads": sorted(set(wrong)),
        "per_plate": {f"{p} ({n})": v for (p, n), v in sorted(per_label.items())},
        "drops_injected": len(injected), "drops_detected": cam.get("drops"),
        "reconnect_seconds": [round(o["back"] - o["lost"], 1) for o in outages],
        "camera_states": states, "memory": samples,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = [f"Long test {a.minutes:.0f} min, {passes} car passes (~{len(labels)} per {loop_len:.0f} s loop, fewer during drops)",
             f"Logged correctly: {len(matched)}   wrong plate: {len(wrong)}   unreadable (manual check): {len(unread)}   unmatched: {len(unmatched)}",
             f"Signal drops injected: {len(injected)}   detected by the reader: {cam.get('drops')}   "
             f"back after (s): {report['reconnect_seconds']}",
             f"Memory (MB) start -> end: {samples[0]['rss_mb'] if samples else '?'} -> {samples[-1]['rss_mb'] if samples else '?'}",
             "Per plate (condition): correct / wrong / unreadable"]
    lines += [f"  {k:<22} {v['correct']:>4} {v['wrong']:>4} {v['unreadable']:>4}" for k, v in report["per_plate"].items()]
    if wrong:
        lines.append("Wrong reads (read as, actual): " + ", ".join(f"{w} for {r}" for w, r in sorted(set(wrong))))
    (out / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
