-- Local STAND-IN for Post-Processing's post_processing.events (dev/test only).
--
-- The real table comes from the post-processing repo's migrations (not on this machine). This copy
-- reproduces what Zone Director's tests/test_alerts_pg.py shows the real one does:
--   * columns: event_id (unique), schema_version, source_module, reason_code, severity,
--     occurred_at, envelope, status ('pending' until the worker acts)
--   * a login may insert only its own source_module (post-processing migration 0004) -> RAISE
--   * summary columns always come from the envelope, whatever the INSERT says
--   * module logins get USAGE + INSERT only (no SELECT): ON CONFLICT DO NOTHING without a target
-- TODO(phase 2): replace with the real migrations once the post-processing repo arrives.
-- Idempotent: safe to run again.

CREATE SCHEMA IF NOT EXISTS post_processing;

CREATE TABLE IF NOT EXISTS post_processing.events (
    event_id       uuid PRIMARY KEY,
    schema_version text        NOT NULL,
    source_module  text        NOT NULL,
    reason_code    text        NOT NULL,
    severity       text        NOT NULL,
    occurred_at    timestamptz NOT NULL,
    envelope       jsonb       NOT NULL,
    status         text        NOT NULL DEFAULT 'pending',
    received_at    timestamptz NOT NULL DEFAULT now()
);

-- Which login writes which source_module (stand-in for migration 0004's per-module rule).
CREATE TABLE IF NOT EXISTS post_processing.writers (
    login         name PRIMARY KEY,
    source_module text NOT NULL
);
REVOKE ALL ON post_processing.writers FROM PUBLIC;

CREATE OR REPLACE FUNCTION post_processing.events_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, post_processing AS $$
DECLARE
    mine text;
BEGIN
    SELECT w.source_module INTO mine FROM post_processing.writers w WHERE w.login = session_user;
    IF mine IS NOT NULL AND (NEW.envelope->>'source_module') IS DISTINCT FROM mine THEN
        RAISE EXCEPTION '% may only insert % events, not %', session_user, mine, NEW.envelope->>'source_module';
    END IF;
    NEW.schema_version := NEW.envelope->>'schema_version';
    NEW.source_module  := NEW.envelope->>'source_module';
    NEW.reason_code    := NEW.envelope->>'reason_code';
    NEW.severity       := NEW.envelope->>'severity';
    NEW.occurred_at    := (NEW.envelope->>'timestamp')::timestamptz;
    NEW.status         := 'pending';
    NEW.received_at    := now();
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS events_guard ON post_processing.events;
CREATE TRIGGER events_guard BEFORE INSERT ON post_processing.events
    FOR EACH ROW EXECUTE FUNCTION post_processing.events_guard();
