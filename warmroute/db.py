"""SQLite storage: schema, migrations and a unit of work.

Every change runs inside `db.tx()`, which opens `BEGIN IMMEDIATE`: one writer at a
time, across threads and across processes that share the file. Updates that must
not race (a transport claim, a bed hold, an operator's decision) are also written
as conditional updates on the row's `version`, so a lost race is detected, never
silently overwritten. Notifications are queued with `tx.after(...)` and delivered
only after the commit succeeds.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  phone TEXT UNIQUE,
  password_hash TEXT,
  -- role 'volunteer' = helper account (anyone who reports people; transport_opt_in = 1 means they also
  -- give rides); 'operator' = shelter operator; 'admin' = DUSIB administrator. The value 'volunteer' is
  -- kept because renaming it would need a table rebuild.
  role TEXT NOT NULL CHECK (role IN ('volunteer','operator','admin')),
  status TEXT NOT NULL CHECK (status IN ('active','invited','suspended')),
  shelter_id TEXT UNIQUE REFERENCES shelters(id),
  assigned_by TEXT, assigned_at TEXT,
  transport_opt_in INTEGER NOT NULL DEFAULT 0,
  vehicle TEXT,
  sms_opt_in INTEGER,            -- schema 2: 1 = also text me for urgent requests (best effort)
  base_lat REAL, base_lng REAL,
  live_lat REAL, live_lng REAL, live_accuracy REAL, live_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id),
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, last_seen TEXT
);

CREATE TABLE IF NOT EXISTS invites (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT REFERENCES users(id),
  purpose TEXT NOT NULL CHECK (purpose IN ('bootstrap','setup','reset')),
  created_by TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT
);

CREATE TABLE IF NOT EXISTS operator_applications (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  phone TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  shelter_id TEXT NOT NULL REFERENCES shelters(id),
  designation TEXT,
  note TEXT,
  status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','withdrawn')),
  created_at TEXT NOT NULL,
  decided_by TEXT, decided_at TEXT, decision_note TEXT,
  user_id TEXT REFERENCES users(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_application_per_phone
  ON operator_applications(phone) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS shelters (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  capacity INTEGER,
  agency TEXT, type TEXT, purpose TEXT, groups TEXT, district TEXT,
  lat REAL, lng REAL, location_source TEXT,
  source_url TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  in_latest_report INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shelter_reports (
  shelter_id TEXT NOT NULL REFERENCES shelters(id),
  night TEXT NOT NULL,
  day_count INTEGER, night_count INTEGER, capacity INTEGER,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (shelter_id, night)
);

CREATE TABLE IF NOT EXISTS source_status (
  id TEXT PRIMARY KEY,
  last_attempt_at TEXT, last_success_at TEXT, last_error TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  latest_night TEXT, source_updated_text TEXT, shelters_seen INTEGER
);

CREATE TABLE IF NOT EXISTS shelter_nights (
  shelter_id TEXT NOT NULL REFERENCES shelters(id),
  night TEXT NOT NULL,
  pending INTEGER NOT NULL DEFAULT 0,
  admitted INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (shelter_id, night)
);

CREATE TABLE IF NOT EXISTS photos (
  id TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL REFERENCES users(id),
  request_id TEXT,
  content_type TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL, deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY,
  created_by TEXT NOT NULL REFERENCES users(id),
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL,
  phase TEXT NOT NULL,
  shelter_state TEXT NOT NULL,
  transport_state TEXT NOT NULL,
  night TEXT NOT NULL,
  party TEXT NOT NULL,
  notes TEXT,
  pickup TEXT NOT NULL,
  photo_id TEXT REFERENCES photos(id),
  photo_consent INTEGER NOT NULL DEFAULT 0,
  current_shelter_id TEXT REFERENCES shelters(id),
  current_attempt_id INTEGER,
  offer_expires_at TEXT,
  excluded TEXT NOT NULL DEFAULT '[]',
  attempt_count INTEGER NOT NULL DEFAULT 0,
  transport_user_id TEXT REFERENCES users(id),
  transport_assigned_at TEXT,
  transport_radius_km REAL,
  tracker TEXT,
  route TEXT,
  routing_note TEXT,
  closed_at TEXT, close_reason TEXT
);
CREATE INDEX IF NOT EXISTS requests_by_status ON requests(status);
CREATE INDEX IF NOT EXISTS requests_by_shelter ON requests(current_shelter_id);
CREATE INDEX IF NOT EXISTS requests_by_creator ON requests(created_by);

CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL REFERENCES requests(id),
  shelter_id TEXT NOT NULL REFERENCES shelters(id),
  seq INTEGER NOT NULL,
  asked_at TEXT NOT NULL,
  origin TEXT NOT NULL,
  origin_kind TEXT NOT NULL,
  distance_m INTEGER, duration_s INTEGER, routing TEXT NOT NULL,
  availability TEXT NOT NULL,
  reported_free INTEGER,
  held INTEGER NOT NULL DEFAULT 0,
  decision TEXT NOT NULL DEFAULT 'pending',
  reason TEXT, note TEXT, decided_by TEXT, decided_at TEXT
);
CREATE INDEX IF NOT EXISTS attempts_by_request ON attempts(request_id);
CREATE INDEX IF NOT EXISTS attempts_by_shelter ON attempts(shelter_id);

CREATE TABLE IF NOT EXISTS transport_offers (
  request_id TEXT NOT NULL REFERENCES requests(id),
  user_id TEXT NOT NULL REFERENCES users(id),
  distance_m INTEGER NOT NULL,
  notified_at TEXT NOT NULL,
  outcome TEXT NOT NULL DEFAULT 'open',
  PRIMARY KEY (request_id, user_id)
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT,
  at TEXT NOT NULL,
  actor_id TEXT, actor_role TEXT,
  type TEXT NOT NULL,
  message TEXT NOT NULL,
  data TEXT
);
CREATE INDEX IF NOT EXISTS events_by_request ON events(request_id);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT NOT NULL REFERENCES users(id),
  request_id TEXT,
  kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
  created_at TEXT NOT NULL, read_at TEXT
);
CREATE INDEX IF NOT EXISTS notifications_by_user ON notifications(user_id, id);

-- Finished rescues a person has cleared from their own lists. The rescue itself is kept for
-- everyone else involved and for the DUSIB audit log.
CREATE TABLE IF NOT EXISTS cleared_requests (
  user_id TEXT NOT NULL REFERENCES users(id),
  request_id TEXT NOT NULL,
  cleared_at TEXT NOT NULL,
  PRIMARY KEY (user_id, request_id)
);
"""


