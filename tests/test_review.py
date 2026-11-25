"""A person's check of uncertain plates (2026-11-25): confirm / correct / not a plate / undo, stored in
events/reviews.jsonl beside the untouched event log, and applied in history, summary, exports, API."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer

import lpr_history as H
import lpr_store
from lpr_events import clean_config


def ms(text):
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)


def add(store, when, plate, grade, alts=(), source="camera", scene=True):
    ev = {"time": 3.0, "first_seen": 1.0, "last_seen": 2.0, "plate": plate, "ocr_conf": 0.7, "track": 1, "votes": 1,
          "reads": 4, "grade": grade, "clear_reads": 0, "alternatives": [{"plate": a, "score": 0.9} for a in alts],
          "crop": "data:image/jpeg;base64,/9j/4AAQ"}
    if scene:
        ev["scene"] = "data:image/jpeg;base64,/9j/4AAQSkZJRg=="
    if grade == "check":
        ev["unread"] = True
    t = ms(when)
    return store.record(ev, clean_config({"watchlist": ["WAT123"], "camera_name": "Gate"}), first_seen_ms=t,
                        last_seen_ms=t + 1000, linked=False, source=source)


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = lpr_store.EventStore(self.tmp.name)
        self.a = add(self.store, "2026-11-25 10:00:00", "NIE5952", "check", ["NIE5752"])
        self.b = add(self.store, "2026-11-25 10:05:00", "NIE3787", "likely", ["NIE5787"])
        self.c = add(self.store, "2026-11-25 10:10:00", "ABC123", "confirmed")
        self.day = "2026-11-25"

    def tearDown(self):
        self.tmp.cleanup()

    def test_scene_picture_saved(self):
        url = self.a["media"]["scene_url"]
        self.assertTrue(url.endswith(self.a["event_id"] + "_scene.jpg"))
        self.assertIsNotNone(self.store.capture_path(url))

    def test_add_and_load_reviews(self):
        self.store.add_review(self.a["event_id"], self.day, "correct", "nie 5787")
        r = self.store.add_review(self.b["event_id"], self.day, "confirm")
        self.assertEqual((r["plate"], r["read"]), ("NIE3787", "NIE3787"))
        rv = self.store.load_reviews()
        self.assertEqual(rv[self.a["event_id"]]["plate"], "NIE5787")
        self.store.add_review(self.b["event_id"], self.day, "undo")
        self.assertNotIn(self.b["event_id"], self.store.load_reviews())
        log = (self.store.events / f"{self.day}.jsonl").read_text(encoding="utf-8")
        self.assertIn("NIE5952", log, "the event log itself is never changed")

    def test_bad_reviews(self):
        for args, msg in (((self.a["event_id"], self.day, "correct", "X"), "2 to 12"),
                          (("not-an-id", self.day, "confirm"), "no such"),
                          ((self.a["event_id"], "2026-01-01", "confirm"), "no such"),
                          ((self.a["event_id"], "../x", "confirm"), "no such"),
                          ((self.a["event_id"], self.day, "delete"), "unknown action")):
            with self.assertRaisesRegex(ValueError, msg):
                self.store.add_review(*args)

    def rows(self, **kw):
        return H.search(self.store.events, reviews=self.store.load_reviews(), watchlist={"WAT123"}, **kw)

    def test_history_applies_checks(self):
        res = self.rows()
        self.assertEqual(res["todo"], 2)
        self.store.add_review(self.a["event_id"], self.day, "correct", "NIE5787")
        self.store.add_review(self.b["event_id"], self.day, "dismiss")
        res = self.rows()
        self.assertEqual(res["todo"], 0)
        by = {r["event_id"]: r for r in res["events"]}
        a = by[self.a["event_id"]]
        self.assertEqual((a["status"], a["plate"], a["read"], a["unread"]), ("reviewed", "NIE5787", "NIE5952", False))
        self.assertEqual(a["review"]["action"], "correct")
        self.assertTrue(a["scene"].endswith("_scene.jpg"))
        self.assertEqual(by[self.b["event_id"]]["status"], "dismissed")
        # filters and search
        self.assertEqual([r["event_id"] for r in self.rows(grades={"reviewed"})["events"]], [self.a["event_id"]])
        self.assertEqual(self.rows(grades={"todo"})["total"], 0)
        self.assertEqual(self.rows(plate="5787")["total"], 2, "corrected plate and an alternative both match")
        self.assertEqual(self.rows(plate="5952")["total"], 1, "the camera's read still finds it")

    def test_corrected_to_a_watchlist_plate_is_flagged(self):
        self.store.add_review(self.a["event_id"], self.day, "correct", "WAT123")
        (r,) = self.rows(plate="WAT")["events"]
        self.assertTrue(r["watch"])

    def test_summary_and_csv(self):
        self.store.add_review(self.a["event_id"], self.day, "correct", "NIE5787")
        self.store.add_review(self.b["event_id"], self.day, "dismiss")
        s = H.daily_summary(self.store.events, self.day, reviews=self.store.load_reviews())
        self.assertEqual((s["vehicles"], s["reviewed"], s["to_check"], s["unreadable"]), (2, 1, 0, 0),
                         "dismissed left out; the corrected one counts as checked, not unreadable")
        text = H.to_csv(self.rows()["events"])
        self.assertIn("NIE5787,Checked by a person,NIE5952,corrected from NIE5952 (", text)
        self.assertIn("Not a plate (dismissed),NIE3787,not a plate (", text)


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import lpr_web
        cls.web = lpr_web
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old = lpr_web.STORE
        lpr_web.STORE = lpr_store.EventStore(cls.tmp.name)
        cls.ev = add(lpr_web.STORE, "2026-11-25 11:00:00", "NIE5952", "check", ["NIE5752"])
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), lpr_web.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.web.STORE = cls.old
        cls.tmp.cleanup()

    def post(self, body, ctype="application/json"):
        req = urllib.request.Request(self.base + "/api/review", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def test_review_round_trip(self):
        row = self.post({"event_id": self.ev["event_id"], "date": "2026-11-25", "action": "correct", "plate": "NIE5787"})
        self.assertEqual((row["status"], row["plate"], row["read"]), ("reviewed", "NIE5787", "NIE5952"))
        res = json.loads(urllib.request.urlopen(f"{self.base}/api/history?grade=reviewed", timeout=10).read())
        self.assertEqual([r["plate"] for r in res["events"]], ["NIE5787"])
        row = self.post({"event_id": self.ev["event_id"], "date": "2026-11-25", "action": "undo"})
        self.assertEqual(row["status"], "check")

    def test_bad_requests(self):
        for body, ctype in (({"event_id": self.ev["event_id"], "date": "2026-11-25", "action": "correct", "plate": ""}, "application/json"),
                            ({"event_id": "x", "date": "2026-11-25", "action": "confirm"}, "application/json"),
                            ({"event_id": self.ev["event_id"], "date": "2026-11-25", "action": "confirm"}, "text/plain")):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.post(body, ctype)
            self.assertIn(cm.exception.code, (400, 415))

    def test_review_script_served(self):
        with urllib.request.urlopen(self.base + "/assets/review.js", timeout=10) as r:
            self.assertIn(b"PlateReview", r.read())


if __name__ == "__main__":
    unittest.main()
