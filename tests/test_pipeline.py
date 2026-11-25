"""End to end with the real models (skipped when vendor/ models are missing):
samples/ photos and a simulated drive-by through tracker -> envelope, the web API, and the
command line on a video file (frame time -> event time, as a future bookmark position)."""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import cv2

import lpr_demo
import lpr_store
from eval_real import labelled_samples
from eval_tracking import drive_by
from lpr_events import clean_config, wall_times

ROOT = Path(__file__).resolve().parent.parent
HAVE_MODELS = (lpr_demo.MODELS / "License_Plate_OCR.onnx").is_file()
CAM = "3f2c8a5e-1b7d-4e0a-9c55-0a1b2c3d4e5f"
FPS = 2.0


def sample(plate):
    return next(p for p, pl in labelled_samples().items() if pl == plate)


def run_sequence(frames, tracker, reader):
    events = []
    for i, f in enumerate(frames):
        res = reader.process(f)
        for r in res:
            r["crop"] = lpr_demo.crop_b64(f, r["box"])
        events += tracker.update(res, i / FPS)
    return events + tracker.flush(len(frames) / FPS)


@unittest.skipUnless(HAVE_MODELS, "models not in vendor/")
class Samples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reader = lpr_demo.PlateReader()
        cls.dir = tempfile.TemporaryDirectory()
        cls.store = lpr_store.EventStore(cls.dir.name)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def envelopes(self, frames, cfg, linked):
        evs = run_sequence(frames, lpr_demo.PlateTracker(report_unread=True), self.reader)
        out = []
        for ev in evs:
            first, last = wall_times(ev, 1_795_240_990_000)
            out.append(self.store.record(ev, cfg, first_seen_ms=first, last_seen_ms=last, linked=linked, source="test"))
        return out

    def test_each_sample_photo_held_in_view(self):
        """Every labelled photo shown for 4 frames: the readable ones give plate_read with the right
        plate; YEC652 (known model error, CLAUDE.md) must not be logged as a wrong plate."""
        cfg = clean_config({"camera_id": CAM})
        for path, plate in labelled_samples().items():
            img = cv2.imread(str(path))
            envs = self.envelopes([img] * 4, cfg, linked=True)
            with self.subTest(plate=plate):
                reads = [e for e in envs if e["reason_code"] == "plate_read"]
                if plate == "YEC652":
                    # known model misread: never *confirmed* wrong; it may be logged as "likely" (please check)
                    self.assertTrue(all(e["subject"]["plate"] == plate or e["context"]["grade"] == "likely" for e in reads))
                else:
                    self.assertEqual([e["subject"]["plate"] for e in reads], [plate])
                    self.assertEqual(reads[0]["camera"]["id"], CAM)
                    self.assertTrue(self.store.capture_path(reads[0]["media"]["thumbnail_url"]))
                    self.assertEqual(reads[0]["requested_actions"], [])

    def test_drive_by_watchlist_hit_with_and_without_camera(self):
        img = cv2.imread(str(sample("NIC4391")))
        frames = drive_by(img, 12, __import__("numpy").random.default_rng(1))
        for cam, linked in ((CAM, True), ("", True), (CAM, False)):
            with self.subTest(cam=cam, linked=linked):
                envs = self.envelopes(frames, clean_config({"camera_id": cam, "watchlist": "nic 4391"}), linked)
                hits = [e for e in envs if e["reason_code"] == "plate_watchlist_hit"]
                self.assertEqual(len(hits), 1)
                kinds = sorted(a["type"] for a in hits[0]["requested_actions"])
                self.assertEqual(kinds, ["nx_bookmark", "voice_alert"] if cam and linked else ["voice_alert"])
                ctx = hits[0]["context"]
                self.assertLess(ctx["first_seen"], ctx["last_seen"])


