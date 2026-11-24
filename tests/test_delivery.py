"""lpr_delivery against the local stand-in for post_processing.events (tools/standin_pp.py): a real
Postgres 16 in a temp folder on a free port, with the stand-in schema and an insert-only `lpr` login.
Mirrors Zone Director's tests/test_alerts_pg.py event tests. Skipped without pgserver/psycopg."""
import json
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

try:
    import pgserver  # noqa: F401
    import psycopg
    HAVE_PG = True
except ImportError:
    HAVE_PG = False

import lpr_delivery as D
from lpr_events import build_plate_event, clean_config

CAM = "3f2c8a5e-1b7d-4e0a-9c55-0a1b2c3d4e5f"
T0 = int(datetime(2026, 11, 24, 6, 3, 9, tzinfo=timezone.utc).timestamp() * 1000)


def envelope(plate="ABC123", source="camera", watch=True, **over):
    cfg = clean_config({"camera_id": CAM, "camera_name": "Gate 1", "watchlist": [plate] if watch else []})
    ev = {"time": 5.0, "first_seen": 2.0, "last_seen": 4.0, "plate": plate, "ocr_conf": 0.99, "track": 3,
          "votes": 4, "reads": 4}
    env = build_plate_event(ev, cfg, first_seen_ms=T0, last_seen_ms=T0 + 2000, linked=True, source=source)
    env.update(over)
    return env


@unittest.skipUnless(HAVE_PG, "pgserver / psycopg not installed (requirements-dev.txt)")
class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tools.standin_pp import Cluster, free_port
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cluster = Cluster(Path(cls.tmp.name) / "db", free_port()).start()
        cls.admin = cls.cluster.admin_dsn
        cls.lpr = cls.cluster.lpr_dsn

    @classmethod
    def tearDownClass(cls):
        cls.cluster.stop()
        cls.tmp.cleanup()

    def setUp(self):
        with psycopg.connect(self.admin, autocommit=True) as c:
            c.execute("TRUNCATE post_processing.events")
        self.outbox = D.Outbox(Path(self.tmp.name) / f"outbox-{uuid.uuid4().hex}.sqlite3")
        self.logs = []
        self.dv = D.Delivery(self.lpr, self.outbox, log=self.logs.append)

    def rows(self):
        with psycopg.connect(self.admin) as c:
            return c.execute("SELECT event_id::text, source_module, reason_code, severity, status, envelope "
                             "FROM post_processing.events ORDER BY received_at").fetchall()


class OutboxPrune(unittest.TestCase):
    """Needs no database: delivered rows older than 30 days go, unsent rows never do."""

    def test_prune_sent_older_than_30_days(self):
        with tempfile.TemporaryDirectory() as d:
            ob = D.Outbox(Path(d) / "o.sqlite3")
            now = time.time()
            ages = {"old_sent": 31, "recent_sent": 29, "old_unsent": 90}
            envs = {k: envelope(plate=f"P{i}A") for i, k in enumerate(ages)}
            for k, e in envs.items():
                ob.add(e)
            with ob._db() as db:
                for k in ("old_sent", "recent_sent"):
                    db.execute("UPDATE events SET event_sent_at = ? WHERE event_id = ?", (now - ages[k] * 86400, envs[k]["event_id"]))
                db.execute("UPDATE events SET created_at = ? WHERE event_id = ?", (now - 90 * 86400, envs["old_unsent"]["event_id"]))
            self.assertEqual(ob.prune_sent(now=now), 1)
            self.assertIsNone(ob.row(envs["old_sent"]["event_id"]))
            self.assertIsNotNone(ob.row(envs["recent_sent"]["event_id"]))
            self.assertIsNotNone(ob.row(envs["old_unsent"]["event_id"]), "unsent rows are never pruned")
            self.assertEqual(ob.waiting(), 1)
            self.assertEqual(ob.prune_sent(now=now), 0)

    def test_thread_prunes_at_start(self):
        with tempfile.TemporaryDirectory() as d:
            ob = D.Outbox(Path(d) / "o.sqlite3")
            e = envelope()
            ob.add(e)
            with ob._db() as db:
                db.execute("UPDATE events SET event_sent_at = ?", (time.time() - 40 * 86400,))
            logs = []
            dv = D.Delivery("postgresql://lpr:x@127.0.0.1:9/x", ob, log=logs.append,
                            connect=lambda: (_ for _ in ()).throw(OSError("no database in this test")))
            dv.start()
            deadline = time.monotonic() + 5
            while ob.row(e["event_id"]) is not None and time.monotonic() < deadline:
                time.sleep(0.05)
            dv.stop(flush=False)
            self.assertIsNone(ob.row(e["event_id"]))
            self.assertTrue(any("removed 1 delivered" in m for m in logs))


