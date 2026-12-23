"""SQLite storage. Plain sqlite3 plus a lock; every statement is short, so calling it from async code is fine."""
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS allowed_users (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channels (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    caption TEXT NOT NULL DEFAULT '{title}',
    is_default INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mega_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    pw_enc TEXT NOT NULL,
    exhausted_until REAL NOT NULL DEFAULT 0,
    last_used REAL NOT NULL DEFAULT 0,
    bytes_down INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tg_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT UNIQUE NOT NULL,
    session_enc TEXT NOT NULL,
    tg_user_id INTEGER,
    username TEXT,
    premium INTEGER NOT NULL DEFAULT 0,
    bytes_up INTEGER NOT NULL DEFAULT 0,
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    link TEXT NOT NULL,
    title TEXT,
    channels TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    created REAL NOT NULL,
    chat_id INTEGER,
    msg_id INTEGER,
    headers INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    handle TEXT,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    ord INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_files_job ON files(job_id, status);
CREATE TABLE IF NOT EXISTS uploaded (
    key TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER,
    at REAL,
    PRIMARY KEY (key, chat_id)
);
"""

_FILE_FIELDS = {"status", "size", "name", "error", "attempts"}
ACTIVE = ("pending", "downloading", "downloaded", "uploading")


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            # databases created by older versions have no `headers` column
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")}
            if "headers" not in cols:
                self.conn.execute("ALTER TABLE jobs ADD COLUMN headers INTEGER NOT NULL DEFAULT 0")

    # ---- helpers -----------------------------------------------------
    def _all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def _one(self, sql, args=()):
        with self.lock:
            r = self.conn.execute(sql, args).fetchone()
            return dict(r) if r else None

    def _run(self, sql, args=()):
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    # ---- settings / users -------------------------------------------
    def get_setting(self, key, default=None):
        r = self._one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key, value):
        self._run(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def is_allowed(self, user_id):
        return self._one("SELECT 1 AS x FROM allowed_users WHERE user_id=?", (user_id,)) is not None

    def add_allowed(self, user_id):
        self._run("INSERT OR IGNORE INTO allowed_users(user_id) VALUES(?)", (user_id,))

    def del_allowed(self, user_id):
        self._run("DELETE FROM allowed_users WHERE user_id=?", (user_id,))

    def list_allowed(self):
        return [r["user_id"] for r in self._all("SELECT user_id FROM allowed_users")]

    # ---- channels ----------------------------------------------------
    def add_channel(self, chat_id, title, caption="{title}"):
        self._run(
            "INSERT INTO channels(chat_id,title,caption) VALUES(?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
            (chat_id, title, caption),
        )
        if not self.default_channel():
            self.set_default(chat_id)

    def list_channels(self):
        return self._all("SELECT * FROM channels ORDER BY is_default DESC, title")

    def get_channel(self, chat_id):
        return self._one("SELECT * FROM channels WHERE chat_id=?", (chat_id,))

    def default_channel(self):
        return self._one("SELECT * FROM channels WHERE is_default=1")

    def set_default(self, chat_id):
        with self.lock:
            self.conn.execute("UPDATE channels SET is_default=0")
            self.conn.execute("UPDATE channels SET is_default=1 WHERE chat_id=?", (chat_id,))

    def set_caption(self, chat_id, caption):
        self._run("UPDATE channels SET caption=? WHERE chat_id=?", (caption, chat_id))

    def del_channel(self, chat_id):
        was_default = (self.default_channel() or {}).get("chat_id") == chat_id
        self._run("DELETE FROM channels WHERE chat_id=?", (chat_id,))
        if was_default:
            rest = self.list_channels()
            if rest:
                self.set_default(rest[0]["chat_id"])

    # ---- MEGA accounts ----------------------------------------------
    def add_mega(self, email, pw_enc):
        return self._run("INSERT INTO mega_accounts(email,pw_enc) VALUES(?,?)", (email, pw_enc))

    def list_mega(self):
        return self._all("SELECT * FROM mega_accounts ORDER BY id")

    def del_mega(self, acc_id):
        self._run("DELETE FROM mega_accounts WHERE id=?", (acc_id,))

    def mega_exhaust(self, acc_id, until):
        self._run("UPDATE mega_accounts SET exhausted_until=? WHERE id=?", (until, acc_id))

    def mega_touch(self, acc_id):
        self._run("UPDATE mega_accounts SET last_used=? WHERE id=?", (time.time(), acc_id))

    def mega_add_bytes(self, acc_id, n):
        self._run("UPDATE mega_accounts SET bytes_down=bytes_down+? WHERE id=?", (n, acc_id))

    # ---- Telegram sessions ------------------------------------------
    def add_session(self, label, session_enc):
        return self._run(
            "INSERT INTO tg_sessions(label,session_enc,added_at) VALUES(?,?,?)",
            (label, session_enc, time.time()),
        )

    def list_sessions(self):
        return self._all("SELECT * FROM tg_sessions ORDER BY id")

    def get_session(self, sid):
        return self._one("SELECT * FROM tg_sessions WHERE id=?", (sid,))

    def get_session_by_label(self, label):
        return self._one("SELECT * FROM tg_sessions WHERE label=?", (label,))

    def update_session_info(self, sid, tg_user_id, username, premium):
        self._run(
            "UPDATE tg_sessions SET tg_user_id=?, username=?, premium=? WHERE id=?",
            (tg_user_id, username, int(bool(premium)), sid),
        )

    def del_session(self, sid):
        self._run("DELETE FROM tg_sessions WHERE id=?", (sid,))

    def session_add_bytes(self, sid, n):
        self._run("UPDATE tg_sessions SET bytes_up=bytes_up+? WHERE id=?", (n, sid))

    # ---- jobs --------------------------------------------------------
    def add_job(self, user_id, link, title, channels_json, chat_id=None, msg_id=None, headers=0):
        return self._run(
            "INSERT INTO jobs(user_id,link,title,channels,created,chat_id,msg_id,headers) VALUES(?,?,?,?,?,?,?,?)",
            (user_id, link, title, channels_json, time.time(), chat_id, msg_id, int(bool(headers))),
        )

    def get_job(self, job_id):
        return self._one("SELECT * FROM jobs WHERE id=?", (job_id,))

    def set_job_status(self, job_id, status):
        self._run("UPDATE jobs SET status=? WHERE id=?", (status, job_id))

    def set_job_msg(self, job_id, chat_id, msg_id):
        self._run("UPDATE jobs SET chat_id=?, msg_id=? WHERE id=?", (chat_id, msg_id, job_id))

    def running_jobs(self):
        return self._all("SELECT * FROM jobs WHERE status='running' ORDER BY id")

    def recent_jobs(self, limit=10):
        return self._all("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))

    def cancel_job(self, job_id):
        with self.lock:
            self.conn.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (job_id,))
            marks = ",".join("?" * len(ACTIVE))
            self.conn.execute(
                f"UPDATE files SET status='cancelled' WHERE job_id=? AND status IN ({marks})",
                (job_id, *ACTIVE),
            )

    # ---- files -------------------------------------------------------
    def add_files(self, job_id, files):
        with self.lock:
            self.conn.executemany(
                "INSERT INTO files(job_id,handle,path,name,size,ord) VALUES(?,?,?,?,?,?)",
                [(job_id, f.get("handle"), f["path"], f["name"], f.get("size", 0), i)
                 for i, f in enumerate(files)],
            )

    def get_file(self, fid):
        return self._one("SELECT * FROM files WHERE id=?", (fid,))

    def set_file(self, fid, **kw):
        cols = [k for k in kw if k in _FILE_FIELDS]
        if not cols:
            return
        sets = ", ".join(f"{c}=?" for c in cols)
        self._run(f"UPDATE files SET {sets} WHERE id=?", [kw[c] for c in cols] + [fid])

    def bump_attempts(self, fid):
        with self.lock:
            self.conn.execute("UPDATE files SET attempts=attempts+1 WHERE id=?", (fid,))
            return self.conn.execute("SELECT attempts FROM files WHERE id=?", (fid,)).fetchone()[0]

    def claim_pending(self):
        """Atomically take the next pending file of a running job."""
        with self.lock:
            row = self.conn.execute(
                "SELECT f.* FROM files f JOIN jobs j ON j.id=f.job_id "
                "WHERE f.status='pending' AND j.status='running' "
                "ORDER BY j.id, f.ord, f.id LIMIT 1"
            ).fetchone()
            if not row:
                return None
            self.conn.execute("UPDATE files SET status='downloading' WHERE id=?", (row["id"],))
            d = dict(row)
            d["status"] = "downloading"
            return d

    def reset_inflight(self):
        self._run("UPDATE files SET status='pending' WHERE status IN ('downloading','downloaded','uploading')")

    def has_active_before(self, job_id, ord_):
        """True while an earlier file of the job is still pending, downloading, waiting or uploading."""
        marks = ",".join("?" * len(ACTIVE))
        row = self._one(
            f"SELECT 1 AS x FROM files WHERE job_id=? AND ord<? AND status IN ({marks}) LIMIT 1",
            (job_id, ord_, *ACTIVE),
        )
        return row is not None

    def peek_pending(self):
        """The file claim_pending() would take next, without taking it."""
        return self._one(
            "SELECT f.job_id AS job_id, f.ord AS ord FROM files f JOIN jobs j ON j.id=f.job_id "
            "WHERE f.status='pending' AND j.status='running' ORDER BY j.id, f.ord, f.id LIMIT 1"
        )

    def job_counts(self, job_id):
        rows = self._all("SELECT status, COUNT(*) AS n FROM files WHERE job_id=? GROUP BY status", (job_id,))
        return {r["status"]: r["n"] for r in rows}

    def job_files(self, job_id, status=None):
        if status:
            return self._all("SELECT * FROM files WHERE job_id=? AND status=? ORDER BY ord", (job_id, status))
        return self._all("SELECT * FROM files WHERE job_id=? ORDER BY ord", (job_id,))

    def retry_failed(self, job_id):
        with self.lock:
            self.conn.execute(
                "UPDATE files SET status='pending', attempts=0, error=NULL WHERE job_id=? AND status='failed'",
                (job_id,),
            )
            self.conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))

    # ---- duplicate tracking -----------------------------------------
    def is_uploaded(self, key, chat_id):
        return self._one("SELECT 1 AS x FROM uploaded WHERE key=? AND chat_id=?", (key, chat_id)) is not None

    def mark_uploaded(self, key, chat_id, msg_id):
        self._run(
            "INSERT OR REPLACE INTO uploaded(key,chat_id,msg_id,at) VALUES(?,?,?,?)",
            (key, chat_id, msg_id, time.time()),
        )
