"""lpr_events: envelope per kind, with and without an NX camera id (PLATFORM_INTEGRATION.md Phase 1)."""
import json
import unittest
import uuid
from datetime import datetime, timezone

import lpr_events as E

CAM = "3f2c8a5e-1b7d-4e0a-9c55-0a1b2c3d4e5f"
FIRST = int(datetime(2026, 11, 24, 6, 3, 9, tzinfo=timezone.utc).timestamp() * 1000)
LAST = FIRST + 3500


def tracker_event(plate="ABC1234", **kw):
    return {"time": 10.0, "first_seen": 6.0, "last_seen": 9.5, "plate": plate, "ocr_conf": 0.9712, "track": 17,
            "votes": 5, "reads": 6, "box": [1, 2, 3, 4], "crop": "data:image/jpeg;base64,AAAA", **kw}


def config(**kw):
    return E.clean_config({"camera_id": CAM, "camera_name": "Gate 1 camera", "site": "HQ", **kw})


def build(ev=None, cfg=None, linked=True, **kw):
    return E.build_plate_event(ev or tracker_event(), cfg or config(), first_seen_ms=FIRST, last_seen_ms=LAST,
                               linked=linked, **kw)


def actions(env, kind):
    return [a for a in env["requested_actions"] if a["type"] == kind]