class StandIn(Base):
    """The stand-in behaves like the real table as ZD's tests describe it."""

    def test_lpr_login_is_insert_only_and_own_module_only(self):
        with psycopg.connect(self.lpr, autocommit=True) as c:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT * FROM post_processing.events")
        with psycopg.connect(self.lpr, autocommit=True) as c:
            with self.assertRaises(psycopg.errors.RaiseException):
                D.insert_event(c, envelope(source_module="zone-director"))
        with psycopg.connect(self.lpr, autocommit=True) as c:
            env = envelope()
            # summary columns that contradict the envelope are replaced from it
            c.execute(D.INSERT_SQL, (env["event_id"], "0", "lpr", "lie", "critical", "2000-01-01T00:00:00Z",
                                     psycopg.types.json.Json(env)))
        (row,) = self.rows()
        self.assertEqual(row[1:5], ("lpr", "plate_watchlist_hit", "high", "pending"))


class Writer(Base):
    def test_startup_privilege_check(self):
        self.assertTrue(self.dv.events_writable())
        with psycopg.connect(self.admin, autocommit=True) as c:
            c.execute("REVOKE USAGE ON SCHEMA post_processing FROM lpr")
        try:
            self.assertFalse(self.dv.events_writable(), "no USAGE: not writable, and no exception")
        finally:
            with psycopg.connect(self.admin, autocommit=True) as c:
                c.execute("GRANT USAGE ON SCHEMA post_processing TO lpr")
        with psycopg.connect(self.admin, autocommit=True) as c:
            c.execute("REVOKE INSERT ON post_processing.events FROM lpr")
        try:
            self.assertFalse(self.dv.events_writable(), "no INSERT")
        finally:
            with psycopg.connect(self.admin, autocommit=True) as c:
                c.execute("GRANT INSERT ON post_processing.events TO lpr")
        from tools.standin_pp import free_port
        dead = D.Delivery(self.lpr.replace(f":{self.cluster.port}/", f":{free_port()}/"), self.outbox, log=self.logs.append)
        started = time.monotonic()
        self.assertFalse(dead.events_writable())
        self.assertLess(time.monotonic() - started, D.CONNECT_TIMEOUT_SEC + 2)

    def test_deliver_marks_sent_and_never_twice(self):
        env = envelope()
        self.assertTrue(self.dv.submit(env))
        self.assertEqual(self.outbox.waiting(), 1)
        self.assertEqual(self.dv.deliver_pending(), (1, 0))
        (row,) = self.rows()
        self.assertEqual(row[0], env["event_id"])
        self.assertEqual(row[1:5], ("lpr", "plate_watchlist_hit", "high", "pending"))
        self.assertEqual(row[5], env)
        self.assertIsNotNone(self.outbox.row(env["event_id"])["event_sent_at"])
        self.assertEqual(self.dv.deliver_pending(), (0, 0), "nothing sent twice")

    def test_resend_of_delivered_event_is_harmless(self):
        env = envelope()
        self.dv.submit(env)
        self.dv.deliver_pending()
        with self.outbox._db() as db:  # e.g. crash after the commit, before the local sent flag
            db.execute("UPDATE events SET event_sent_at = NULL")
        self.assertEqual(self.dv.deliver_pending(), (1, 0), "ON CONFLICT DO NOTHING, without SELECT")
        self.assertEqual(len(self.rows()), 1)

    def test_database_down_then_back(self):
        from tools.standin_pp import free_port
        good = self.dv.dsn
        self.dv.dsn = good.replace(f":{self.cluster.port}/", f":{free_port()}/")
        env = envelope()
        self.dv.submit(env)
        self.assertEqual(self.dv.deliver_pending(), (0, 1), "unreachable: the event waits")
        self.assertRegex(self.dv.last_error, r"^(OperationalError|ConnectionTimeout):")  # both are psycopg.OperationalError
        self.dv.dsn = good
        self.assertEqual(self.dv.deliver_pending(), (1, 0), "back: delivered on the next round")

    def test_locked_table_fails_fast_then_delivers(self):
        locked, release = threading.Event(), threading.Event()

        def hold_lock():
            with psycopg.connect(self.admin) as c, c.transaction():
                c.execute("LOCK TABLE post_processing.events IN ACCESS EXCLUSIVE MODE")
                locked.set()
                release.wait(20)
        t = threading.Thread(target=hold_lock)
        t.start()
        locked.wait(5)
        try:
            self.dv.submit(envelope())
            started = time.monotonic()
            self.assertEqual(self.dv.deliver_pending(), (0, 1))
            took = time.monotonic() - started
        finally:
            release.set()
            t.join()
        self.assertLess(took, 5, f"took {took:.1f} s")
        self.assertIn("LockNotAvailable", self.dv.last_error)
        (eid, _), = self.outbox.unsent()
        self.assertEqual(self.outbox.row(eid)["event_attempts"], 1)
        self.assertEqual(self.dv.deliver_pending(), (1, 0), "delivered once the lock is gone")

    def test_bad_event_does_not_block_others(self):
        bad = envelope(source_module="zone-director")   # refused by the database
        invalid = envelope(reason_code="")              # refused by validate() (TODO: real validator)
        good = envelope(plate="XYZ789")
        for e in (bad, invalid, good):
            self.dv.submit(e)
        self.assertEqual(self.dv.deliver_pending(), (1, 2))
        self.assertEqual([r[0] for r in self.rows()], [good["event_id"]])
        self.assertIn("RaiseException", self.outbox.row(bad["event_id"])["event_last_error"])
        self.assertIn("missing reason_code", self.outbox.row(invalid["event_id"])["event_last_error"])

    def test_round_stops_after_three_failures_in_a_row(self):
        for i in range(5):
            self.dv.submit(envelope(plate=f"BAD{i}", source_module="zone-director"))
        self.dv.submit(envelope(plate="GOOD1"))
        self.assertEqual(self.dv.deliver_pending(), (0, 6), "stopped after 3; the good one waits for a later round")
        self.assertEqual(self.dv.deliver_pending(), (1, 5), "bad ones now have more attempts, so the good one goes first")

    def test_only_listed_sources(self):
        self.assertFalse(self.dv.submit(envelope(source="sim")))
        self.assertFalse(self.dv.submit(envelope(source=None)))
        self.assertEqual(self.outbox.waiting(), 0)
        demo = D.Delivery(self.lpr, self.outbox, sources={"camera", "sim"})
        self.assertTrue(demo.submit(envelope(source="sim")))

    def test_settings_from_env(self):
        self.assertEqual(D.settings_from_env({})[0], False)
        self.assertEqual(D.settings_from_env({"LPR_EMIT_EVENTS": "1"})[0], False, "needs a DSN too")
        on, dsn, src = D.settings_from_env({"LPR_EMIT_EVENTS": "yes", "LPR_DATABASE_URL": " x ", "LPR_EMIT_SOURCES": "camera, sim"})
        self.assertEqual((on, dsn, src), (True, "x", frozenset({"camera", "sim"})))


