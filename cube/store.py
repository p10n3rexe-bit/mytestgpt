import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = self.directory / "cube.sqlite3"
        with sqlite3.connect(self.db) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, update_id INTEGER UNIQUE NOT NULL, chat INTEGER NOT NULL,
                message INTEGER NOT NULL, thread INTEGER, user INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', input TEXT, waiting INTEGER,
                output TEXT, progress INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quota (
                user INTEGER NOT NULL, day TEXT NOT NULL, job TEXT UNIQUE NOT NULL,
                state TEXT NOT NULL, PRIMARY KEY(user, day)
            );
            CREATE TABLE IF NOT EXISTS cache (
                id TEXT PRIMARY KEY, solution TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS spending (
                id TEXT PRIMARY KEY, period TEXT NOT NULL, micros INTEGER NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit (at REAL, actor INTEGER, action TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS callbacks (
                id TEXT PRIMARY KEY, chat INTEGER, user INTEGER, message INTEGER, expires REAL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, kind TEXT, content TEXT, expires REAL
            );
            CREATE TABLE IF NOT EXISTS pool (
                fingerprint TEXT PRIMARY KEY, account TEXT, label TEXT, secret TEXT, enabled INTEGER,
                blocked REAL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pool_windows (
                account TEXT, name TEXT, blocked REAL, PRIMARY KEY(account,name)
            );
            PRAGMA user_version=1;
            COMMIT;
            """)

    @contextmanager
    def transaction(self):
        con = sqlite3.connect(self.db, isolation_level=None, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    def rows(self, sql, args=()):
        with sqlite3.connect(self.db, timeout=5) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql, args)]

    def run(self, sql, args=()):
        with self.transaction() as con:
            return con.execute(sql, args).rowcount

    def kv(self, key, default=None):
        rows = self.rows("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def reserve_quota(self, user, day, job):
        with self.transaction() as con:
            existing = con.execute("SELECT state FROM quota WHERE job=?", (job,)).fetchone()
            if existing:
                return existing["state"] == "reserved"
            return bool(con.execute(
                "INSERT OR IGNORE INTO quota VALUES (?,?,?,'reserved')", (user, day, job)
            ).rowcount)

    def settle_quota(self, job, success):
        if success:
            self.run("UPDATE quota SET state='used' WHERE job=?", (job,))
        else:
            self.run("DELETE FROM quota WHERE job=? AND state='reserved'", (job,))

    def reserve_budget(self, operation, period, micros, cap):
        if not 0 < micros <= cap:
            return False
        with self.transaction() as con:
            total = con.execute(
                "SELECT COALESCE(SUM(micros),0) FROM spending WHERE period=?", (period,)
            ).fetchone()[0]
            if total + micros > cap:
                return False
            return bool(con.execute(
                "INSERT OR IGNORE INTO spending VALUES (?,?,?,'pending')", (operation, period, micros)
            ).rowcount)

    def finish(self, job, success):
        with self.transaction() as con:
            if success:
                con.execute("UPDATE quota SET state='used' WHERE job=?", (job,))
            else:
                con.execute("DELETE FROM quota WHERE job=? AND state='reserved'", (job,))
            con.execute(
                "UPDATE jobs SET state=?,input=NULL,output=NULL WHERE id=?",
                ("done" if success else "failed", job),
            )

    def disk_bytes(self):
        return sum(item.stat().st_size for item in self.directory.iterdir() if item.is_file())

    def audit(self, actor, action, detail=""):
        self.run("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), actor, action, detail))
