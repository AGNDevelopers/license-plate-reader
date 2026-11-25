"""Local web UI for the LPR demo. Runs the real pipeline from lpr_demo.py; stdlib server, no extra deps.

Usage:
    python lpr_web.py [--host 127.0.0.1] [--port 8000]
then open http://127.0.0.1:8000

Endpoints
    GET  /                      redirects to /app (the landing page is archived in archive/homepage/)
    GET  /app                   web/app.html (the tool; #photos #video #camera, #runall / #webcam auto-start)
    GET  /history               web/history.html (search past days; #summary = daily summary)
    GET  /api/history?plate=&from=&to=&kind=&source=&grade=&limit=&offset=   search events/*.jsonl (lpr_history.py)
    GET  /api/history/export?format=csv|json&<same filters>           download all matches
    GET  /api/summary?day=YYYY-MM-DD&source=   daily summary (lpr_history.daily_summary)
    GET  /api/summary/export?day=&format=csv|json&source=
    GET  /assets/<file>         shared .css/.js/.svg from web/, .woff2 from web/fonts/, icons from web/icons/ (no internet needed)
    GET  /api/health            {"ok": true} (status dot in the UI)
    GET  /api/samples           labelled sample images (samples/*_<PLATE>.jpg)
    GET  /samples/<name>        sample image file
    POST /api/detect            body = JPEG/PNG frame; query: session, t (seconds), det_conf, ocr_conf,
                                min_votes, ttl. Returns detections + any new de-duplicated plate events.
    POST /api/reset?session=    reset that session's tracker and event log
    POST /api/flush?session=&t= report plates still being tracked (end of video)
    GET  /stream?src=&session=  MJPEG of an RTSP URL / video file, annotated server-side
    GET  /api/events?session=&since=N   events produced by a /stream session, plus "camera": its signal state
                                (live | reconnecting | ended), drops, since, attempt, last_frame_age
    GET  /api/config            camera name, site, linked or not, watchlist
    POST /api/config            JSON body (Content-Type application/json) merged into lpr_config.json
    GET  /captures/<day>/<id>.jpg   plate picture of an event (media.thumbnail_url)
    POST /api/review            JSON {event_id, date, action: confirm|correct|dismiss|undo, plate?}: a person's
                                check of a plate event (events/reviews.jsonl); returns the updated history row
    GET  /api/delivery          platform delivery status (enabled, writable, waiting, last error)

Every plate event is also an envelope in the platform's event format (lpr_events.py), with its
picture in captures/ and a line in events/<day>.jsonl (lpr_store.py). Sessions say their `source`
(sim | video | webcam; /stream = camera): only a live network camera is "linked", i.e. gets the
configured NX camera id and so bookmark actions.
With LPR_EMIT_EVENTS=1 + LPR_DATABASE_URL, envelopes are also delivered to Post-Processing's
post_processing.events by lpr_delivery.py (background thread; never blocks reading).
"""
import argparse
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
from lpr_demo import PlateReader, PlateTracker, annotate, crop_b64, scene_b64  # noqa: E402
from lpr_events import clean_config, wall_times  # noqa: E402
from lpr_store import CONFIG_PATH, EventStore, load_config, save_config  # noqa: E402
import lpr_delivery  # noqa: E402
import lpr_history  # noqa: E402

SAMPLES = ROOT / "samples"
WEB = ROOT / "web"
APP = WEB / "app.html"      # the tool itself
HISTORY = WEB / "history.html"
ASSET_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
               ".woff2": "font/woff2"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp"}