class Envelope(unittest.TestCase):
    def test_required_fields_and_types(self):
        env = build(source="camera", thumbnail_url="/captures/2026-11-24/x.jpg", emitted_at_ms=FIRST + 4500)
        self.assertEqual(env["schema_version"], "1.1.0")
        self.assertEqual(env["source_module"], "lpr")
        uuid.UUID(env["event_id"])
        self.assertIsNone(env["correlation_id"])
        self.assertEqual(env["timestamp"], "2026-11-24T06:03:09Z")      # first sighting, ISO UTC with Z
        self.assertEqual(env["emitted_at"], "2026-11-24T06:03:13Z")
        self.assertEqual(env["camera"], {"id": CAM, "name": "Gate 1 camera"})
        self.assertEqual(env["source_ref"], {"track_id": 17})
        self.assertEqual(env["media"]["thumbnail_url"], "/captures/2026-11-24/x.jpg")
        self.assertIsNone(env["media"]["clip_url"])
        ctx = env["context"]
        self.assertEqual((ctx["track_id"], ctx["votes"], ctx["reads"], ctx["site"], ctx["source"]), (17, 5, 6, "HQ", "camera"))
        self.assertEqual(ctx["detected_time"], datetime.fromtimestamp(FIRST / 1000).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertNotIn("crop", json.dumps(env))  # no base64 picture inside the event
        json.dumps(env)  # plain JSON

    def test_event_id_kept_when_given(self):
        eid = str(uuid.uuid4())
        self.assertEqual(build(event_id=eid)["event_id"], eid)


class Kinds(unittest.TestCase):
    def test_plate_read_defaults_no_actions(self):
        env = build()
        self.assertEqual((env["reason_code"], env["severity"], env["decision"]), ("plate_read", "low", None))
        self.assertEqual(env["subject"], {"plate": "ABC1234", "confidence": 0.971})
        self.assertEqual(env["requested_actions"], [])  # volume: nothing by default

    def test_watchlist_hit_voice_and_bookmark(self):
        env = build(cfg=config(watchlist="abc-1234\nZZZ999"))
        self.assertEqual((env["reason_code"], env["severity"], env["decision"]), ("plate_watchlist_hit", "high", "violation"))
        (voice,) = actions(env, "voice_alert")
        self.assertEqual(voice["text"], "Watchlist vehicle. A B C 1 2 3 4, Gate 1 camera.")
        self.assertEqual((voice["tone"], voice["max_age_sec"]), ("watchlist", 120))
        (bm,) = actions(env, "nx_bookmark")
        self.assertEqual(bm["camera_id"], CAM)
        self.assertEqual(bm["caption"], "Plate ABC1234")
        self.assertEqual(bm["tags"], ["lpr", "plate_watchlist_hit"])
        self.assertIn("Watchlist plate ABC1234 at Gate 1 camera", bm["description"])
        self.assertEqual(actions(env, "escalate"), [])  # email off unless set

    def test_unreadable_bookmark_no_plate(self):
        env = build(ev=tracker_event(plate="AB12", unread=True, votes=0))
        self.assertEqual((env["reason_code"], env["severity"], env["decision"]), ("plate_unreadable", "low", None))
        self.assertIsNone(env["subject"]["plate"])
        self.assertEqual(env["context"]["best_guess"], "AB12")
        self.assertEqual(actions(env, "voice_alert"), [])
        (bm,) = actions(env, "nx_bookmark")
        self.assertEqual(bm["caption"], "Plate unreadable")

    def test_unreadable_never_a_watchlist_hit(self):
        env = build(ev=tracker_event(unread=True), cfg=config(watchlist=["ABC1234"]))
        self.assertEqual(env["reason_code"], "plate_unreadable")


class CameraLink(unittest.TestCase):
    def test_no_camera_id_no_bookmark_but_event_sent(self):
        for reason_cfg in (config(camera_id="", watchlist=["ABC1234"]), config(camera_id="not-a-uuid", watchlist=["ABC1234"])):
            env = build(cfg=reason_cfg)
            self.assertIsNone(env["camera"]["id"])
            self.assertEqual(actions(env, "nx_bookmark"), [])
            self.assertEqual(len(actions(env, "voice_alert")), 1)  # still announced

    def test_unlinked_source_ignores_configured_id(self):
        env = build(cfg=config(watchlist=["ABC1234"]), linked=False, camera_name="Drive-by demo")
        self.assertIsNone(env["camera"]["id"])
        self.assertEqual(env["camera"]["name"], "Drive-by demo")
        self.assertEqual(actions(env, "nx_bookmark"), [])

    def test_camera_label_is_spoken_when_linked(self):
        env = build(cfg=config(watchlist=["ABC1234"], camera_label="Gate 1"))
        self.assertTrue(actions(env, "voice_alert")[0]["text"].endswith(", Gate 1."))
        self.assertEqual(env["camera"]["name"], "Gate 1 camera")

    def test_uuid_normalized(self):
        self.assertEqual(config(camera_id=CAM.upper())["camera_id"], CAM)


class Timing(unittest.TestCase):
    def test_bookmark_window_covers_sighting_with_lead(self):
        env = build(cfg=config(watchlist=["ABC1234"]))
        (bm,) = actions(env, "nx_bookmark")
        self.assertEqual(bm["start_ms"], FIRST - 2000)
        self.assertEqual(bm["duration_ms"], 8000)  # 3.5 s + 2 + 2 = 7.5 s -> minimum 8 s
        self.assertEqual((env["media"]["position_ms"], env["media"]["duration_ms"]), (FIRST - 2000, 8000))

    def test_long_sighting_and_cap(self):
        self.assertEqual(E.bookmark_window(0, 30000), (-2000, 34000))
        self.assertEqual(E.bookmark_window(0, 10 ** 7)[1], E.BOOKMARK_MAX_MS)

    def test_wall_times_from_tracker_clock(self):
        # event fired at tracker t=10 (now); car first seen at 6, last at 9.5
        self.assertEqual(E.wall_times(tracker_event(), 1_000_000), (996_000, 999_500))


class Actions(unittest.TestCase):
    def test_sound_modes_and_mute(self):
        cfg = config(watchlist=["ABC1234"], actions={"plate_watchlist_hit": {"sound": "tone"}})
        (voice,) = actions(build(cfg=cfg), "voice_alert")
        self.assertEqual(voice["text"], "")
        self.assertEqual(actions(build(cfg=config(watchlist=["ABC1234"], muted=True)), "voice_alert"), [])

    def test_plate_read_bookmark_when_enabled(self):
        cfg = config(actions={"plate_read": {"bookmark": True, "sound": "voice"}})
        env = build(cfg=cfg)
        self.assertEqual(len(actions(env, "nx_bookmark")), 1)
        self.assertEqual(actions(env, "voice_alert")[0]["text"], "Vehicle. A B C 1 2 3 4, Gate 1 camera.")

    def test_escalation(self):
        cfg = config(watchlist=["ABC1234"], email_group_minutes=10, actions={"plate_watchlist_hit": {
            "escalate": {"enabled": True, "recipients": ["guard@example.com", "bad", "GUARD@example.com"]}}})
        (esc,) = actions(build(cfg=cfg), "escalate")
        self.assertEqual(esc["recipients"], ["guard@example.com"])
        self.assertEqual(esc["caption"], E.NX_ESCALATION_CAPTION)
        self.assertTrue(esc["automatic"])
        self.assertEqual(esc["group"]["window_sec"], 600)
        self.assertTrue(esc["group"]["urgent"])
        self.assertEqual(esc["group"]["key"], CAM)

    def test_escalation_needs_recipients(self):
        cfg = config(watchlist=["ABC1234"], actions={"plate_watchlist_hit": {"escalate": {"enabled": True, "recipients": []}}})
        self.assertEqual(actions(build(cfg=cfg), "escalate"), [])


class Cleaning(unittest.TestCase):
    def test_config_defaults_from_garbage(self):
        for bad in (None, [], "x", {"actions": "x", "watchlist": 5, "email_group_minutes": True, "captures_keep_days": -4}):
            c = E.clean_config(bad)
            self.assertIsNone(c["camera_id"])
            self.assertEqual(c["watchlist"], [])
            self.assertEqual(c["actions"]["plate_watchlist_hit"]["sound"], "voice")
            self.assertEqual(c["email_group_minutes"], 15)
            self.assertGreaterEqual(c["captures_keep_days"], 1)

    def test_watchlist_cleaning(self):
        self.assertEqual(E.clean_watchlist("nic 4391\nABC-1234, abc1234;  \nX\nTOOLONGPLATE123"), ["NIC4391", "ABC1234"])
        self.assertEqual(E.clean_watchlist(["aa1", 5, None]), ["AA1"])

    def test_text_cleaning(self):
        c = config(camera_name="Gate\x00 1​\n" + "x" * 100)
        self.assertNotIn("\x00", c["camera_name"])
        self.assertLessEqual(len(c["camera_name"]), 60)
        self.assertEqual(E.spoken_plate("ab-12"), "A B 1 2")


if __name__ == "__main__":
    unittest.main()
