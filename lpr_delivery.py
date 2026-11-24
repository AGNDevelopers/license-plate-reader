"""Delivers plate event envelopes (lpr_events.py) to Post-Processing's post_processing.events
(PLATFORM_INTEGRATION.md Phase 2), copying Zone Director (zone_director/alerts.py `_insert_event`,
`_deliver`, `resend_unsent_events`, `events_writable`; branch origin/local) and Scene Intelligence
(scene_intelligence/incidents.py `_deliver_incident_event`, `_event_resend_loop`):

* Store first. Every event goes into a local outbox (events/outbox.sqlite3) with the same
  bookkeeping columns SI added to its incidents (migration 0002): event_sent_at (the sent flag),
  event_attempts, event_last_error. ZD/SI keep that on their own Postgres row; LPR's own store is
  local files, so a dead database can never lose an event or stall plate reading.
* Insert-only: INSERT ... ON CONFLICT DO NOTHING with no conflict target (that would need SELECT,
  which module logins don't have). A resend of an event that did arrive is harmless.
* Each event in its own transaction, the insert in a savepoint with lock_timeout 2 s and
  statement_timeout 3 s (+ connect_timeout 3 s): a locked or slow table fails fast and the event
  waits. A failure undoes only that savepoint.
* Delivery runs on a background thread, never on the frame loop: woken by each new event, plus a
  resend round every 30 s. A round stops after 3 failures in a row (the table is probably
  unreachable); after a failed round new events wait for the next 30 s round instead of hammering.
* Startup privilege check (events_writable): schema exists + USAGE + table exists + INSERT. Not fatal:
  events wait until it is fixed. Logged at most once per 10 minutes per kind of problem.

Switched on like ZD/SI:  LPR_EMIT_EVENTS=1  and  LPR_DATABASE_URL=postgresql://lpr:<pw>@host:5432/db
LPR_EMIT_SOURCES (default "camera"): which sources are delivered. Demo / webcam / video-file events
have no NX camera and are kept local only unless listed here (e.g. "camera,sim" for a demo).

TODO(phase 2, needs the post-processing repo):
  - validate each envelope with post_processing.schema.validate before sending (validate() below).
  - the real `lpr` login and source_module rule from post-processing migration 0004; until then
    tools/standin_pp.py provides a local stand-in database with the same behaviour.
"""
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LIMITS = "SET LOCAL lock_timeout = '2s'; SET LOCAL statement_timeout = '3s'"
LIMITS_OFF = "SET LOCAL lock_timeout = DEFAULT; SET LOCAL statement_timeout = DEFAULT"
CONNECT_TIMEOUT_SEC = 3
RESEND_INTERVAL_SEC = 30
RESEND_MAX_FAILURES = 3
ROUND_LIMIT = 200
SENT_KEEP_DAYS = 30          # delivered outbox rows are pruned after this (unsent rows never are)
PRUNE_EVERY_SEC = 24 * 3600
LOG_EVERY_SEC = 600
WRITABLE_SQL = (
    # to_regclass raises (rather than returning NULL) for a schema we have no USAGE on.
    "SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'post_processing') "
    "OR NOT has_schema_privilege('post_processing', 'USAGE') "
    "OR to_regclass('post_processing.events') IS NULL THEN false "
    "ELSE has_any_column_privilege('post_processing.events', 'INSERT') END")
INSERT_SQL = (
    "INSERT INTO post_processing.events (event_id, schema_version, source_module, reason_code, severity, "
    "occurred_at, envelope) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING")
REQUIRED = ("schema_version", "event_id", "source_module", "reason_code", "severity", "timestamp")


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def settings_from_env(env=None):
    """(enabled, dsn, sources) from LPR_EMIT_EVENTS / LPR_DATABASE_URL / LPR_EMIT_SOURCES."""
    env = os.environ if env is None else env
    dsn = (env.get("LPR_DATABASE_URL") or "").strip()
    sources = frozenset(s.strip() for s in (env.get("LPR_EMIT_SOURCES") or "camera").split(",") if s.strip())
    return _truthy(env.get("LPR_EMIT_EVENTS")) and bool(dsn), dsn, sources


def validate(envelope):
    """None if the envelope may be sent, else why not.
    TODO(phase 2): call post_processing.schema.validate(envelope) here once the post-processing repo
    is available (ZD/SI tests import it from next to their repo or POST_PROCESSING_PATH). Until then
    only the fields the INSERT itself needs are checked."""
    if not isinstance(envelope, dict):
        return "not a JSON object"
    missing = [k for k in REQUIRED if not envelope.get(k)]
    return f"missing {', '.join(missing)}" if missing else None


