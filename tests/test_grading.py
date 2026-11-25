"""Clarity grades (PlateTracker, 2026-11-25): every vehicle is logged as confirmed / likely / check,
the choice is made from all reads, and the grade reaches the envelope and the history."""
import unittest

import numpy as np

from lpr_demo import ALPHABET, PlateTracker
from lpr_events import build_plate_event, clean_config


def probs_for(text, p=0.99):
    out = np.full((9, 37), (1 - p) / 36)
    for i in range(9):
        ch = text[i] if i < len(text) else None
        out[i, 36 if ch is None else ALPHABET.index(ch)] = p
    return out


def read(text, conf, x=100):
    return {"box": [x, 100, x + 80, 130], "det_score": 0.9, "text": text, "ocr_conf": conf,
            "probs": probs_for(text, 0.999 if conf >= 0.95 else 0.7)}


def run(seq, **kw):
    """seq: list of (text, conf) one read per frame, 0.5 s apart; then the car leaves."""
    tr, ev = PlateTracker(report_unread=True, **kw), []
    for i, (text, conf) in enumerate(seq):
        ev += tr.update([read(text, conf, 100 + i)], i * 0.5)
    return ev + tr.update([], 99)


class Grades(unittest.TestCase):
    def test_confirmed_when_clear_reads_agree(self):
        (e,) = run([("ABC123", 0.99), ("ABC123", 0.98), ("ABC123", 0.6)])
        self.assertEqual((e["grade"], e["plate"]), ("confirmed", "ABC123"))
        self.assertNotIn("unread", e)

    def test_conflicting_clear_reads_are_likely_not_confirmed(self):
        # drive_test.mp4: NIE5787 98% and NIE3787 99% -> never "confirmed"
        (e,) = run([("NIE5787", 0.98), ("NIE5787", 0.93), ("NIE3787", 0.99), ("MAE8787", 0.90), ("NIE6287", 0.7)])
        self.assertEqual(e["grade"], "likely")
        self.assertEqual(e["plate"], "NIE5787", "vote over all good reads, not the single most confident frame")
        self.assertEqual([a["plate"] for a in e["alternatives"]], ["NIE3787", "MAE8787"])
        self.assertEqual(e["clear_reads"], 2)

    def test_single_clear_read_is_likely(self):
        (e,) = run([("XYZ789", 0.97), ("XYZ789", 0.6), ("XY2789", 0.5)])
        self.assertEqual((e["grade"], e["plate"]), ("likely", "XYZ789"))

    def test_good_majority_without_clear_read_is_likely(self):
        (e,) = run([("KLM456", 0.9), ("KLM456", 0.88), ("KLM456", 0.91), ("KLN456", 0.86)])
        self.assertEqual((e["grade"], e["plate"]), ("likely", "KLM456"))

    def test_weak_agreement_needs_a_check(self):
        (e,) = run([("KLC4391", 0.9), ("KLC4391", 0.88), ("KUC4391", 0.87), ("MLC4391", 0.86), ("A", 0.3)])
        self.assertEqual(e["grade"], "check")
        self.assertTrue(e["unread"])
        self.assertEqual(e["plate"], "KLC4391", "best guess = vote winner")
        self.assertIn("KUC4391", [a["plate"] for a in e["alternatives"]])

    def test_nothing_good_needs_a_check_with_combined_guess(self):
        (e,) = run([("Q1", 0.3), ("Q2", 0.4), ("Q3", 0.2)])
        self.assertEqual(e["grade"], "check")
        self.assertEqual(e["alternatives"], [])

    def test_single_green_frame_is_logged(self):
        (e,) = run([("ABC123", 0.99)])  # user request 2026-11-25: every green box is logged
        self.assertEqual((e["grade"], e["plate"]), ("likely", "ABC123"))
        self.assertEqual(run([("ABC123", 0.90)]), [], "a single frame that wasn't green is still not logged")

    def test_green_reading_wins_over_vote(self):
        # many good-but-not-green reads say AAA111, one green read says AAA117: the green one is logged
        (e,) = run([("AAA111", 0.9), ("AAA111", 0.91), ("AAA111", 0.92), ("AAA117", 0.97)])
        self.assertEqual((e["grade"], e["plate"]), ("likely", "AAA117"))
        self.assertEqual(e["alternatives"][0]["plate"], "AAA111")

    def test_disagreeing_green_reads_listed_first(self):
        (e,) = run([("NIE5787", 0.98), ("NIE3787", 0.99), ("MAE8787", 0.92), ("MAE8787", 0.91)])
        self.assertEqual(e["grade"], "likely")
        self.assertEqual(e["alternatives"][0], {"plate": "NIE3787" if e["plate"] == "NIE5787" else "NIE5787",
                                                "score": 0.99 if e["plate"] == "NIE5787" else 0.98, "reads": 1, "clear": 1})

    def test_fragment_defers_to_open_track_with_same_plate(self):
        # one green frame of a car sliding in (far left), then the main track confirms the plate:
        # the log must say "confirmed", not the fragment's "likely"
        tr, ev = PlateTracker(report_unread=True, ttl=60), []
        frag = {**read("ABC123", 0.99, 0), "box": [0, 300, 60, 320]}
        ev += tr.update([frag, read("ABC123", 0.99, 500)], 0.0)
        for i in range(1, 4):
            ev += tr.update([read("ABC123", 0.99, 500 + i)], i * 0.5)  # fragment unseen > max_age -> finalized
        ev += tr.update([], 99)
        self.assertEqual([e["grade"] for e in ev], ["confirmed"])

    def test_without_report_unread_only_confirmed(self):
        tr, ev = PlateTracker(), []
        for i, (t, c) in enumerate([("NIE5787", 0.98), ("NIE3787", 0.99)]):
            ev += tr.update([read(t, c, 100 + i)], i * 0.5)
        self.assertEqual(ev + tr.update([], 99), [])

    def test_early_decision_only_when_confirmed(self):
        # 6 clear reads that disagree 3:3: no early log at max_reads; graded when the car leaves
        tr, ev = PlateTracker(report_unread=True), []
        seq = [("AAA111", 0.99), ("AAA117", 0.99)] * 3
        for i, (t, c) in enumerate(seq):
            ev += tr.update([read(t, c, 100 + i)], i * 0.5)
        self.assertEqual(ev, [], "still collecting")
        ev += tr.update([], 99)
        self.assertEqual(ev[0]["grade"], "likely")

    def test_likely_repeat_within_ttl_not_logged_twice(self):
        tr, ev = PlateTracker(report_unread=True, ttl=60), []
        for start in (0, 10):
            for i in range(3):
                ev += tr.update([read("XYZ789" if i == 0 else "XY", 0.97 if i == 0 else 0.4, 100 + i)], start + i * 0.5)
            ev += tr.update([], start + 5)
        self.assertEqual([e["grade"] for e in ev], ["likely"])


