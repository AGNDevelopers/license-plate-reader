"""Local web UI for the LPR demo. Runs the real pipeline from lpr_demo.py; stdlib server, no extra deps.

Usage:
    python lpr_web.py [--host 127.0.0.1] [--port 8000]
then open http://127.0.0.1:8000

Endpoints
    GET  /                      web/index.html (landing page)
    GET  /app                   web/app.html (the tool; #photos #drive-by #video #camera, #sim / #runall auto-start)
    GET  /assets/<file>         shared .css/.js/.svg from web/, .woff2 from web/fonts/ (no internet needed)
    GET  /api/health            {"ok": true} (status dot in the UI)
    GET  /api/samples           labelled sample images (samples/*_<PLATE>.jpg)
    GET  /samples/<name>        sample image file
    POST /api/detect            body = JPEG/PNG frame; query: session, t (seconds), det_conf, ocr_conf,
                                min_votes, ttl. Returns detections + any new de-duplicated plate events.
    POST /api/reset?session=    reset that session's tracker and event log
    POST /api/flush?session=&t= report plates still being tracked (end of video)
    GET  /stream?src=&session=  MJPEG of an RTSP URL / video file, annotated server-side
    GET  /api/events?session=&since=N   events produced by a /stream session
"""
import argparse
import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import cv2
import numpy as np

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from lpr_demo import PlateReader, PlateTracker, annotate  # noqa: E402

SAMPLES = ROOT / "samples"
WEB = ROOT / "web"
INDEX = WEB / "index.html"  # landing page
APP = WEB / "app.html"      # the tool itself
ASSET_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
               ".woff2": "font/woff2"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp"}
MAX_BODY = 20 * 1024 * 1024


class Session:
    def __init__(self):
        self.lock = threading.Lock()
        self.tracker = PlateTracker(report_unread=True)  # UI lists "plate unreadable" vehicles for manual checks
        self.events = []
        self.stop = False  # set when a new /stream replaces this one


SESSIONS, SESSIONS_LOCK = {}, threading.Lock()


def get_session(sid, fresh=False):
    with SESSIONS_LOCK:
        if fresh and sid in SESSIONS:
            SESSIONS[sid].stop = True
        if fresh or sid not in SESSIONS:
            SESSIONS[sid] = Session()
        return SESSIONS[sid]


def fnum(q, key, default, cast=float):
    try:
        return cast(q[key][0])
    except (KeyError, ValueError, IndexError):
        return default


