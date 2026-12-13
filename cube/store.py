import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


BASE_DAILY_REQUESTS = 5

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
            CREATE TABLE IF NOT EXISTS cache_transcript (
                cache_id TEXT PRIMARY KEY, digest TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS cache_transcript_digest ON cache_transcript(digest) WHERE enabled=1;
            CREATE INDEX IF NOT EXISTS spending_period ON spending(period);
            CREATE TABLE IF NOT EXISTS delivery_checkpoint (
                job TEXT PRIMARY KEY, digest TEXT NOT NULL, cleanup INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS membership (
                channel INTEGER, user INTEGER, date INTEGER DEFAULT 0, update_id INTEGER DEFAULT -1,
                present INTEGER, PRIMARY KEY(channel,user)
            );
            CREATE TABLE IF NOT EXISTS strikes (
                user INTEGER PRIMARY KEY, count INTEGER NOT NULL CHECK(count BETWEEN 0 AND 3), banned_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS strike_events (
                channel INTEGER, user INTEGER, date INTEGER, update_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS topic_warnings (
                job TEXT PRIMARY KEY, user INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS topic_warnings_user ON topic_warnings(user);
            CREATE TABLE IF NOT EXISTS topic_ban_targets (
                user INTEGER NOT NULL, chat INTEGER NOT NULL, retry_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(user,chat)
            );
            CREATE TABLE IF NOT EXISTS referral_links (
                user INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS referrals (
                invitee INTEGER PRIMARY KEY, inviter INTEGER NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
                CHECK(invitee<>inviter)
            );
            CREATE INDEX IF NOT EXISTS referrals_inviter ON referrals(inviter,confirmed);
            CREATE TABLE IF NOT EXISTS daily_requests (
                job TEXT PRIMARY KEY, user INTEGER NOT NULL, day TEXT NOT NULL, cost INTEGER NOT NULL,
                private INTEGER NOT NULL, subscribed INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS daily_requests_user ON daily_requests(user,day);
            CREATE TABLE IF NOT EXISTS registered_groups (
                chat INTEGER PRIMARY KEY, title TEXT NOT NULL, grade INTEGER NOT NULL CHECK(grade BETWEEN 7 AND 11)
            );
            CREATE TABLE IF NOT EXISTS registered_channels (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_bindings (
                chat INTEGER PRIMARY KEY, channel INTEGER NOT NULL REFERENCES registered_channels(id)
            );
            CREATE TABLE IF NOT EXISTS welcomes (
                chat INTEGER, user INTEGER, date INTEGER, present INTEGER, source TEXT,
                PRIMARY KEY(chat,user)
            );
            CREATE TABLE IF NOT EXISTS access_metrics (
                day TEXT, reason TEXT, count INTEGER, PRIMARY KEY(day,reason)
            );
            CREATE TABLE IF NOT EXISTS cache_context (
                docid INTEGER PRIMARY KEY, cache_id TEXT UNIQUE NOT NULL, partition TEXT NOT NULL, subject TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS cache_conditions USING fts5(
                cache_id UNINDEXED, condition, tokenize='unicode61'
            );
            PRAGMA user_version=4;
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

    def referral_start(self, user, code, new_code):
        with self.transaction() as con:
            known = con.execute(
                "SELECT 1 FROM referral_links WHERE user=? UNION ALL SELECT 1 FROM jobs WHERE user=? LIMIT 1",
                (user, user),
            ).fetchone()
            if code and not known:
                con.execute(
                    "INSERT OR IGNORE INTO referrals(invitee,inviter) "
                    "SELECT ?,user FROM referral_links WHERE code=? AND user<>?", (user, code, user),
                )
            con.execute("INSERT OR IGNORE INTO referral_links VALUES (?,?)", (user, new_code))
            return con.execute("SELECT code FROM referral_links WHERE user=?", (user,)).fetchone()["code"]

    def referral_counts(self, user):
        row, = self.rows(
            "SELECT COUNT(*) AS total, COALESCE(SUM(confirmed),0) AS confirmed FROM referrals WHERE inviter=?",
            (user,),
        )
        return row["confirmed"], row["total"] - row["confirmed"]

    def reserve_request(self, user, day, job, private, subscribed):
        with self.transaction() as con:
            current = con.execute("SELECT * FROM daily_requests WHERE job=?", (job,)).fetchone()
            if current:
                day = current["day"]
            confirmed = con.execute("SELECT COUNT(*) FROM referrals WHERE inviter=? AND confirmed=1",
                                    (user,)).fetchone()[0]
            if not subscribed or private and confirmed < 40:
                return False
            cost = 2 if private else 1
            weight, direct = con.execute(
                "SELECT COALESCE(SUM(cost),0),COALESCE(SUM(private),0) FROM daily_requests "
                "WHERE user=? AND day=? AND job<>?", (user, day, job),
            ).fetchone()
            if weight + cost > BASE_DAILY_REQUESTS + 2 * confirmed or private and direct >= 40:
                return False
            con.execute("DELETE FROM quota WHERE job=? AND state='reserved'", (job,))
            con.execute(
                "INSERT INTO daily_requests(job,user,day,cost,private,subscribed) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(job) DO UPDATE SET subscribed=excluded.subscribed",
                (job, user, day, cost, private, subscribed),
            )
            return True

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

    def transcript_answer(self, digest):
        matches = self.rows("""
            SELECT cache.solution FROM cache_transcript JOIN cache ON cache.id=cache_transcript.cache_id
            WHERE digest=? AND enabled=1 AND state='approved' LIMIT 2
        """, (digest,))
        return matches[0]["solution"] if len(matches) == 1 else None

    def condition_candidates(self, query, partition, subject):
        if not query:
            return []
        return self.rows("""
            SELECT cache.id,cache.version,cache_conditions.condition
            FROM cache_conditions
            JOIN cache ON cache.id=cache_conditions.cache_id
            JOIN cache_context ON cache_context.docid=cache_conditions.rowid AND cache_context.cache_id=cache.id
            WHERE cache_conditions MATCH ? AND state='approved' AND partition=? AND subject=?
            ORDER BY bm25(cache_conditions),cache.id LIMIT 5
        """, (query, partition, subject))

    def capture_answer(self, cache_id, solution, transcript, context=None):
        with self.transaction() as con:
            inserted = con.execute(
                "INSERT OR IGNORE INTO cache VALUES (?,?,'review',1)", (cache_id, solution),
            ).rowcount
            if inserted and context:
                con.execute("INSERT INTO cache_context(cache_id,partition,subject) VALUES (?,?,?)", (cache_id, *context))
            if inserted and transcript:
                con.execute("INSERT INTO cache_transcript (cache_id,digest) VALUES (?,?)",
                            (cache_id, transcript))

    def reconcile_spending(self, operation, micros, actor, reference):
        with self.transaction() as con:
            item = con.execute("SELECT micros,state FROM spending WHERE id=?", (operation,)).fetchone()
            if not item or item["state"] not in {"pending", "estimated"}:
                return False
            if con.execute(
                "SELECT 1 FROM jobs WHERE id=? AND state IN ('solving','resume')", (operation.split("~", 1)[0],),
            ).fetchone():
                return False
            con.execute("UPDATE spending SET micros=?,state='confirmed' WHERE id=?", (micros, operation))
            detail = json.dumps({"operation": operation, "reserved": item["micros"],
                                 "charged": micros, "reference": reference}, ensure_ascii=False)
            con.execute("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), actor, "reconcile_spending", detail))
            return True

    def count_access_denial(self, day, reason):
        self.run("""INSERT INTO access_metrics VALUES (?,?,1)
            ON CONFLICT(day,reason) DO UPDATE SET count=count+1""", (day, reason))

    def pool_blocked(self, account, now):
        return bool(self.rows("SELECT 1 FROM pool_windows WHERE account=? AND blocked>? LIMIT 1", (account, now)))

    def record_delivery(self, job, progress, final, cleanup):
        with self.transaction() as con:
            con.execute("UPDATE jobs SET progress=?,state='ready' WHERE id=?", (progress, job))
            if final:
                self._finish(con, job, True)
            elif cleanup:
                con.execute("UPDATE delivery_checkpoint SET cleanup=1 WHERE job=?", (job,))

    def finish(self, job, success):
        with self.transaction() as con:
            self._finish(con, job, success)

    @staticmethod
    def _finish(con, job, success):
        if success:
            con.execute("UPDATE quota SET state='used' WHERE job=?", (job,))
            con.execute("UPDATE daily_requests SET used=1 WHERE job=?", (job,))
            con.execute(
                "UPDATE referrals SET confirmed=1 WHERE confirmed=0 AND invitee IN "
                "(SELECT user FROM daily_requests WHERE job=? AND subscribed=1 AND private=0)", (job,),
            )
        else:
            con.execute("DELETE FROM quota WHERE job=? AND state='reserved'", (job,))
        if not success:
            con.execute("DELETE FROM daily_requests WHERE job=? AND used=0", (job,))
        con.execute("DELETE FROM delivery_checkpoint WHERE job=?", (job,))
        con.execute(
            "UPDATE jobs SET state=?,input=NULL,output=NULL WHERE id=?",
            ("done" if success else "failed", job),
        )

    def disk_bytes(self):
        return sum(item.stat().st_size for item in self.directory.iterdir() if item.is_file())

    def audit(self, actor, action, detail=""):
        self.run("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), actor, action, detail))