class Envelope(unittest.TestCase):
    def env(self, ev, **cfg):
        return build_plate_event(ev, clean_config({"camera_id": "3f2c8a5e-1b7d-4e0a-9c55-0a1b2c3d4e5f", **cfg}),
                                 first_seen_ms=1.8e12, last_seen_ms=1.8e12 + 3000, linked=True, source="camera")

    def test_grade_and_alternatives_in_context(self):
        e = self.env({"plate": "NIE5787", "ocr_conf": 0.95, "grade": "likely", "clear_reads": 2, "track": 1,
                      "alternatives": [{"plate": "NIE3787", "score": 0.99}]})
        self.assertEqual(e["reason_code"], "plate_read")
        self.assertEqual((e["context"]["grade"], e["context"]["clear_reads"]), ("likely", 2))
        self.assertEqual(e["context"]["alternatives"], [{"plate": "NIE3787", "score": 0.99, "clear": 0}])
        self.assertIn("likely, not confirmed", e["context"]["description"])

    def test_likely_watchlist_is_a_possible_match(self):
        e = self.env({"plate": "NIE5787", "ocr_conf": 0.95, "grade": "likely", "track": 1}, watchlist=["NIE5787"])
        self.assertEqual((e["reason_code"], e["severity"]), ("plate_watchlist_hit", "medium"))
        voice = [a for a in e["requested_actions"] if a["type"] == "voice_alert"][0]
        self.assertTrue(voice["text"].startswith("Possible watchlist vehicle. N I E 5 7 8 7"))
        bm = [a for a in e["requested_actions"] if a["type"] == "nx_bookmark"][0]
        self.assertEqual(bm["caption"], "Plate NIE5787?")
        c = self.env({"plate": "NIE5787", "ocr_conf": 0.99, "grade": "confirmed", "track": 1}, watchlist=["NIE5787"])
        self.assertEqual((c["severity"], c["context"]["grade"]), ("high", "confirmed"))

    def test_old_events_get_a_grade(self):
        self.assertEqual(self.env({"plate": "ABC123", "ocr_conf": 0.99, "track": 1})["context"]["grade"], "confirmed")
        self.assertEqual(self.env({"plate": "ABC", "ocr_conf": 0.4, "track": 1, "unread": True})["context"]["grade"], "check")


if __name__ == "__main__":
    unittest.main()
