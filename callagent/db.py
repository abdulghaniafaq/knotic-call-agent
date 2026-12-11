"""SQLite storage shared by the dialer and the webhook server."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    phone        TEXT PRIMARY KEY,
    first_name   TEXT DEFAULT '',
    last_name    TEXT DEFAULT '',
    company      TEXT DEFAULT '',
    title        TEXT DEFAULT '',
    email        TEXT DEFAULT '',
    consent      TEXT DEFAULT 'no',
    consent_source TEXT DEFAULT '',
    ncpr_checked TEXT DEFAULT 'no',
    notes        TEXT DEFAULT '',
    status       TEXT DEFAULT 'new',
    status_note  TEXT DEFAULT '',
    created_at   TEXT,
    updated_at   TEXT
);
CREATE TABLE IF NOT EXISTS calls (
    call_id      TEXT PRIMARY KEY,
    phone        TEXT,
    placed_at    TEXT,
    state        TEXT DEFAULT 'placed',
    ended_reason TEXT DEFAULT '',
    outcome      TEXT DEFAULT '',
    interest     TEXT DEFAULT '',
    summary      TEXT DEFAULT '',
    next_step    TEXT DEFAULT '',
    meeting_time TEXT DEFAULT '',
    callback_time TEXT DEFAULT '',
    referral     TEXT DEFAULT '',
    pain_points  TEXT DEFAULT '',
    objections   TEXT DEFAULT '',
    transcript   TEXT DEFAULT '',
    recording_url TEXT DEFAULT '',
    duration_s   INTEGER,
    cost         REAL,
    structured_json TEXT DEFAULT '',
    report_received_at TEXT
);
CREATE INDEX IF NOT EXISTS calls_phone ON calls(phone, placed_at);
CREATE TABLE IF NOT EXISTS meetings (
    uid       TEXT PRIMARY KEY,
    phone     TEXT,
    call_id   TEXT,
    start_at  TEXT,
    end_at    TEXT,
    email     TEXT,
    notes     TEXT DEFAULT '',
    status    TEXT DEFAULT 'booked',
    sequence  INTEGER DEFAULT 0,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS live_lines (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id  TEXT,
    role     TEXT,
    text     TEXT,
    at       TEXT
);
CREATE INDEX IF NOT EXISTS live_lines_call ON live_lines(call_id, id);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS dnc (
    phone    TEXT PRIMARY KEY,
    reason   TEXT DEFAULT '',
    source   TEXT DEFAULT '',
    added_at TEXT
);
CREATE TABLE IF NOT EXISTS tool_events (
    tool_call_id TEXT PRIMARY KEY,
    call_id   TEXT,
    phone     TEXT,
    name      TEXT,
    args_json TEXT,
    result    TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind      TEXT,
    dedupe_key TEXT UNIQUE,
    subject   TEXT,
    body_text TEXT,
    body_html TEXT,
    created_at TEXT,
    sent_at   TEXT,
    attempts  INTEGER DEFAULT 0,
    last_error TEXT DEFAULT ''
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# columns added after v1; added automatically to older databases
MIGRATIONS = {
    "leads": {"industry": "TEXT DEFAULT ''", "callback_at": "TEXT", "callback_tries": "INTEGER DEFAULT 0", "score": "INTEGER",
              "grade": "TEXT DEFAULT ''"},
    "calls": {"direction": "TEXT DEFAULT 'outbound'", "purpose": "TEXT DEFAULT 'first'",
              "decision_maker": "TEXT DEFAULT ''", "timeline": "TEXT DEFAULT ''", "budget": "TEXT DEFAULT ''",
              "current_tools": "TEXT DEFAULT ''", "agent_issues": "TEXT DEFAULT ''", "score": "INTEGER",
              "grade": "TEXT DEFAULT ''", "live_status": "TEXT DEFAULT ''", "live_at": "TEXT"},
    "outbox": {"to_json": "TEXT DEFAULT ''", "ics": "TEXT DEFAULT ''", "ics_method": "TEXT DEFAULT ''"},
}


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.executescript(SCHEMA)
            for table, cols in MIGRATIONS.items():
                have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                for col, decl in cols.items():
                    if col not in have:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    # generic helpers -------------------------------------------------
    def q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args=()) -> int:
        with self.lock:
            return self.conn.execute(sql, args).rowcount

    # leads -----------------------------------------------------------
    def get_lead(self, phone: str):
        return self.one("SELECT * FROM leads WHERE phone=?", (phone,))

    def upsert_lead(self, lead: dict, now: datetime) -> str:
        """Insert or refresh a lead. Never changes status of an existing lead, except reviving
        nothing: DNC and finished leads stay as they are. Returns 'added' or 'updated'."""
        fields = ["first_name", "last_name", "company", "title", "email", "consent",
                  "consent_source", "ncpr_checked", "notes", "industry"]
        with self.lock:
            existing = self.get_lead(lead["phone"])
            if existing is None:
                self.conn.execute(
                    f"INSERT INTO leads (phone, {', '.join(fields)}, status, created_at, updated_at) "
                    f"VALUES (?, {', '.join('?' for _ in fields)}, 'new', ?, ?)",
                    [lead["phone"], *[lead.get(f, "") for f in fields], iso(now), iso(now)])
                return "added"
            # keep existing non-empty values when the new file leaves a field blank
            vals = [lead.get(f) or existing[f] for f in fields]
            self.conn.execute(
                f"UPDATE leads SET {', '.join(f + '=?' for f in fields)}, updated_at=? WHERE phone=?",
                [*vals, iso(now), lead["phone"]])
            return "updated"

    def set_status(self, phone: str, status: str, note: str = "", now: datetime | None = None) -> None:
        self.x("UPDATE leads SET status=?, status_note=?, updated_at=? WHERE phone=?",
               (status, note, iso(now or utcnow()), phone))

    # dnc -------------------------------------------------------------
    def is_dnc(self, phone: str) -> bool:
        return self.one("SELECT 1 FROM dnc WHERE phone=?", (phone,)) is not None

    def add_dnc(self, phone: str, reason: str, source: str, now: datetime | None = None) -> bool:
        now = now or utcnow()
        with self.lock:
            added = self.conn.execute(
                "INSERT OR IGNORE INTO dnc (phone, reason, source, added_at) VALUES (?,?,?,?)",
                (phone, reason, source, iso(now))).rowcount == 1
            self.conn.execute("UPDATE leads SET status='dnc', status_note=?, updated_at=? WHERE phone=?",
                              (f"do not call: {reason}"[:300], iso(now), phone))
            return added

    # calls -----------------------------------------------------------
    def add_call(self, call_id: str, phone: str, now: datetime, direction: str = "outbound",
                 purpose: str = "first") -> bool:
        return self.x("INSERT OR IGNORE INTO calls (call_id, phone, placed_at, state, direction, purpose) "
                      "VALUES (?,?,?, 'placed', ?, ?)", (call_id, phone, iso(now), direction, purpose)) == 1

    def get_call(self, call_id: str):
        return self.one("SELECT * FROM calls WHERE call_id=?", (call_id,))

    def attempts_since(self, phone: str, since: datetime, include_callbacks: bool = True) -> int:
        """Outbound dial attempts. Inbound calls never count."""
        extra = "" if include_callbacks else " AND purpose!='callback'"
        r = self.one("SELECT COUNT(*) c FROM calls WHERE phone=? AND direction='outbound' AND placed_at>=?" + extra,
                     (phone, iso(since)))
        return r["c"]

    def attempts_total(self, phone: str, include_callbacks: bool = False) -> int:
        extra = "" if include_callbacks else " AND purpose!='callback'"
        return self.one("SELECT COUNT(*) c FROM calls WHERE phone=? AND direction='outbound'" + extra,
                        (phone,))["c"]

    def update_call(self, call_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE calls SET {cols} WHERE call_id=?", [*fields.values(), call_id])

    # tool events -----------------------------------------------------
    def add_tool_event(self, tool_call_id, call_id, phone, name, args, result, now) -> bool:
        with self.lock:
            return self.conn.execute(
                "INSERT OR IGNORE INTO tool_events VALUES (?,?,?,?,?,?,?)",
                (tool_call_id, call_id, phone, name, json.dumps(args, ensure_ascii=False), result,
                 iso(now))).rowcount == 1

    def tool_events_for(self, call_id: str):
        return self.q("SELECT * FROM tool_events WHERE call_id=? ORDER BY created_at", (call_id,))

    # outbox ----------------------------------------------------------
    def queue_email(self, kind: str, dedupe_key: str, subject: str, text: str, html: str,
                    now: datetime, to: list[str] | None = None, ics: str = "", ics_method: str = "") -> bool:
        """to=None means the internal report address(es). Returns False if this dedupe_key was queued before."""
        with self.lock:
            return self.conn.execute(
                "INSERT OR IGNORE INTO outbox (kind, dedupe_key, subject, body_text, body_html, created_at,"
                " to_json, ics, ics_method) VALUES (?,?,?,?,?,?,?,?,?)",
                (kind, dedupe_key, subject, text, html, iso(now), json.dumps(to) if to else "", ics,
                 ics_method)).rowcount == 1

    # settings / pause switch ----------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key: str, value: str) -> None:
        self.x("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, value))

    def paused(self) -> str:
        """Reason the dialler is paused, or '' if it is running."""
        return self.get_setting("paused")

    # meetings --------------------------------------------------------------
    def active_meetings(self, start: datetime, end: datetime):
        return self.q("SELECT * FROM meetings WHERE status='booked' AND start_at<? AND end_at>?",
                      (iso(end), iso(start)))