def dumps(v) -> str:
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False)


def loads(v, default=None):
    if v is None or v == "":
        return default
    return json.loads(v)


class Tx:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._after: list = []

    def q(self, sql: str, params=()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def one(self, sql: str, params=()):
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params=()) -> list:
        return self.conn.execute(sql, params).fetchall()

    def after(self, fn) -> None:
        """Run fn() once the transaction has committed."""
        self._after.append(fn)


class Database:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._local = threading.local()
        with self._lock:
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=10000")
            self.conn.executescript(SCHEMA)
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                              (str(SCHEMA_VERSION),))
            self.migrate()

    def migrate(self) -> int:
        """Bring an older database file up to SCHEMA_VERSION. Each step is guarded, so it is safe to repeat."""
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        current = int(row[0]) if row and str(row[0]).isdigit() else 1
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(users)")}
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if "sms_opt_in" not in cols:  # schema 2: per-person opt-in for best-effort texts
                self.conn.execute("ALTER TABLE users ADD COLUMN sms_opt_in INTEGER")
            if current < SCHEMA_VERSION:
                self.conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return max(current, SCHEMA_VERSION)

    @contextmanager
    def tx(self):
        """A write transaction. Nested calls join the outer transaction."""
        outer = getattr(self._local, "tx", None)
        if outer is not None:
            yield outer
            return
        with self._lock:
            t = Tx(self.conn)
            self._local.tx = t
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield t
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            finally:
                self._local.tx = None
        for fn in t._after:
            try:
                fn()
            except Exception:  # delivery problems never undo a committed change
                import logging
                logging.getLogger("warmroute").exception("after-commit hook failed")

    @contextmanager
    def read(self):
        outer = getattr(self._local, "tx", None)
        if outer is not None:
            yield outer
            return
        with self._lock:
            yield Tx(self.conn)

    def close(self) -> None:
        with self._lock:
            self.conn.close()