def insert_event(conn, envelope):
    """ZD's _insert_event: insert-only, DO NOTHING on a resend."""
    from psycopg.types.json import Json
    conn.execute(INSERT_SQL, (envelope["event_id"], envelope["schema_version"], envelope["source_module"],
                              envelope["reason_code"], envelope["severity"], envelope["timestamp"], Json(envelope)))


def deliver(conn, envelope):
    """One event inside a savepoint with time limits (must run inside a transaction, as ZD's _deliver).
    Returns None when delivered, else the error text; a failure undoes only this savepoint."""
    try:
        with conn.transaction():
            conn.execute(LIMITS)
            insert_event(conn, envelope)
            conn.execute(LIMITS_OFF)
        return None
    except Exception as e:  # noqa: BLE001 - any database error means "wait and retry"
        return f"{type(e).__name__}: {e}"[:500]


class Outbox:
    """Local store of every event to deliver, with its sent flag (SQLite, stdlib). Each call opens
    its own short connection, so the frame thread and the delivery thread never share one."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "event_id TEXT NOT NULL UNIQUE, event TEXT NOT NULL, created_at REAL NOT NULL, "
                       "event_sent_at REAL, event_attempts INTEGER NOT NULL DEFAULT 0, event_last_error TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS events_unsent ON events (event_attempts, id) WHERE event_sent_at IS NULL")

    @contextmanager
    def _db(self):
        """A short connection: commit (or roll back) and always close. sqlite3's own `with` only
        commits, which leaked a handle per call (found by the Windows test cleanup)."""
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, envelope):
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO events (event_id, event, created_at) VALUES (?, ?, ?)",
                       (envelope["event_id"], json.dumps(envelope), time.time()))

    def unsent(self, limit=ROUND_LIMIT):
        """Oldest first, fewest attempts first (one event that keeps failing doesn't block the rest)."""
        with self._db() as db:
            rows = db.execute("SELECT event_id, event FROM events WHERE event_sent_at IS NULL "
                              "ORDER BY event_attempts, id LIMIT ?", (limit,)).fetchall()
        return [(eid, json.loads(ev)) for eid, ev in rows]

    def mark_sent(self, event_id):
        with self._db() as db:
            db.execute("UPDATE events SET event_sent_at = ?, event_last_error = NULL WHERE event_id = ?",
                       (time.time(), event_id))

    def mark_failed(self, event_id, error):
        with self._db() as db:
            db.execute("UPDATE events SET event_attempts = event_attempts + 1, event_last_error = ? WHERE event_id = ?",
                       (error, event_id))

    def prune_sent(self, days=SENT_KEEP_DAYS, now=None):
        """Delete rows delivered more than `days` ago (they're in events/<day>.jsonl and in the platform).
        Unsent rows are never deleted. Returns how many were removed."""
        cutoff = (now if now is not None else time.time()) - days * 86400
        with self._db() as db:
            return db.execute("DELETE FROM events WHERE event_sent_at IS NOT NULL AND event_sent_at < ?", (cutoff,)).rowcount

    def waiting(self):
        with self._db() as db:
            return db.execute("SELECT count(*) FROM events WHERE event_sent_at IS NULL").fetchone()[0]

    def row(self, event_id):
        with self._db() as db:
            r = db.execute("SELECT event_sent_at, event_attempts, event_last_error FROM events WHERE event_id = ?",
                           (event_id,)).fetchone()
        return dict(zip(("event_sent_at", "event_attempts", "event_last_error"), r)) if r else None


class Delivery:
    """The writer: outbox + background thread. submit() is all the frame loop ever calls."""

    def __init__(self, dsn, outbox, *, sources=frozenset({"camera"}), interval=RESEND_INTERVAL_SEC,
                 connect=None, log=print):
        self.dsn, self.outbox, self.sources, self.interval = dsn, outbox, frozenset(sources), interval
        self._connect = connect or self._psycopg_connect
        self._log, self._log_last = log, {}
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = None
        self._backoff_until = 0.0
        self.writable = None          # result of the last privilege check (None = not checked yet)
        self.last_error = None
        self.last_delivered_at = None

    # --- plumbing -------------------------------------------------------------------------------
    def _psycopg_connect(self):
        import psycopg
        return psycopg.connect(self.dsn, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SEC,
                               application_name="lpr-delivery")

    def _say(self, key, message, every=LOG_EVERY_SEC):
        """At most one line per `every` seconds per key (SI's _event_log): an unreachable database
        must not flood the console with a line per plate."""
        now = time.monotonic()
        if now - self._log_last.get(key, -1e9) >= every:
            self._log_last[key] = now
            self._log(message)

    # --- public ---------------------------------------------------------------------------------
    def submit(self, envelope):
        """Queue one envelope (if its source is delivered) and wake the writer. Fast, never blocks
        on the database. Returns True if queued."""
        source = (envelope.get("context") or {}).get("source")
        if source not in self.sources:
            return False
        try:
            self.outbox.add(envelope)
        except sqlite3.Error as e:
            self._say("outbox", f"[!] Platform events: couldn't store event {envelope.get('event_id')} ({e})")
            return False
        self._wake.set()
        return True

    def events_writable(self):
        """ZD/SI startup check: is post_processing.events there and open to this login?"""
        try:
            with self._connect() as conn:
                self.writable = bool(conn.execute(WRITABLE_SQL).fetchone()[0])
        except Exception as e:  # noqa: BLE001
            self.writable = False
            self.last_error = f"{type(e).__name__}: {e}"[:500]
        return self.writable

    def deliver_pending(self, limit=ROUND_LIMIT):
        """One round (ZD resend_unsent_events): oldest first, each in its own transaction; stops after
        RESEND_MAX_FAILURES failures in a row. Returns (delivered, still_waiting)."""
        rows = self.outbox.unsent(limit)
        if not rows:
            return 0, 0
        delivered = failures = 0
        try:
            conn = self._connect()
        except Exception as e:  # noqa: BLE001
            self.last_error = f"{type(e).__name__}: {e}"[:500]
            self._say("connect", f"[!] Platform events: can't reach the database ({self.last_error}); "
                                 f"{len(rows)} event(s) wait for the next round.")
            return 0, self.outbox.waiting()
        with conn:
            for event_id, envelope in rows:
                error = validate(envelope)
                if error is None:
                    with conn.transaction():
                        error = deliver(conn, envelope)
                if error is None:
                    self.outbox.mark_sent(event_id)  # after commit; a crash here only means a harmless resend
                    delivered, failures = delivered + 1, 0
                    self.last_delivered_at = time.time()
                else:
                    self.outbox.mark_failed(event_id, error)
                    self.last_error = error
                    self._say("deliver", f"[!] Platform event {event_id} not delivered yet ({error}); it will be retried.")
                    failures += 1
                    if failures >= RESEND_MAX_FAILURES:
                        break
        return delivered, self.outbox.waiting()

    def status(self):
        return {"enabled": True, "writable": self.writable, "waiting": self.outbox.waiting(),
                "last_error": self.last_error, "last_delivered_at": self.last_delivered_at,
                "sources": sorted(self.sources)}

    # --- thread ---------------------------------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, name="lpr-delivery", daemon=True)
        self._thread.start()
        return self

    def stop(self, flush=True, timeout=10):
        """Stop the thread; with flush, try one last round first (end of a video in lpr_demo.py)."""
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)
        if flush:
            try:
                return self.deliver_pending()
            except Exception:  # noqa: BLE001
                pass
        return None

    def _run(self):
        if self.events_writable():
            self._log("[*] Platform events: post_processing.events is writable; plate events will be delivered.")
        else:
            self._say("writable", "[!] Platform events: post_processing.events is missing or not writable for this login "
                                  f"({self.last_error or 'no USAGE/INSERT privilege'}); events are kept and retried every "
                                  f"{self.interval} s.")
        next_round = next_prune = 0.0  # prune once at start-up, then daily
        while not self._stop.is_set():
            woken = self._wake.wait(max(0.0, next_round - time.monotonic()))
            if self._stop.is_set():
                break
            self._wake.clear()
            now = time.monotonic()
            if woken and now < self._backoff_until:
                continue  # last round failed: new events wait for the 30 s round
            try:
                delivered, waiting = self.deliver_pending()
            except Exception as e:  # noqa: BLE001 - the thread must survive anything
                delivered, waiting = 0, -1
                self.last_error = f"{type(e).__name__}: {e}"[:500]
                self._say("round", f"[!] Platform events: delivery round failed ({self.last_error}).")
            if waiting:
                self._backoff_until = now + self.interval
                if delivered:
                    self._log(f"[*] Platform events: delivered {delivered} that had waited; {waiting} still waiting.")
                else:
                    self._say("waiting", f"[!] Platform events: {waiting} waiting for post_processing.events.")
            else:
                self._backoff_until = 0.0
            if waiting or self.writable is not True:
                self.events_writable()  # keep the status (UI / /api/delivery) current while something is wrong
            if time.monotonic() >= next_prune:
                self._prune()
                next_prune = time.monotonic() + PRUNE_EVERY_SEC
            next_round = time.monotonic() + self.interval

    def _prune(self):
        try:
            n = self.outbox.prune_sent()
            if n:
                self._log(f"[*] Platform events: removed {n} delivered outbox row(s) older than {SENT_KEEP_DAYS} days.")
        except sqlite3.Error as e:
            self._say("prune", f"[!] Platform events: couldn't prune the outbox ({e}).")
