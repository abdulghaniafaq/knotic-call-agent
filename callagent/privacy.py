"""Data protection helpers (India DPDP Act 2023): erase a person on request, and keep data only as long as needed."""
from __future__ import annotations

from datetime import datetime, timedelta

from .config import Config
from .db import DB, iso
from .vapi_client import VapiClient, VapiError

PERSONAL_CALL_FIELDS = ["summary", "next_step", "meeting_time", "callback_time", "referral", "pain_points",
                        "objections", "transcript", "recording_url", "structured_json", "current_tools", "agent_issues"]


def forget(db: DB, cfg: Config, phone: str, now: datetime, client: VapiClient | None = None) -> dict:
    """Erase everything about one person. Their number stays on the do-not-call list (only the number,
    so they are never called again), which the law allows because it serves their own request."""
    from .reports import _cancel_meetings
    lead = db.get_lead(phone)
    email = lead["email"] if lead else ""
    out = {"calls": 0, "vapi_deleted": 0, "vapi_errors": [], "emails": 0, "meetings": 0}
    out["meetings"] = _cancel_meetings(db, cfg, phone, now, "do_not_call", lead)
    calls = db.q("SELECT call_id FROM calls WHERE phone=?", (phone,))
    for c in calls:
        if client and not c["call_id"].startswith("unknown-"):
            try:
                client.delete_call(c["call_id"])
                out["vapi_deleted"] += 1
            except VapiError as e:
                out["vapi_errors"].append(f"{c['call_id']}: {e}")
    with db.lock:
        out["calls"] = db.conn.execute("DELETE FROM calls WHERE phone=?", (phone,)).rowcount
        db.conn.execute("DELETE FROM tool_events WHERE phone=?", (phone,))
        db.conn.execute("DELETE FROM meetings WHERE phone=? AND status!='booked'", (phone,))
        like = [f"%{phone}%"] + ([f"%{email}%"] if email else [])
        q = "DELETE FROM outbox WHERE kind!='prospect:meeting_cancelled' AND (" + " OR ".join(
            "body_text LIKE ? OR to_json LIKE ?" for _ in like) + ")"
        out["emails"] = db.conn.execute(q, [x for l in like for x in (l, l)]).rowcount
        db.conn.execute("DELETE FROM leads WHERE phone=?", (phone,))
        db.conn.execute("INSERT INTO dnc (phone, reason, source, added_at) VALUES (?, 'erased on request', "
                        "'privacy', ?) ON CONFLICT(phone) DO UPDATE SET reason='erased on request', "
                        "source='privacy'", (phone, iso(now)))
    return out


def purge(db: DB, days: int, now: datetime) -> dict:
    """Blank transcripts, summaries and recordings of calls older than `days`; delete old sent emails.
    Outcomes and counts stay, so statistics keep working."""
    cutoff = iso(now - timedelta(days=days))
    with db.lock:
        n = db.conn.execute(
            "UPDATE calls SET " + ", ".join(f"{f}=''" for f in PERSONAL_CALL_FIELDS) +
            " WHERE placed_at<? AND (transcript!='' OR summary!='' OR recording_url!='')", (cutoff,)).rowcount
        e = db.conn.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at<?", (cutoff,)).rowcount
        t = db.conn.execute("UPDATE tool_events SET args_json='{}' WHERE created_at<?", (cutoff,)).rowcount
    return {"calls": n, "emails": e, "tool_events": t}
