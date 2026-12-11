"""Performance numbers for a period: the sales funnel of the call agent."""
from __future__ import annotations

from datetime import datetime

from .db import DB, iso

CONNECTED_SQL = "outcome NOT IN ('no_answer','busy','voicemail','failed','')"


def funnel(db: DB, start: datetime, end: datetime) -> dict:
    w = "placed_at>=? AND placed_at<?"
    a = (iso(start), iso(end))
    one = lambda sql, args=a: db.one(sql, args)["c"] or 0
    dials = one(f"SELECT COUNT(*) c FROM calls WHERE direction='outbound' AND {w}")
    inbound = one(f"SELECT COUNT(*) c FROM calls WHERE direction='inbound' AND {w}")
    reported = one(f"SELECT COUNT(*) c FROM calls WHERE direction='outbound' AND report_received_at IS NOT NULL AND {w}")
    connected = one(f"SELECT COUNT(*) c FROM calls WHERE direction='outbound' AND {CONNECTED_SQL} AND {w}")
    conv = one(f"SELECT COUNT(*) c FROM calls WHERE direction='outbound' AND {CONNECTED_SQL} AND duration_s>=30 AND {w}")
    by = {r["outcome"]: r["c"] for r in db.q(
        f"SELECT outcome, COUNT(*) c FROM calls WHERE report_received_at IS NOT NULL AND {w} GROUP BY outcome", a)}
    talk = db.one(f"SELECT AVG(duration_s) c FROM calls WHERE {CONNECTED_SQL} AND duration_s IS NOT NULL AND {w}", a)["c"]
    cost = db.one(f"SELECT SUM(cost) c FROM calls WHERE {w}", a)["c"] or 0.0
    meetings = by.get("meeting_booked", 0)
    grades = {r["grade"]: r["c"] for r in db.q(
        f"SELECT grade, COUNT(*) c FROM calls WHERE grade!='' AND {w} GROUP BY grade", a)}
    issues = one(f"SELECT COUNT(*) c FROM calls WHERE agent_issues!='' AND {w}")
    pct = lambda x, y: round(100.0 * x / y, 1) if y else 0.0
    return {
        "dials": dials, "inbound": inbound, "reported": reported, "connected": connected, "conversations": conv,
        "meetings": meetings, "transfers": by.get("transferred", 0), "info": by.get("interested_send_info", 0),
        "callbacks": by.get("callback_requested", 0), "not_interested": by.get("not_interested", 0),
        "dnc": by.get("do_not_call", 0), "no_answer": by.get("no_answer", 0) + by.get("busy", 0),
        "voicemail": by.get("voicemail", 0), "failed": by.get("failed", 0),
        "connect_rate": pct(connected, reported), "meeting_rate": pct(meetings, connected),
        "avg_talk_s": int(talk) if talk else 0, "cost": round(cost, 2),
        "cost_per_meeting": round(cost / meetings, 2) if meetings else None,
        "grade_A": grades.get("A", 0), "grade_B": grades.get("B", 0), "agent_issues": issues,
    }


LABELS = [("dials", "Calls placed"), ("inbound", "Calls received"), ("connected", "Answered by a person"),
          ("connect_rate", "Answer rate %"), ("conversations", "Conversations over 30s"),
          ("meetings", "Meetings booked"), ("meeting_rate", "Meetings per answered call %"),
          ("transfers", "Live transfers"), ("info", "Info requested"), ("callbacks", "Callbacks requested"),
          ("not_interested", "Not interested"), ("dnc", "Do-not-call requests"), ("no_answer", "No answer / busy"),
          ("voicemail", "Voicemail"), ("failed", "Failed to connect"), ("grade_A", "Grade A leads"),
          ("grade_B", "Grade B leads"), ("avg_talk_s", "Average talk time (s)"), ("cost", "Vapi cost (USD)"),
          ("cost_per_meeting", "Cost per meeting (USD)"), ("agent_issues", "Calls where the AI made a mistake")]


def lines(f: dict) -> list[str]:
    return [f"{label}: {f[k] if f[k] is not None else '-'}" for k, label in LABELS]
