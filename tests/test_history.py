"""lpr_history: search events/<day>.jsonl across days, exports; /api/history on the web server."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import lpr_history as H
import lpr_store
from lpr_events import clean_config


def ms(text):  # local time -> epoch ms
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)


def fill(store, items, cfg=None):
    """items: (local time, plate, unread, source)."""
    cfg = cfg or clean_config({"watchlist": ["WAT123"], "camera_name": "Gate"})
    out = []
    for when, plate, unread, source in items:
        ev = {"time": 3.0, "first_seen": 1.0, "last_seen": 2.0, "plate": plate, "ocr_conf": 0.4 if unread else 0.97,
              "track": len(out) + 1, "votes": 0 if unread else 3, "reads": 3, "crop": "data:image/jpeg;base64,/9j/4AAQ"}
        if unread:
            ev["unread"] = True
        t = ms(when)
        out.append(store.record(ev, cfg, first_seen_ms=t, last_seen_ms=t + 1000, linked=source == "camera",
                                source=source, camera_name=None if source == "camera" else "Drive-by demo"))
    return out


ITEMS = [
    ("2026-11-22 08:00:00", "ABC1234", False, "camera"),
    ("2026-11-22 23:59:30", "NIC4391", False, "sim"),
    ("2026-11-23 00:00:10", "WAT123", False, "camera"),
    ("2026-11-23 12:30:00", "ABC1999", True, "camera"),
    ("2026-11-24 09:15:00", "XYZ789", False, "webcam"),
]


class Search(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = lpr_store.EventStore(self.tmp.name)
        self.envs = fill(self.store, ITEMS)
        self.ev = self.store.events

    def tearDown(self):
        self.tmp.cleanup()

    def plates(self, **kw):
        return [r["plate"] for r in H.search(self.ev, **kw)["events"]]

    def test_all_newest_first_across_days(self):
        res = H.search(self.ev)
        self.assertEqual(res["total"], 5)
        self.assertEqual(res["days"], ["2026-11-24", "2026-11-23", "2026-11-22"])
        self.assertEqual([r["plate"] for r in res["events"]], ["XYZ789", "ABC1999", "WAT123", "NIC4391", "ABC1234"])

    def test_plate_part_ignores_spaces_and_matches_best_guess(self):
        self.assertEqual(self.plates(plate="abc 1"), ["ABC1999", "ABC1234"])  # ABC1999 is an unreadable's best guess
        self.assertEqual(self.plates(plate="nic-43"), ["NIC4391"])
        self.assertEqual(self.plates(plate="QQQ"), [])

    def test_date_time_range_inclusive(self):
        self.assertEqual(self.plates(start="2026-11-23", end="2026-11-23"), ["ABC1999", "WAT123"])
        self.assertEqual(self.plates(start="2026-11-22T23:59", end="2026-11-23T00:00"), ["WAT123", "NIC4391"])
        self.assertEqual(self.plates(start="2026-11-24 09:15:00"), ["XYZ789"])
        self.assertEqual(self.plates(end="2026-11-22"), ["NIC4391", "ABC1234"])
        with self.assertRaises(ValueError):
            H.search(self.ev, start="yesterday")

    def test_kind_and_source_filters(self):
        self.assertEqual(self.plates(kinds={"plate_watchlist_hit"}), ["WAT123"])
        self.assertEqual(self.plates(kinds={"plate_unreadable"}), ["ABC1999"])
        self.assertEqual(self.plates(sources={"sim", "webcam"}), ["XYZ789", "NIC4391"])

    def test_paging(self):
        res = H.search(self.ev, limit=2, offset=2)
        self.assertEqual((res["total"], [r["plate"] for r in res["events"]]), (5, ["WAT123", "NIC4391"]))

    def test_row_fields_and_missing_picture(self):
        (r,) = H.search(self.ev, plate="WAT")["events"]
        self.assertEqual((r["date"], r["time"], r["result"], r["camera"], r["source_name"]),
                         ("2026-11-23", "00:00:10", "Watchlist", "Gate", "Network camera"))
        self.assertTrue(r["thumb"].startswith("/captures/2026-11-23/"))
        self.assertEqual(r["actions"], ["voice_alert"])
        (r,) = H.search(self.ev, plate="WAT", capture_exists=lambda url: False)["events"]
        self.assertIsNone(r["thumb"], "pruned picture -> no thumbnail")

    def test_broken_lines_and_other_files_are_skipped(self):
        with open(self.ev / "2026-11-24.jsonl", "a", encoding="utf-8") as f:
            f.write('{"half a line\n[]\n')
        (self.ev / "notes.jsonl").write_text("{}", encoding="utf-8")
        (self.ev / "outbox.sqlite3").write_bytes(b"x")
        self.assertEqual(H.search(self.ev)["total"], 5)

    def test_no_events_folder(self):
        self.assertEqual(H.search(Path(self.tmp.name) / "nope"), {"total": 0, "events": [], "days": [], "todo": 0})

    def test_exports(self):
        rows = H.search(self.ev)["events"]
        text = H.to_csv(rows)
        self.assertTrue(text.startswith("﻿Date,Time,Plate,Clarity,Read by camera,Checked by a person,Result,Certainty %,Other possible plates,Camera,Source,Picture,Event ID\r\n"))
        self.assertIn("2026-11-23,12:30:00,ABC1999,Needs a manual check,ABC1999,,Unreadable - check manually,,,Gate,Network camera,", text)
        self.assertIn("2026-11-24,09:15:00,XYZ789,Confirmed,XYZ789,,Logged,97,,Drive-by demo,Webcam,", text)
        data = json.loads(H.to_json(rows))
        self.assertEqual([e["event_id"] for e in data], [r["event_id"] for r in rows])
        self.assertEqual(data[0]["schema_version"], "1.1.0")

    def test_csv_formula_cells_are_neutralised(self):
        envs = fill(self.store, [("2026-11-25 10:00:00", "AAA111", False, "camera")],
                    clean_config({"camera_name": "=HYPERLINK(\"http://x\")"}))
        rows = H.search(self.ev, start="2026-11-25")["events"]
        self.assertEqual(rows[0]["event_id"], envs[0]["event_id"])
        self.assertIn(',"\'=HYPERLINK', H.to_csv(rows))  # quoted because the value has quotes; leading '


class Summary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = lpr_store.EventStore(self.tmp.name)
        fill(self.store, ITEMS + [
            ("2026-11-23 08:10:00", "ABC1234", False, "camera"),
            ("2026-11-23 08:40:00", "ABC1234", False, "camera"),
            ("2026-11-23 08:55:00", "WAT123", False, "sim"),
            ("2026-11-23 17:05:00", "QRS456", False, "camera"),
        ])

    def tearDown(self):
        self.tmp.cleanup()

    def test_counts_hours_and_lists(self):
        s = H.daily_summary(self.store.events, "2026-11-23")
        # day: WAT123 00:00, ABC1999 unreadable 12:30, ABC1234 x2 08:xx, WAT123 (sim) 08:55, QRS456 17:05
        self.assertEqual((s["vehicles"], s["logged"], s["different_plates"], s["returning"], s["watchlist_hits"], s["unreadable"]),
                         (6, 5, 3, 2, 2, 1))
        self.assertEqual((s["first_seen"], s["last_seen"]), ("00:00:10", "17:05:00"))
        self.assertEqual(s["hours"][8], 3)
        self.assertEqual(sum(s["hours"]), 6)
        self.assertEqual(s["busiest_hours"][0], {"hour": 8, "label": "08:00–09:00", "vehicles": 3})
        self.assertEqual([b["hour"] for b in s["busiest_hours"]], [8, 0, 12])  # ties: earlier hour first
        self.assertEqual([w["plate"] for w in s["watchlist"]], ["WAT123", "WAT123"])
        self.assertEqual(s["top_plates"], [{"plate": "ABC1234", "times": 2}, {"plate": "WAT123", "times": 2}])

    def test_source_filter_and_empty_day(self):
        s = H.daily_summary(self.store.events, "2026-11-23", sources={"camera"})
        self.assertEqual((s["vehicles"], s["watchlist_hits"]), (5, 1))
        e = H.daily_summary(self.store.events, "2026-01-01")
        self.assertEqual((e["vehicles"], e["busiest_hours"], e["first_seen"], e["hours"]), (0, [], None, [0] * 24))
        with self.assertRaises(ValueError):
            H.daily_summary(self.store.events, "../x")

    def test_summary_csv(self):
        text = H.summary_csv(H.daily_summary(self.store.events, "2026-11-23"))
        self.assertTrue(text.startswith("﻿Daily summary,2026-11-23\r\nVehicles seen,6\r\n"))
        self.assertIn("Busiest hours,08:00–09:00 (3); 00:00–01:00 (1); 12:00–13:00 (1)\r\n", text)
        self.assertIn("08:00,3\r\n", text)
        self.assertIn("Watchlist plates,Time,Camera,Clarity\r\nWAT123,00:00:10,Gate,Confirmed\r\n", text)
        self.assertIn("To check (likely + unreadable),1\r\n", text)


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import lpr_web
        cls.web = lpr_web
        cls.tmp = tempfile.TemporaryDirectory()
        cls.old = lpr_web.STORE
        lpr_web.STORE = lpr_store.EventStore(cls.tmp.name)
        fill(lpr_web.STORE, ITEMS)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), lpr_web.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.web.STORE = cls.old
        cls.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.status, r.headers, r.read()

    def test_search_api(self):
        _, _, body = self.get("/api/history?plate=abc&from=2026-11-22T00:00&to=2026-11-23T23:59&limit=1")
        res = json.loads(body)
        self.assertEqual((res["total"], res["events"][0]["plate"]), (2, "ABC1999"))
        self.assertIn("envelope", res["events"][0])
        _, _, body = self.get("/api/history?kind=plate_read,plate_watchlist_hit&source=camera")
        self.assertEqual([r["plate"] for r in json.loads(body)["events"]], ["WAT123", "ABC1234"])

    def test_bad_date_is_400(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/api/history?from=notadate")
        self.assertEqual(cm.exception.code, 400)

    def test_exports_download_everything_matching(self):
        st, hdr, body = self.get("/api/history/export?format=csv&source=camera")
        self.assertEqual(st, 200)
        self.assertIn("attachment; filename=\"plate_history_", hdr["Content-Disposition"])
        self.assertTrue(hdr["Content-Disposition"].endswith('.csv"'))
        self.assertEqual(body.decode("utf-8-sig").count("\r\n"), 1 + 3)
        _, hdr, body = self.get("/api/history/export?format=json")
        self.assertEqual(len(json.loads(body)), 5)
        self.assertTrue(hdr["Content-Type"].startswith("application/json"))

    def test_summary_api_and_exports(self):
        s = json.loads(self.get("/api/summary?day=2026-11-23")[2])
        self.assertEqual((s["vehicles"], s["watchlist_hits"], s["unreadable"]), (2, 1, 1))
        s = json.loads(self.get("/api/summary?day=2026-11-22&source=sim")[2])
        self.assertEqual(s["vehicles"], 1)
        _, hdr, body = self.get("/api/summary/export?day=2026-11-23&format=csv")
        self.assertEqual(hdr["Content-Disposition"], 'attachment; filename="daily_summary_2026-11-23.csv"')
        self.assertIn("Vehicles seen,2", body.decode("utf-8-sig"))
        _, hdr, body = self.get("/api/summary/export?day=2026-11-23&format=json")
        self.assertEqual(json.loads(body)["day"], "2026-11-23")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/api/summary?day=24-11-2026")
        self.assertEqual(cm.exception.code, 400)

    def test_page_served_and_picture_link_works(self):
        st, hdr, body = self.get("/history")
        self.assertEqual(st, 200)
        self.assertIn(b"<title>Plate History</title>", body)
        res = json.loads(self.get("/api/history?plate=WAT")[2])
        st, hdr, _ = self.get(res["events"][0]["thumb"])
        self.assertEqual((st, hdr["Content-Type"]), (200, "image/jpeg"))


if __name__ == "__main__":
    unittest.main()
