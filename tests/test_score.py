"""lpr_score: label parsing, matching labels to logged plates, summary/report; an end-to-end run on a
short generated video (real models; skipped without vendor/ or ffmpeg)."""
import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import lpr_score as S

ROOT = Path(__file__).resolve().parent.parent


def ev(plate, first, last, unread=False, conf=0.98):
    e = {"plate": plate, "time": last + 1, "first_seen": first, "last_seen": last, "ocr_conf": conf, "track": 1,
         "crop": "data:image/jpeg;base64,/9j/4AAQ"}
    if unread:
        e["unread"] = True
    return e


def write_labels(path, rows, header="time,plate,note"):
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


class Labels(unittest.TestCase):
    def test_parse_time(self):
        self.assertEqual(S.parse_time("12.5"), 12.5)
        self.assertEqual(S.parse_time("1:02.5"), 62.5)
        self.assertEqual(S.parse_time("1:00:03"), 3603)
        for bad in ("", "abc", "1:2:3:4", "-3"):
            with self.assertRaises(ValueError):
                S.parse_time(bad)
        self.assertEqual(S.fmt_time(62.5), "1:02.5")

    def test_load_labels(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_labels(Path(d) / "v.labels.csv", ["0:20,abc 123,night", "5,?,", "", "1:00:00,XY-99,"])
            got = S.load_labels(p)
            self.assertEqual([(x["time"], x["plate"], x["note"]) for x in got],
                             [(5.0, "?", ""), (20.0, "ABC123", "night"), (3600.0, "XY99", "")])
            with self.assertRaisesRegex(ValueError, "line 2"):
                S.load_labels(write_labels(Path(d) / "bad.csv", ["soon,ABC123,"]))
            with self.assertRaisesRegex(ValueError, "time and plate"):
                S.load_labels(write_labels(Path(d) / "nohead.csv", ["1,ABC"], header="when,what"))
            bom = Path(d) / "bom.csv"
            bom.write_text("﻿time,plate\n3,AAA111\n", encoding="utf-8")  # saved from Excel
            self.assertEqual(S.load_labels(bom)[0]["plate"], "AAA111")


class Matching(unittest.TestCase):
    def test_outcomes(self):
        labels = [{"time": 10, "plate": "AAA111", "note": "day"}, {"time": 20, "plate": "BBB222", "note": "day"},
                  {"time": 30, "plate": "CCC333", "note": "night"}, {"time": 40, "plate": "DDD444", "note": "night"},
                  {"time": 50, "plate": "?", "note": ""}]
        events = [ev("AAA111", 8, 11), ev("BBB228", 19, 22), ev("CCC33", 29, 31, unread=True),
                  ev("ZZZ999", 60, 62), ev("QQQ000", 49, 51)]
        rows, extras = S.match(labels, events, window=3)
        self.assertEqual([r["result"] for r in rows], ["correct", "wrong", "unreadable", "missed", "not scored"])
        self.assertEqual([e["plate"] for e in extras], ["ZZZ999"], "a read next to a '?' label isn't an extra")
        s = S.summarize(rows, extras)
        self.assertEqual((s["scored"], s["correct"], s["wrong"], s["unreadable"], s["missed"], s["extra"]), (4, 1, 1, 1, 1, 1))
        self.assertEqual((s["correct_pct"], s["logged_right_pct"]), (25.0, 33.3))

    def test_window_and_one_to_one(self):
        labels = [{"time": 10, "plate": "AAA111", "note": ""}, {"time": 12, "plate": "AAA111", "note": ""}]
        # one logged event for two labelled passes: only one can be correct, the other is missed
        rows, extras = S.match(labels, [ev("AAA111", 9, 13)], window=3)
        self.assertEqual(sorted(r["result"] for r in rows), ["correct", "missed"])
        rows, _ = S.match([{"time": 20, "plate": "AAA111", "note": ""}], [ev("AAA111", 9, 13)], window=3)
        self.assertEqual(rows[0]["result"], "missed", "7 s away is outside a 3 s window")
        rows, _ = S.match([{"time": 20, "plate": "AAA111", "note": ""}], [ev("AAA111", 9, 13)], window=8)
        self.assertEqual(rows[0]["result"], "correct")

    def test_same_plate_preferred_over_closer_wrong(self):
        labels = [{"time": 10, "plate": "AAA111", "note": ""}]
        rows, extras = S.match(labels, [ev("AAA117", 10, 10), ev("AAA111", 11.5, 12)], window=3)
        self.assertEqual(rows[0]["result"], "correct")
        self.assertEqual([e["plate"] for e in extras], ["AAA117"])

    def test_char_errors(self):
        self.assertEqual(S.char_errors("YEC162", "YEC652"), 2)
        self.assertEqual(S.char_errors("YEC152", "YEC652"), 1)
        self.assertEqual(S.char_errors("ABC", "ABCD"), 1)

    def test_report_files(self):
        labels = [{"time": 10, "plate": "AAA111", "note": "day"}, {"time": 20, "plate": "BBB222", "note": "night"}]
        rows, extras = S.match(labels, [ev("AAA111", 9, 11), ev("BBB228", 19, 21), ev("XYZ1", 70, 71)], 3)
        with tempfile.TemporaryDirectory() as d:
            text = S.write_report(d, "clip.mp4", "clip.labels.csv", rows, extras, S.summarize(rows, extras),
                                  {"fps": 25, "step": 8, "seconds": 80, "frames": 2000}, {})
            self.assertIn("Correct plate logged:        1  (50.0%)", text)
            self.assertIn("Wrong reads: BBB228 for BBB222 at 0:20.0", text)
            with open(Path(d) / "results.csv", encoding="utf-8-sig") as f:
                got = list(csv.reader(f))
            self.assertEqual(got[0][:4], ["Label time", "Expected plate", "Reader logged", "Result"])
            self.assertEqual([r[3] for r in got[1:]], ["correct", "wrong", "extra (no label)"])
            self.assertEqual(got[2][9], "1")  # characters wrong
            self.assertTrue((Path(d) / got[2][11]).is_file(), "picture of the wrong read saved")
            rep = json.loads((Path(d) / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["by_note"]["night"]["wrong"], 1)


@unittest.skipUnless((ROOT / "vendor").is_dir() and shutil.which("ffmpeg"), "needs the models and ffmpeg")
class EndToEnd(unittest.TestCase):
    def test_score_generated_video(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "day.mp4"
            subprocess.run([sys.executable, "-I", str(ROOT / "tools" / "make_test_video.py"), str(video), "--conditions", "day"],
                           check=True, capture_output=True, timeout=300)
            out = Path(d) / "score"
            r = subprocess.run([sys.executable, "-I", str(ROOT / "lpr_score.py"), str(video), "--out", str(out)],
                               capture_output=True, text=True, timeout=600)
            self.assertEqual(r.returncode, 0, r.stderr)
            s = json.loads((out / "report.json").read_text(encoding="utf-8"))["summary"]
            self.assertEqual(s["scored"], 5)
            # 4 of 5 sample plates read correctly in daylight; YEC652 is the known model misread
            self.assertGreaterEqual(s["correct"], 4, r.stdout)
            self.assertIn("Accuracy check: day.mp4", r.stdout)


if __name__ == "__main__":
    unittest.main()
