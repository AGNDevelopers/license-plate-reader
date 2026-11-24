"""lpr_store: config file, captures, daily JSONL, pruning; PlateTracker first/last-seen times."""
import json
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

import numpy as np

import lpr_store as S
from lpr_demo import PlateTracker
from lpr_events import clean_config

JPEG = "data:image/jpeg;base64,/9j/4AAQSkZJRg=="


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = S.EventStore(self.root)

    def tearDown(self):
        self.dir.cleanup()

    def test_config_roundtrip_and_bad_file(self):
        path = self.root / "lpr_config.json"
        self.assertEqual(S.load_config(path), clean_config({}))  # missing -> defaults
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(S.load_config(path), clean_config({}))
        saved = S.save_config({"camera_name": "Gate", "watchlist": "abc 123"}, path)
        self.assertEqual(S.load_config(path), saved)
        self.assertEqual(saved["watchlist"], ["ABC123"])

    def test_record_saves_capture_and_log(self):
        ev = {"time": 3.0, "first_seen": 1.0, "last_seen": 2.5, "plate": "ABC123", "ocr_conf": 0.99, "track": 1,
              "votes": 3, "reads": 3, "crop": JPEG}
        ms = time.time() * 1000
        env = self.store.record(ev, clean_config({"watchlist": ["ABC123"]}), first_seen_ms=ms, last_seen_ms=ms + 1500,
                                linked=False, source="sim", camera_name="Drive-by demo", now_ms=ms + 2500)
        url = env["media"]["thumbnail_url"]
        self.assertRegex(url, r"^/captures/\d{4}-\d{2}-\d{2}/[0-9a-f-]{36}\.jpg$")
        self.assertTrue(url.endswith(env["event_id"] + ".jpg"))
        self.assertEqual(self.store.capture_path(url).read_bytes()[:3], b"\xff\xd8\xff")
        (log,) = list((self.root / "events").glob("*.jsonl"))
        self.assertEqual(json.loads(log.read_text(encoding="utf-8").strip()), env)
        self.assertEqual(env["reason_code"], "plate_watchlist_hit")

    def test_record_without_crop(self):
        env = self.store.record({"time": 1, "plate": "AB1", "ocr_conf": 0.99, "track": 1}, clean_config({}),
                                first_seen_ms=1e12, last_seen_ms=1e12, linked=False)
        self.assertIsNone(env["media"]["thumbnail_url"])

    def test_capture_path_whitelist(self):
        for bad in ("/captures/../lpr_config.json", "/captures/2026-11-24/../../x.jpg", "/captures/x/y.jpg",
                    "/captures/2026-11-24/notauuid.jpg", "/captures/2026-11-24/" + "a" * 36 + ".png"):
            self.assertIsNone(self.store.capture_path(bad), bad)

    def test_bad_crop_is_ignored(self):
        self.assertIsNone(self.store.save_capture("3f2c8a5e-1b7d-4e0a-9c55-0a1b2c3d4e5f", "data:image/jpeg;base64,@@", 1e12))
        self.assertIsNone(self.store.save_capture("../../evil", JPEG, 1e12))

    def test_prune(self):
        for d in ("2026-10-01", "2026-11-20", "2026-11-24", "notes"):
            (self.root / "captures" / d).mkdir(parents=True)
        removed = self.store.prune(30, today=date(2026, 11, 24))
        self.assertEqual(removed, ["2026-10-01"])
        self.assertEqual(sorted(p.name for p in (self.root / "captures").iterdir()), ["2026-11-20", "2026-11-24", "notes"])


class TrackerTimes(unittest.TestCase):
    @staticmethod
    def res(x, conf):
        p = np.full((9, 37), 0.001)
        for i, ch in enumerate("ABC123" + "   "):
            p[i, 36 if ch == " " else "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ".index(ch)] = 1.0
        return [{"box": [x, 100, x + 80, 130], "det_score": 0.9, "text": "ABC123", "ocr_conf": conf, "probs": p}]

    def test_first_and_last_seen_on_events(self):
        tr, ev = PlateTracker(), []
        for i in range(4):
            ev += tr.update(self.res(100 + i * 4, 0.99), 2.0 + i * 0.5)
        ev += tr.update([], 6.0)
        (e,) = ev
        self.assertEqual((e["first_seen"], e["last_seen"], e["time"]), (2.0, 3.5, 6.0))

    def test_unreadable_events_carry_times(self):
        tr, ev = PlateTracker(report_unread=True), []
        for i in range(3):
            ev += tr.update(self.res(100, 0.4), 1.0 + i)
        ev += tr.update([], 9.0)
        (e,) = ev
        self.assertTrue(e["unread"])
        self.assertEqual((e["first_seen"], e["last_seen"]), (1.0, 3.0))


if __name__ == "__main__":
    unittest.main()