def crop_b64(img, box, pad=4):
    x1, y1, x2, y2 = box
    h, w = img.shape[:2]
    crop = img[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
    if crop.size == 0:
        return None
    ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return "data:image/jpeg;base64," + base64.b64encode(buf).decode() if ok else None


def run_frame(img, q, sess):
    """Detect + read + (optionally) track one frame. Returns (results, events, ms)."""
    det_conf = fnum(q, "det_conf", 0.5)
    ocr_conf = fnum(q, "ocr_conf", 0.95)
    reader = PlateReader(det_conf=det_conf, ocr_conf=ocr_conf)
    t0 = time.perf_counter()
    results = reader.process(img)
    ms = (time.perf_counter() - t0) * 1000
    for r in results:  # crop first: in "best" mode the event fires after the car has left the frame
        r["box"] = list(r["box"])
        r["crop"] = crop_b64(img, r["box"])
        r["confident"] = r["ocr_conf"] >= ocr_conf
    events = []
    if sess is not None:
        with sess.lock:
            configure(sess.tracker, q)
            events = stamp(sess, sess.tracker.update(results, fnum(q, "t", time.monotonic())))
    for r in results:
        r.pop("probs", None)  # numpy array, not JSON-able
    return results, events, ms


def configure(tr, q):
    tr.ocr_conf = fnum(q, "ocr_conf", 0.95)
    tr.min_votes = fnum(q, "min_votes", 2, int)
    tr.ttl = fnum(q, "ttl", 60.0)
    mode = q.get("report", ["best"])[0]
    tr.report = mode if mode in ("best", "first") else "best"


def stamp(sess, events):
    now = time.time()
    for ev in events:
        ev["wall"] = time.strftime("%H:%M:%S", time.localtime(now))
        ev["date"] = time.strftime("%Y-%m-%d", time.localtime(now))
        ev["epoch"] = round(now, 3)
    sess.events.extend(events)
    return events


def list_samples():
    out = []
    for p in sorted(SAMPLES.iterdir()):
        if p.is_file() and p.suffix.lower() in IMAGE_EXT:
            plate = p.stem.rsplit("_", 1)[-1].upper() if "_" in p.stem else None
            out.append({"name": p.name, "plate": plate, "url": f"/samples/{p.name}"})
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter console: only errors
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(fmt, *args)

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            return self.send_file(INDEX, "text/html; charset=utf-8")
        if url.path in ("/app", "/app/", "/app.html"):
            return self.send_file(APP, "text/html; charset=utf-8")
        if url.path.startswith("/assets/"):
            name = unquote(url.path[len("/assets/"):])
            p = WEB / name
            # whitelist: a plain file name directly inside web/ or web/fonts/ with a known type (no traversal)
            sub, _, base = name.rpartition("/")
            if (sub in ("", "fonts") and base and "\\" not in base and base not in (".", "..")
                    and p.suffix in ASSET_TYPES and p.is_file()):
                return self.send_file(p, ASSET_TYPES[p.suffix])
            return self.send_json({"error": "not found"}, 404)
        if url.path == "/api/health":
            return self.send_json({"ok": True})
        if url.path == "/api/samples":
            return self.send_json(list_samples())
        if url.path.startswith("/samples/"):
            name = unquote(url.path[len("/samples/"):])
            allowed = {s["name"] for s in list_samples()}  # whitelist: no path traversal
            if name in allowed:
                return self.send_file(SAMPLES / name, "image/jpeg" if name.lower().endswith(("jpg", "jpeg")) else "image/png")
            return self.send_json({"error": "not found"}, 404)
        if url.path == "/api/events":
            sess = get_session(q.get("session", ["default"])[0])
            since = fnum(q, "since", 0, int)
            return self.send_json({"events": sess.events[since:], "next": len(sess.events)})
        if url.path == "/stream":
            return self.stream(q)
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        sid = q.get("session", [None])[0]
        if url.path == "/api/reset":
            get_session(sid or "default", fresh=True)
            return self.send_json({"ok": True})
        if url.path == "/api/flush":  # end of video: report plates still being tracked
            sess = get_session(sid or "default")
            with sess.lock:
                configure(sess.tracker, q)
                events = stamp(sess, sess.tracker.flush(fnum(q, "t", time.monotonic())))
            return self.send_json({"events": events})
        if url.path == "/api/detect":
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_BODY:
                return self.send_json({"error": "empty or too large body"}, 400)
            img = cv2.imdecode(np.frombuffer(self.rfile.read(n), np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                return self.send_json({"error": "could not decode image"}, 400)
            results, events, ms = run_frame(img, q, get_session(sid) if sid else None)
            return self.send_json({"results": results, "events": events, "ms": round(ms, 1),
                                   "size": [img.shape[1], img.shape[0]]})
        self.send_json({"error": "not found"}, 404)

    def stream(self, q):
        src = q.get("src", [""])[0].strip()
        sid = q.get("session", ["default"])[0]
        every = max(1, fnum(q, "every", 1, int))
        cap = cv2.VideoCapture(src)
        if not src or not cap.isOpened():
            return self.send_json({"error": f"cannot open source: {src}"}, 400)
        sess = get_session(sid, fresh=True)
        fps = cap.get(cv2.CAP_PROP_FPS) or 25
        live = "://" in src
        t0 = time.monotonic()
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        n, t = 0, 0.0
        try:
            while not sess.stop:
                ok, frame = cap.read()
                if not ok:
                    break
                n += 1
                if n % every:
                    continue
                t = time.monotonic() - t0 if live else n / fps
                results, _, _ = run_frame(frame, {**q, "t": [str(t)]}, sess)
                frame = annotate(frame, results, fnum(q, "ocr_conf", 0.95))
                ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(buf)).encode() + b"\r\n\r\n" + buf.tobytes() + b"\r\n")
                if not live:  # pace file playback to roughly real time
                    time.sleep(max(0.0, n / fps - (time.monotonic() - t0)))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            cap.release()
            with sess.lock:  # plates still in view when the stream ends or the viewer disconnects
                stamp(sess, sess.tracker.flush(t))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to expose on the LAN")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--open", action="store_true", help="open the page in the default browser once ready")
    a = ap.parse_args()
    PlateReader()  # load models before the first request
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://{'127.0.0.1' if a.host == '0.0.0.0' else a.host}:{a.port}"
    print(f"LPR demo UI: {url}  (Ctrl+C to stop)")
    if a.open:
        import webbrowser
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