MAX_BODY = 20 * 1024 * 1024
MAX_CONFIG_BODY = 1024 * 1024
STORE = EventStore(ROOT)              # tests point these at a temp folder
CONFIG_FILE = CONFIG_PATH
CONFIG, CONFIG_LOCK = load_config(CONFIG_FILE), threading.Lock()
DELIVERY = None                       # lpr_delivery.Delivery when LPR_EMIT_EVENTS is on (main / tests)
# Network camera robustness: OpenCV/FFmpeg open + read timeouts (a stalled camera can't freeze the
# loop), and the wait before each reconnect attempt after the signal drops (then every 15 s).
CAPTURE_TIMEOUT_MS = 5000
RECONNECT_DELAYS = (1, 2, 2) + (5,) * 11 + (10, 15)  # s: every 5 s for the first minute (long test: 10 s gaps made a 20 s drop cost 32 s), then 10, then 15
# Browser sources: (camera name in the event, linked). A demo or a local file never gets NX bookmarks.
SOURCES = {"sim": ("Drive-by demo", False), "video": ("Video file", False), "webcam": ("Webcam", False)}


class Session:
    def __init__(self):
        self.lock = threading.Lock()
        self.tracker = PlateTracker(report_unread=True)  # UI lists "plate unreadable" vehicles for manual checks
        self.events = []
        self.stop = False  # set when a new /stream replaces this one
        self.source, self.camera_name, self.linked = "sim", "Drive-by demo", False
        self.gen = 0  # bumped by each /stream on this session; an older loop sees it and stops
        self.camera = None  # network camera signal state (stream()), shown by the UI


def open_capture(src):
    """A capture with open/read timeouts (tests replace this)."""
    try:
        return cv2.VideoCapture(src, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, CAPTURE_TIMEOUT_MS,
                                                      cv2.CAP_PROP_READ_TIMEOUT_MSEC, CAPTURE_TIMEOUT_MS])
    except (cv2.error, TypeError):
        return cv2.VideoCapture(src)


class Grabber(threading.Thread):
    """Reads a live camera as fast as it delivers and keeps only the newest frame. Plate reading is
    slower than a camera's frame rate; reading frames in order made the reader fall further and
    further behind real time (long test 2026-11-24: plates matched to the car after). Owns and
    releases the capture."""

    def __init__(self, cap):
        super().__init__(daemon=True, name="camera-grabber")
        self.cap, self.lock = cap, threading.Lock()
        self.frame, self.at, self.seq = None, 0.0, 0
        self.new, self.halt = threading.Event(), threading.Event()
        self.failed = False

    def start(self):
        super().start()
        return self

    def run(self):
        try:
            while not self.halt.is_set():
                ok, frame = self.cap.read()
                if not ok:
                    self.failed = True
                    break
                with self.lock:
                    self.frame, self.at, self.seq = frame, time.monotonic(), self.seq + 1
                self.new.set()
        finally:
            self.cap.release()
            self.new.set()

    def take(self, timeout):
        """(frame, monotonic time, sequence no.) of the newest frame, once one has arrived since the
        last take; None after `timeout` s without one."""
        if not self.new.wait(timeout):
            return None
        self.new.clear()
        with self.lock:
            return (self.frame, self.at, self.seq) if self.frame is not None else None