class Thread(Base):
    def test_background_thread_delivers_on_submit_and_submit_never_waits(self):
        dv = D.Delivery(self.lpr, self.outbox, interval=30, log=self.logs.append).start()
        try:
            env = envelope()
            started = time.monotonic()
            dv.submit(env)
            self.assertLess(time.monotonic() - started, 0.5, "submit only writes the local outbox")
            deadline = time.monotonic() + 10
            while not self.rows() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(self.rows()), 1, "woken by submit, not the 30 s round")
            self.assertTrue(dv.status()["writable"])
            self.assertTrue(any("writable" in m for m in self.logs))
        finally:
            dv.stop(flush=False)

    def test_resend_round_delivers_waiting_events_without_a_new_submit(self):
        from tools.standin_pp import free_port
        dv = D.Delivery(self.lpr.replace(f":{self.cluster.port}/", f":{free_port()}/"), self.outbox, interval=1,
                        log=self.logs.append)
        dv.submit(envelope())
        dv.start()
        try:
            deadline = time.monotonic() + 20
            # Unreachable: the round fails at connect (no per-event attempt counted, as in ZD/SI).
            while "can't reach" not in " ".join(self.logs) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(self.rows(), [])
            self.assertEqual(self.outbox.waiting(), 1)
            dv.dsn = self.lpr  # the database comes back; nobody submits anything new
            while not self.rows() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(len(self.rows()), 1, "the timed resend round delivered it")
            deadline = time.monotonic() + 5
            while dv.status()["writable"] is not True and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(dv.status()["writable"], "status re-checked once it works again")
        finally:
            dv.stop(flush=False)

    def test_stop_flushes(self):
        dv = D.Delivery(self.lpr, self.outbox, interval=30, log=self.logs.append)
        dv.submit(envelope())  # not started: only stop()'s last round can deliver it
        self.assertEqual(dv.stop(flush=True), (1, 0))

    def test_dead_database_never_stalls_submit(self):
        from tools.standin_pp import free_port
        dv = D.Delivery(self.lpr.replace(f":{self.cluster.port}/", f":{free_port()}/"), self.outbox, interval=30,
                        log=self.logs.append).start()
        try:
            started = time.monotonic()
            for i in range(20):
                dv.submit(envelope(plate=f"CAR{i}"))
            self.assertLess(time.monotonic() - started, 2)
            time.sleep(1)
            st = dv.status()
            self.assertEqual(st["waiting"], 20)
            self.assertFalse(st["writable"])
        finally:
            dv.stop(flush=False)


