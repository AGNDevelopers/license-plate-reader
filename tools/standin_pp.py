"""Local stand-in for Post-Processing's database (dev/test only), so lpr_delivery.py can be
exercised before the post-processing repo arrives. Uses the portable Postgres 16 bundled with the
`pgserver` package (requirements-dev.txt); no Windows service, nothing installed system-wide.

    python -I tools/standin_pp.py start     # init (first time) + start on 127.0.0.1:54329, print DSNs
    python -I tools/standin_pp.py events    # what has arrived in post_processing.events
    python -I tools/standin_pp.py stop

Then run the reader with
    set LPR_EMIT_EVENTS=1
    set LPR_DATABASE_URL=<the lpr DSN printed by start>

Data and generated passwords live in .devdb/ (gitignored). Listens on 127.0.0.1 only, password auth
(scram-sha-256): the `lpr` login gets USAGE on the schema and INSERT on the table, nothing else, like
a module login on the real box. Schema: tools/standin_pp.sql.
TODO(phase 2): the real login/role comes from post-processing migration 0004.
"""
import argparse
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SQL = HERE / "standin_pp.sql"
DEFAULT_DIR = ROOT / ".devdb"
DEFAULT_PORT = 54329
DB = "sentivise_dev"


def _bin(name):
    import pgserver
    exe = Path(pgserver.__file__).parent / "pginstall" / "bin" / (name + (".exe" if os.name == "nt" else ""))
    if not exe.is_file():
        sys.exit(f"{exe} not found: pip install -r requirements-dev.txt")
    return str(exe)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Cluster:
    """A Postgres data directory + server on 127.0.0.1:<port> with the stand-in schema."""

    def __init__(self, folder=DEFAULT_DIR, port=DEFAULT_PORT):
        self.dir = Path(folder)
        self.pgdata = self.dir / "pgdata"
        self.port = port
        self.admin_pw_file = self.dir / "postgres.password"
        self.lpr_pw_file = self.dir / "lpr.password"

    def _password(self, f):
        if not f.is_file():
            self.dir.mkdir(parents=True, exist_ok=True)
            f.write_text(secrets.token_urlsafe(18), encoding="utf-8")
        return f.read_text(encoding="utf-8").strip()

    def dsn(self, user="postgres", db=DB):
        pw = self._password(self.admin_pw_file if user == "postgres" else self.lpr_pw_file)
        return f"postgresql://{user}:{pw}@127.0.0.1:{self.port}/{db}"

    @property
    def lpr_dsn(self):
        return self.dsn("lpr")

    @property
    def admin_dsn(self):
        return self.dsn("postgres")

    def init(self):
        if (self.pgdata / "PG_VERSION").is_file():
            return False
        self._password(self.admin_pw_file)
        subprocess.run([_bin("initdb"), "-D", str(self.pgdata), "-U", "postgres", "--auth=scram-sha-256",
                        f"--pwfile={self.admin_pw_file}", "-E", "UTF8", "--no-instructions"],
                       check=True, capture_output=True, text=True)
        return True

    def running(self):
        r = subprocess.run([_bin("pg_ctl"), "status", "-D", str(self.pgdata)], capture_output=True, text=True)
        return r.returncode == 0

    def start(self):
        self.init()
        if not self.running():
            # No captured output: on Windows the server inherits the pipes and run() would wait for it
            # to exit. Its log goes to postgres.log.
            r = subprocess.run([_bin("pg_ctl"), "start", "-w", "-t", "30", "-D", str(self.pgdata),
                                "-l", str(self.dir / "postgres.log"), "-o", f"-h 127.0.0.1 -p {self.port}"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if r.returncode != 0:
                sys.exit(f"Postgres didn't start; see {self.dir / 'postgres.log'}")
        self.setup()
        return self

    def stop(self):
        if self.pgdata.is_dir() and self.running():
            subprocess.run([_bin("pg_ctl"), "stop", "-w", "-m", "fast", "-D", str(self.pgdata)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def setup(self):
        """Database, stand-in schema and the insert-only `lpr` login (idempotent)."""
        import psycopg
        from psycopg import sql
        for _ in range(50):  # pg_ctl -w returned, but be patient with a slow first start
            try:
                with psycopg.connect(self.dsn(db="postgres"), autocommit=True, connect_timeout=3) as c:
                    if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB,)).fetchone():
                        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DB)))
                break
            except psycopg.OperationalError:
                time.sleep(0.2)
        with psycopg.connect(self.admin_dsn, autocommit=True) as c:
            c.execute(SQL.read_text(encoding="utf-8"))
            if not c.execute("SELECT 1 FROM pg_roles WHERE rolname = 'lpr'").fetchone():
                c.execute("CREATE ROLE lpr LOGIN")
            c.execute(sql.SQL("ALTER ROLE lpr PASSWORD {}").format(sql.Literal(self._password(self.lpr_pw_file))))
            c.execute("REVOKE ALL ON ALL TABLES IN SCHEMA post_processing FROM lpr")
            c.execute("GRANT USAGE ON SCHEMA post_processing TO lpr")
            c.execute("GRANT INSERT ON post_processing.events TO lpr")
            c.execute("INSERT INTO post_processing.writers (login, source_module) VALUES ('lpr', 'lpr') "
                      "ON CONFLICT (login) DO UPDATE SET source_module = EXCLUDED.source_module")
        return self

    def events(self, limit=20):
        import psycopg
        with psycopg.connect(self.admin_dsn) as c:
            return c.execute("SELECT received_at, source_module, reason_code, severity, status, event_id, "
                             "envelope->'subject'->>'plate', envelope->'camera'->>'name', "
                             "jsonb_array_length(envelope->'requested_actions') "
                             "FROM post_processing.events ORDER BY received_at DESC LIMIT %s", (limit,)).fetchall()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["start", "stop", "status", "events"])
    ap.add_argument("--dir", default=str(DEFAULT_DIR))
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    a = ap.parse_args()
    cl = Cluster(a.dir, a.port)
    if a.command == "start":
        fresh = cl.init()
        cl.start()
        print(("Created and started" if fresh else "Started") + f" the stand-in on 127.0.0.1:{cl.port} ({cl.pgdata})")
        print(f"  LPR_DATABASE_URL={cl.lpr_dsn}")
        print(f"  admin (reading events): {cl.admin_dsn}")
    elif a.command == "stop":
        cl.stop()
        print("stopped")
    elif a.command == "status":
        print("running" if cl.pgdata.is_dir() and cl.running() else "not running")
    else:
        rows = cl.events()
        if not rows:
            print("no events yet")
        for r in rows:
            print(f"{r[0]:%Y-%m-%d %H:%M:%S}  {r[2]:<20} {r[3]:<5} {r[4]:<8} plate={r[6] or '-':<9} "
                  f"camera={r[7]!r} actions={r[8]}  {r[5]}")


if __name__ == "__main__":
    main()