def lost_frame(last, attempt, lost_at):
    """What the viewer sees while the camera is down: the last picture dimmed, with plain words."""
    img = (last * 0.25).astype(np.uint8) if last is not None else np.full((540, 960, 3), 24, np.uint8)
    h, w = img.shape[:2]
    scale = max(0.6, w / 1100)
    lines = [("CAMERA SIGNAL LOST", 1.4 * scale, (80, 90, 255), 3),
             (f"Reconnecting automatically (attempt {attempt})", 0.8 * scale, (235, 235, 235), 2),
             (f"Lost at {time.strftime('%H:%M:%S', time.localtime(lost_at))}", 0.7 * scale, (190, 190, 190), 2)]
    y = h // 2 - int(40 * scale)
    for text, size, color, thick in lines:
        (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, size, thick)
        cv2.putText(img, text, ((w - tw) // 2, y), cv2.FONT_HERSHEY_SIMPLEX, size, color, thick, cv2.LINE_AA)
        y += th + int(26 * scale)
    return img


def set_source(sess, q):
    src = q.get("source", [None])[0]
    if src in SOURCES:
        sess.source = src
        sess.camera_name, sess.linked = SOURCES[src]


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
        r["scene"] = scene_b64(img, r["box"])  # wider view, saved with the event for a person to check
        r["confident"] = r["ocr_conf"] >= ocr_conf
    events = []
    if sess is not None:
        with sess.lock:
            configure(sess.tracker, q)
            set_source(sess, q)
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
    """Add wall-clock times and the platform envelope to new tracker events (picture saved, envelope
    logged). The UI keeps using the flat fields; `envelope` is what the platform will receive.
    Times are the first sighting, as on the NX timeline."""
    now = time.time()
    with CONFIG_LOCK:
        config = CONFIG
    for ev in events:
        first_ms, last_ms = wall_times(ev, now * 1000)
        env = STORE.record(ev, config, first_seen_ms=first_ms, last_seen_ms=last_ms, linked=sess.linked,
                           source=sess.source, camera_name=sess.camera_name, now_ms=now * 1000)
        if DELIVERY is not None:
            DELIVERY.submit(env)  # local outbox + wake the writer; never waits for the database
        ev["wall"] = time.strftime("%H:%M:%S", time.localtime(first_ms / 1000))
        ev["date"] = time.strftime("%Y-%m-%d", time.localtime(first_ms / 1000))
        ev["epoch"] = round(first_ms / 1000, 3)
        ev["reason"] = env["reason_code"]
        ev["thumb"] = env["media"]["thumbnail_url"]
        ev["envelope"] = env
        ev["scene_url"] = env["media"].get("scene_url")
        ev.pop("scene", None)  # saved to disk; not sent to the page as base64
    sess.events.extend(events)
    return events


def watchlist_set():
    with CONFIG_LOCK:
        return set(CONFIG["watchlist"])


def public_config():
    with CONFIG_LOCK:
        c = CONFIG
        return {"camera_name": c["camera_name"], "camera_label": c["camera_label"], "site": c["site"],
                "linked": bool(c["camera_id"]), "camera_id": c["camera_id"], "watchlist": c["watchlist"],
                "captures_keep_days": c["captures_keep_days"]}


def update_config(changes):
    """Merge top-level keys into the config, clean, save to lpr_config.json; used from the next event."""
    global CONFIG
    with CONFIG_LOCK:
        CONFIG = clean_config({**CONFIG, **{k: v for k, v in changes.items() if k in CONFIG}})
        try:
            save_config(CONFIG, CONFIG_FILE)
        except OSError as e:
            print(f"could not save {CONFIG_FILE}: {e}", file=sys.stderr)
        return CONFIG


def prune_loop():
    """Delete old plate pictures at start-up and then daily (config captures_keep_days)."""
    while True:
        with CONFIG_LOCK:
            keep = CONFIG["captures_keep_days"]
        removed = STORE.prune(keep)
        if removed:
            print(f"removed plate pictures older than {keep} days: {', '.join(removed)}")
        time.sleep(24 * 3600)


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

    def send_download(self, text, ctype, filename):
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def history(self, q, export=None):
        def csv_set(key):
            v = q.get(key, [""])[0]
            return {x for x in v.split(",") if x} or None
        try:
            res = lpr_history.search(STORE.events, plate=q.get("plate", [""])[0], start=q.get("from", [""])[0],
                                     end=q.get("to", [""])[0], kinds=csv_set("kind"), sources=csv_set("source"), grades=csv_set("grade"),
                                     limit=0 if export else min(500, fnum(q, "limit", 100, int)),
                                     offset=0 if export else fnum(q, "offset", 0, int),
                                     capture_exists=lambda url: STORE.capture_path(url) is not None,
                                     reviews=STORE.load_reviews(), watchlist=watchlist_set())
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        if export == "csv":
            return self.send_download(lpr_history.to_csv(res["events"]), "text/csv; charset=utf-8",
                                      f"plate_history_{time.strftime('%Y-%m-%d_%H%M')}.csv")
        if export == "json":
            return self.send_download(lpr_history.to_json(res["events"]), "application/json; charset=utf-8",
                                      f"plate_history_{time.strftime('%Y-%m-%d_%H%M')}.json")
        return self.send_json(res)

    def summary(self, q, export=False):
        day = q.get("day", [""])[0] or time.strftime("%Y-%m-%d")
        sources = {x for x in q.get("source", [""])[0].split(",") if x} or None
        try:
            s = lpr_history.daily_summary(STORE.events, day, sources=sources,
                                          capture_exists=lambda url: STORE.capture_path(url) is not None,
                                          reviews=STORE.load_reviews(), watchlist=watchlist_set())
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        if not export:
            return self.send_json(s)
        if q.get("format", ["csv"])[0] == "json":
            s.pop("days", None)
            return self.send_download(json.dumps(s, indent=2), "application/json; charset=utf-8", f"daily_summary_{day}.json")
        return self.send_download(lpr_history.summary_csv(s), "text/csv; charset=utf-8", f"daily_summary_{day}.csv")

    def read_json(self):
        """A JSON object body, only with Content-Type application/json (a cross-site page can't send
        that without a CORS preflight, which this server never answers). None after an error reply."""
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            self.send_json({"error": "Content-Type must be application/json"}, 415)
            return None
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= MAX_CONFIG_BODY:
            self.send_json({"error": "empty or too large body"}, 400)
            return None
        try:
            body = json.loads(self.rfile.read(n))
        except ValueError:
            self.send_json({"error": "invalid JSON"}, 400)
            return None
        if not isinstance(body, dict):
            self.send_json({"error": "expected a JSON object"}, 400)
            return None
        return body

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
            # the system opens straight on the Reader; the old landing page is archived in archive/homepage/
            self.send_response(302)
            self.send_header("Location", "/app")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path in ("/app", "/app/", "/app.html"):
            return self.send_file(APP, "text/html; charset=utf-8")
        if url.path in ("/history", "/history/", "/history.html"):
            return self.send_file(HISTORY, "text/html; charset=utf-8")
        if url.path == "/api/history":
            return self.history(q)
        if url.path in ("/api/summary", "/api/summary/export"):
            return self.summary(q, export=url.path.endswith("/export"))
        if url.path == "/api/history/export":
            fmt = q.get("format", ["csv"])[0]
            return self.history(q, export=fmt if fmt in ("csv", "json") else "csv")
        if url.path.startswith("/assets/"):
            name = unquote(url.path[len("/assets/"):])
            p = WEB / name
            # whitelist: a plain file name directly inside web/, web/fonts/, web/icons/ or web/icons/fonts/ with a known type (no traversal)
            sub, _, base = name.rpartition("/")
            if (sub in ("", "fonts", "icons", "icons/fonts") and base and "\\" not in base and base not in (".", "..")
                    and p.suffix in ASSET_TYPES and p.is_file()):
                return self.send_file(p, ASSET_TYPES[p.suffix])
            return self.send_json({"error": "not found"}, 404)
        if url.path == "/api/delivery":
            return self.send_json(DELIVERY.status() if DELIVERY is not None else {"enabled": False})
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
        if url.path == "/api/config":
            return self.send_json(public_config())
        if url.path.startswith("/captures/"):
            p = STORE.capture_path(unquote(url.path))
            return self.send_file(p, "image/jpeg") if p else self.send_json({"error": "not found"}, 404)
        if url.path == "/api/events":
            sess = get_session(q.get("session", ["default"])[0])
            since = fnum(q, "since", 0, int)
            cam = dict(sess.camera) if sess.camera else None
            if cam:
                cam["last_frame_age"] = round(time.time() - cam.pop("last_frame"), 1)
            return self.send_json({"events": sess.events[since:], "next": len(sess.events), "camera": cam})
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
                set_source(sess, q)
                events = stamp(sess, sess.tracker.flush(fnum(q, "t", time.monotonic())))
            return self.send_json({"events": events})
        if url.path == "/api/review":
            body = self.read_json()
            if body is None:
                return None
            try:
                STORE.add_review(str(body.get("event_id", "")), str(body.get("date", "")), str(body.get("action", "")),
                                 body.get("plate"), str(body.get("by") or ""))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
            env = STORE.find_event(body["event_id"], body["date"])
            return self.send_json(lpr_history.row(env, lambda u: STORE.capture_path(u) is not None,
                                                  STORE.load_reviews().get(body["event_id"]), watchlist_set()))
        if url.path == "/api/config":
            # JSON only: a cross-site page can't send that without a CORS preflight, which this server
            # never answers, so other websites can't change the watchlist or the camera link.
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self.send_json({"error": "Content-Type must be application/json"}, 415)
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_CONFIG_BODY:
                return self.send_json({"error": "empty or too large body"}, 400)
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                return self.send_json({"error": "invalid JSON"}, 400)
            if not isinstance(body, dict):
                return self.send_json({"error": "expected a JSON object"}, 400)
            update_config(body)
            return self.send_json(public_config())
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
        """MJPEG of an RTSP/HTTP camera or a video file, plates marked. A live camera is read by a
        Grabber (newest frame only, so the reader never falls behind real time); one that drops is
        reconnected automatically (RECONNECT_DELAYS) while the viewer sees a "signal lost" picture.
        `resume=1` re-attaches a viewer to the same session (tracker and log kept)."""
        src = q.get("src", [""])[0].strip()
        sid = q.get("session", ["default"])[0]
        every = max(1, fnum(q, "every", 1, int))
        resume = q.get("resume", ["0"])[0] == "1"
        cap = open_capture(src) if src else None
        if cap is None or not cap.isOpened():
            return self.send_json({"error": f"cannot open source: {src}"}, 400)
        sess = get_session(sid, fresh=not resume)
        sess.gen += 1
        gen = sess.gen
        fps = cap.get(cv2.CAP_PROP_FPS) or 25
        live = "://" in src
        with CONFIG_LOCK:
            sess.source, sess.linked = ("camera", True) if live else ("video", False)
            sess.camera_name = CONFIG["camera_name"] if live else "Video file"
        now = time.time()
        cam = sess.camera if resume and sess.camera else {"drops": 0, "outages": []}
        cam.update(state="live", since=now, attempt=0, last_frame=now, live=live)
        sess.camera = cam
        t0 = time.monotonic()
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def send(img):
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                             + str(len(buf)).encode() + b"\r\n\r\n" + buf.tobytes() + b"\r\n")
            self.wfile.flush()

        def process(frame, t):
            results, _, _ = run_frame(frame, {**q, "t": [str(t)]}, sess)
            send(annotate(frame, results, fnum(q, "ocr_conf", 0.95)))

        def reconnect(last):
            """The camera dropped: report plates in view, show it, retry until back. New Grabber or None."""
            lost_at = time.time()
            cam.update(state="reconnecting", since=lost_at, attempt=0, drops=cam["drops"] + 1)
            print(f"[!] Camera signal lost at {time.strftime('%H:%M:%S')}; reconnecting automatically")
            with sess.lock:
                stamp(sess, sess.tracker.flush(time.monotonic() - t0))
            while running():
                cam["attempt"] += 1
                wait_until = time.monotonic() + RECONNECT_DELAYS[min(cam["attempt"] - 1, len(RECONNECT_DELAYS) - 1)]
                while running() and time.monotonic() < wait_until:
                    send(lost_frame(last, cam["attempt"], lost_at))  # also notices a viewer that left
                    time.sleep(min(1.0, max(0.05, wait_until - time.monotonic())))
                if not running():
                    return None
                c = open_capture(src)
                if c.isOpened():
                    back = time.time()
                    cam["outages"] = (cam["outages"] + [{"lost": round(lost_at, 1), "back": round(back, 1)}])[-20:]
                    cam.update(state="live", since=back, attempt=0, last_frame=back)
                    print(f"[*] Camera back at {time.strftime('%H:%M:%S')} after {back - lost_at:.0f} s")
                    return Grabber(c).start()
                c.release()
            return None

        running = lambda: not sess.stop and sess.gen == gen  # noqa: E731
        n, t, last, grab = 0, 0.0, None, None
        try:
            if not live:  # a video file: every frame in order, paced to real time
                while running():
                    ok, frame = cap.read()
                    if not ok:
                        break
                    n += 1
                    cam["last_frame"] = time.time()
                    if n % every:
                        continue
                    t = n / fps
                    process(frame, t)
                    time.sleep(max(0.0, n / fps - (time.monotonic() - t0)))
            else:
                grab, cap = Grabber(cap).start(), None  # the grabber owns the capture now
                done = 0  # sequence number of the last frame processed
                while running():
                    got = grab.take(1.0)
                    if grab.failed:
                        grab = reconnect(last)
                        done = 0
                        if grab is None:
                            break
                        continue
                    if got is None:
                        continue  # nothing new for a second; the capture's read timeout decides when it's a drop
                    frame, at, seq = got
                    cam["last_frame"] = time.time()
                    if done and seq - done < every:
                        continue
                    done, last = seq, frame
                    t = at - t0
                    process(frame, t)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass  # the viewer left
        finally:
            if cap is not None:
                cap.release()
            if grab is not None:
                grab.halt.set()  # it releases the capture itself (within the read timeout)
            if sess.gen == gen:
                cam["state"] = "ended"
                with sess.lock:  # plates still in view when the stream ends or the viewer disconnects
                    stamp(sess, sess.tracker.flush(t if not live else time.monotonic() - t0))


class Server(ThreadingHTTPServer):
    """Claims the port exclusively. Python's default SO_REUSEADDR on Windows lets a second copy bind
    the same port and silently answer instead of the first (seen 2026-11-24 with two start-ups)."""
    allow_reuse_address = False

    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start_delivery(env=None):
    """Platform delivery (Phase 2) when LPR_EMIT_EVENTS=1 and LPR_DATABASE_URL are set."""
    global DELIVERY
    enabled, dsn, sources = lpr_delivery.settings_from_env(env)
    if not enabled:
        print("Platform events: off (set LPR_EMIT_EVENTS=1 and LPR_DATABASE_URL to deliver to post_processing.events)")
        return None
    DELIVERY = lpr_delivery.Delivery(dsn, lpr_delivery.Outbox(STORE.events / "outbox.sqlite3"), sources=sources).start()
    print(f"Platform events: on, delivering sources {', '.join(sorted(sources))}")
    return DELIVERY


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to expose on the LAN")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--open", action="store_true", help="open the page in the default browser once ready")
    ap.add_argument("--data", help="folder for captures/ and events/ (default: next to lpr_web.py)")
    ap.add_argument("--config", help="lpr_config.json to use (default: next to lpr_web.py)")
    a = ap.parse_args()
    global STORE, CONFIG_FILE, CONFIG
    if a.data:
        STORE = EventStore(a.data)
    if a.config:
        CONFIG_FILE = Path(a.config)
        CONFIG = load_config(CONFIG_FILE)
    PlateReader()  # load models before the first request
    url = f"http://{'127.0.0.1' if a.host == '0.0.0.0' else a.host}:{a.port}"
    try:
        srv = Server((a.host, a.port), Handler)
    except OSError:
        sys.exit(f"Port {a.port} is already in use: the Plate Reader may already be running at {url}")
    threading.Thread(target=prune_loop, daemon=True).start()
    start_delivery()
    print(f"LPR demo UI: {url}  (Ctrl+C to stop)")
    if a.open:
        import webbrowser
        webbrowser.open(url + "/app")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