@unittest.skipUnless(HAVE_PG and (Path(__file__).resolve().parent.parent / "vendor").is_dir(), "needs pgserver and models")
class WebEndToEnd(Base):
    def test_web_frames_to_post_processing(self):
        import cv2
        import lpr_store
        import lpr_web
        from eval_real import labelled_samples
        old = (lpr_web.STORE, lpr_web.CONFIG_FILE, lpr_web.CONFIG, lpr_web.DELIVERY)
        store = lpr_store.EventStore(Path(self.tmp.name) / "web")
        lpr_web.STORE, lpr_web.CONFIG_FILE = store, Path(self.tmp.name) / "cfg.json"
        lpr_web.CONFIG = clean_config({"watchlist": ["NIC4391"]})
        lpr_web.DELIVERY = D.Delivery(self.lpr, D.Outbox(store.events / "outbox.sqlite3"), sources={"sim"},
                                      log=self.logs.append).start()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), lpr_web.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            path = next(p for p, pl in labelled_samples().items() if pl == "NIC4391")
            jpg = cv2.imencode(".jpg", cv2.imread(str(path)))[1].tobytes()
            for i in range(4):
                req = urllib.request.Request(f"{base}/api/detect?session=e2e&source=sim&t={i * 0.5}", data=jpg,
                                             headers={"Content-Type": "image/jpeg"}, method="POST")
                urllib.request.urlopen(req, timeout=30).read()
            started = time.monotonic()
            urllib.request.urlopen(urllib.request.Request(f"{base}/api/flush?session=e2e&source=sim&t=9", data=b"",
                                                          method="POST"), timeout=30).read()
            self.assertLess(time.monotonic() - started, 2, "the request didn't wait for delivery")
            deadline = time.monotonic() + 10
            while not self.rows() and time.monotonic() < deadline:
                time.sleep(0.1)
            (row,) = self.rows()
            self.assertEqual(row[2], "plate_watchlist_hit")
            self.assertEqual(row[5]["subject"]["plate"], "NIC4391")
            self.assertEqual(row[5]["context"]["source"], "sim")
            st = json.loads(urllib.request.urlopen(f"{base}/api/delivery", timeout=10).read())
            self.assertEqual((st["enabled"], st["waiting"]), (True, 0))
        finally:
            srv.shutdown()
            srv.server_close()
            lpr_web.DELIVERY.stop(flush=False)
            lpr_web.STORE, lpr_web.CONFIG_FILE, lpr_web.CONFIG, lpr_web.DELIVERY = old


if __name__ == "__main__":
    unittest.main()