@unittest.skipUnless(HAVE_MODELS, "models not in vendor/")
class WebApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import lpr_web
        cls.web = lpr_web
        cls.dir = tempfile.TemporaryDirectory()
        cls.old = (lpr_web.STORE, lpr_web.CONFIG_FILE, lpr_web.CONFIG)
        lpr_web.STORE = lpr_store.EventStore(cls.dir.name)
        lpr_web.CONFIG_FILE = Path(cls.dir.name) / "lpr_config.json"
        lpr_web.CONFIG = clean_config({"camera_id": CAM, "camera_name": "Gate 1"})
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), lpr_web.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.web.STORE, cls.web.CONFIG_FILE, cls.web.CONFIG = cls.old
        cls.dir.cleanup()

    def call(self, path, body=None, ctype=None):
        req = urllib.request.Request(self.base + path, data=body, method="POST" if body is not None else "GET",
                                     headers={"Content-Type": ctype} if ctype else {})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers.get("Content-Type"), r.read()

    def test_config_watchlist_and_events(self):
        st, _, body = self.call("/api/config", json.dumps({"watchlist": "NIC 4391\nZZZ 999", "camera_id": "x"}).encode(), "application/json")
        c = json.loads(body)
        self.assertEqual(c["watchlist"], ["NIC4391", "ZZZ999"])
        self.assertFalse(c["linked"])  # an invalid id unlinks
        self.assertTrue(self.web.CONFIG_FILE.is_file())
        with self.assertRaises(urllib.error.HTTPError) as cm:  # cross-site form/text posts are refused
            self.call("/api/config", b'{"watchlist": []}', "text/plain")
        self.assertEqual(cm.exception.code, 415)

        jpg = cv2.imencode(".jpg", cv2.imread(str(sample("NIC4391"))))[1].tobytes()
        events = []
        for i in range(4):
            _, _, b = self.call(f"/api/detect?session=t1&source=sim&t={i * 0.5}", jpg, "image/jpeg")
            events += json.loads(b)["events"]
        _, _, b = self.call("/api/flush?session=t1&source=sim&t=9", b"")
        events += json.loads(b)["events"]
        (ev,) = events
        self.assertEqual(ev["reason"], "plate_watchlist_hit")
        env = ev["envelope"]
        self.assertEqual(env["camera"], {"id": None, "name": "Drive-by demo"})  # demo source: never linked
        self.assertEqual(env["context"]["source"], "sim")
        st, ctype, img = self.call(ev["thumb"])
        self.assertEqual((st, ctype, img[:2]), (200, "image/jpeg", b"\xff\xd8"))
        logs = list((Path(self.dir.name) / "events").glob("*.jsonl"))
        self.assertTrue(any(env["event_id"] in p.read_text(encoding="utf-8") for p in logs))

    def test_capture_traversal_refused(self):
        for bad in ("/captures/../lpr_config.json", "/captures/%2e%2e/lpr_config.json", "/captures/2026-11-24/..%2F..%2Flpr_web.py"):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.call(bad)
            self.assertEqual(cm.exception.code, 404)


@unittest.skipUnless(HAVE_MODELS, "models not in vendor/")
class CommandLineVideo(unittest.TestCase):
    def test_video_file_events(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            img = cv2.imread(str(sample("NJF7859")))
            frames = drive_by(img, 12, __import__("numpy").random.default_rng(2))
            h, w = frames[0].shape[:2]
            vid = d / "cars.avi"
            wr = cv2.VideoWriter(str(vid), cv2.VideoWriter_fourcc(*"MJPG"), FPS, (w, h))
            for f in frames:
                wr.write(f)
            wr.release()
            cfg = d / "cfg.json"
            cfg.write_text(json.dumps({"camera_id": CAM, "watchlist": ["NJF7859"]}), encoding="utf-8")
            out = subprocess.run([sys.executable, "-I", str(ROOT / "lpr_demo.py"), str(vid), "--events", str(d / "ev.jsonl"),
                                  "--config", str(cfg), "--store", str(d)], capture_output=True, text=True, timeout=300)
            self.assertEqual(out.returncode, 0, out.stderr)
            envs = [json.loads(line) for line in (d / "ev.jsonl").read_text(encoding="utf-8").splitlines()]
            hits = [e for e in envs if e["reason_code"] == "plate_watchlist_hit"]
            self.assertEqual(len(hits), 1, envs)
            e = hits[0]
            self.assertIsNone(e["camera"]["id"])  # a file is not the linked camera
            self.assertEqual(e["context"]["source"], "video")
            self.assertIsInstance(e["context"]["frame"], int)
            self.assertEqual([a["type"] for a in e["requested_actions"]], ["voice_alert"])
            self.assertEqual(len(list((d / "captures").rglob("*.jpg"))), len(envs))
            self.assertEqual(len((d / "events").glob("*.jsonl").__next__().read_text(encoding="utf-8").splitlines()), len(envs))


if __name__ == "__main__":
    unittest.main()
