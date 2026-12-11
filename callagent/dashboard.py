"""Real-time dashboard: live calls with streaming transcript, today's activity, prospects, call details, funnel.
Served by the webhook server at /dashboard, protected by DASHBOARD_PASSWORD (HTTP Basic, any user name)."""
from __future__ import annotations

import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path

from flask import Blueprint, Response, current_app, jsonify, request

from .config import Config
from .db import DB, iso, parse_iso
from .reports import NOT_CONNECTED, OUTCOME_LABEL, _d, _s, call_id_of
from .stats import funnel

PAGE = Path(__file__).resolve().parent / "static" / "dashboard.html"
LIVE_WINDOW_MIN = 20
_partials: dict[str, dict] = {}            # call_id -> {"role", "text"}: words being spoken right now


# ------------------------------------------------------------------ webhook side: live events
def handle_live_event(db: DB, msg: dict, now: datetime) -> None:
    mtype = _s(msg.get("type"), 60)
    call_id = call_id_of(msg)
    if not call_id:
        return
    if mtype == "status-update":
        status = _s(msg.get("status"), 40)
        db.x("UPDATE calls SET live_status=?, live_at=? WHERE call_id=?", (status, iso(now), call_id))
        if status == "ended":
            _partials.pop(call_id, None)
    elif mtype.startswith("transcript"):
        role = "ai" if _s(msg.get("role"), 20) in ("assistant", "bot") else "prospect"
        text = _s(msg.get("transcript"), 2000)
        if not text:
            return
        if _s(msg.get("transcriptType"), 20) == "final" or "final" in mtype:
            db.x("INSERT INTO live_lines (call_id, role, text, at) VALUES (?,?,?,?)", (call_id, role, text, iso(now)))
            _partials.pop(call_id, None)
            db.x("UPDATE calls SET live_status=CASE WHEN live_status IN ('','queued','ringing') THEN 'in-progress' "
                 "ELSE live_status END, live_at=? WHERE call_id=?", (iso(now), call_id))
        else:
            _partials[call_id] = {"role": role, "text": text}


# ------------------------------------------------------------------ helpers
def _name(r) -> str:
    n = f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
    return n or r["phone"] or "Unknown"


def _local(cfg: Config, s) -> str:
    dt = parse_iso(s)
    return dt.astimezone(cfg.tz).strftime("%d %b, %I:%M %p") if dt else ""


def _call_row(cfg, c) -> dict:
    return {
        "call_id": c["call_id"], "phone": c["phone"], "name": _name(c), "company": c["company"] or "",
        "title": c["title"] or "", "time": _local(cfg, c["placed_at"]), "direction": c["direction"],
        "outcome": c["outcome"] or "", "outcome_label": OUTCOME_LABEL.get(c["outcome"], "In progress" if not
                                                                           c["report_received_at"] else c["outcome"]),
        "grade": c["grade"] or "", "score": c["score"], "duration_s": c["duration_s"], "summary": c["summary"] or "",
        "next_step": c["next_step"] or "", "meeting_time": c["meeting_time"] or "", "callback_time": c["callback_time"] or "",
        "connected": bool(c["outcome"]) and c["outcome"] not in NOT_CONNECTED, "agent_issues": c["agent_issues"] or "",
    }


CALL_SQL = ("SELECT c.*, l.first_name, l.last_name, l.company, l.title, l.email FROM calls c "
            "LEFT JOIN leads l ON l.phone=c.phone ")


# ------------------------------------------------------------------ blueprint
def make_blueprint(cfg: Config, db: DB, now_fn) -> Blueprint:
    bp = Blueprint("dashboard", __name__)

    @bp.before_request
    def auth():
        if not cfg.dashboard_password:
            return Response("Dashboard is off. Set DASHBOARD_PASSWORD in .env and restart the server.", 503)
        a = request.authorization
        if not a or not hmac.compare_digest((a.password or "").encode(), cfg.dashboard_password.encode()):
            return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="KNOTiC dashboard"'})
        if request.method == "POST" and request.headers.get("X-Requested-With") != "dashboard":
            return Response("Forbidden", 403)          # blocks cross-site form posts

    @bp.get("/dashboard")
    def page():
        return Response(PAGE.read_text(encoding="utf-8"), mimetype="text/html",
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                            "script-src 'self' 'unsafe-inline'; media-src https: http:; "
                                                            "img-src 'self' data:"})

    @bp.get("/api/dashboard/live")
    def live():
        now = now_fn()
        since = iso(now - timedelta(minutes=LIVE_WINDOW_MIN))
        rows = db.q(CALL_SQL + "WHERE c.report_received_at IS NULL AND c.placed_at>=? "
                    "AND COALESCE(c.live_status,'')!='ended' ORDER BY c.placed_at DESC LIMIT 10", (since,))
        out = []
        for c in rows:
            lines = db.q("SELECT role, text, at FROM live_lines WHERE call_id=? ORDER BY id", (c["call_id"],))
            tools = [t["name"] for t in db.q("SELECT name FROM tool_events WHERE call_id=? ORDER BY created_at",
                                             (c["call_id"],))]
            started = parse_iso(c["placed_at"])
            out.append(dict(_call_row(cfg, c), status=c["live_status"] or "dialling",
                            seconds=int((now - started).total_seconds()) if started else 0,
                            lines=[dict(l) for l in lines], partial=_partials.get(c["call_id"]), tools=tools))
        return jsonify(calls=out, paused=db.paused(), server_time=_local(cfg, iso(now)))

    @bp.get("/api/dashboard/summary")
    def summary():
        now = now_fn()
        local = now.astimezone(cfg.tz)
        day0 = local.replace(hour=0, minute=0, second=0, microsecond=0)
        today = funnel(db, day0, day0 + timedelta(days=1))
        week = funnel(db, day0 - timedelta(days=6), day0 + timedelta(days=1))
        days = []
        for i in range(6, -1, -1):
            d0 = day0 - timedelta(days=i)
            f = funnel(db, d0, d0 + timedelta(days=1))
            days.append({"day": d0.strftime("%a %d"), "dials": f["dials"], "connected": f["connected"],
                         "meetings": f["meetings"]})
        pipeline = {r["status"]: r["c"] for r in db.q("SELECT status, COUNT(*) c FROM leads GROUP BY status")}
        meetings = [{"time": _local(cfg, m["start_at"]), "name": _name(m), "company": m["company"] or "",
                     "email": m["email"], "phone": m["phone"]} for m in db.q(
            "SELECT m.*, l.first_name, l.last_name, l.company FROM meetings m LEFT JOIN leads l ON l.phone=m.phone "
            "WHERE m.status='booked' AND m.end_at>=? ORDER BY m.start_at LIMIT 12", (iso(now),))]
        callbacks = [{"time": _local(cfg, l["callback_at"]), "name": _name(l), "company": l["company"] or "",
                      "phone": l["phone"]} for l in db.q(
            "SELECT * FROM leads WHERE status='callback' AND callback_at IS NOT NULL ORDER BY callback_at LIMIT 12")]
        actions = []
        for c in db.q(CALL_SQL + "WHERE c.report_received_at>=? AND (c.outcome IN ('interested_send_info',"
                      "'not_right_person','other') OR (c.outcome='callback_requested' AND c.callback_time NOT LIKE "
                      "'%(scheduled)%') OR c.agent_issues!='') "
                      "ORDER BY c.report_received_at DESC LIMIT 15", (iso(now - timedelta(days=7)),)):
            r = _call_row(cfg, c)
            what = {"interested_send_info": "Follow up on the info sent", "not_right_person": "Contact the referral",
                    "other": "Listen and decide the next step", "callback_requested": "Callback to arrange"}.get(
                c["outcome"], "Check what the AI got wrong")
            actions.append(dict(r, action=what))
        hot = [_call_row(cfg, c) for c in db.q(CALL_SQL + "WHERE c.grade='A' AND c.placed_at>=? ORDER BY c.placed_at "
                                                          "DESC LIMIT 10", (iso(now - timedelta(days=14)),))]
        return jsonify(today=today, week=week, days=days, pipeline=pipeline, meetings=meetings, callbacks=callbacks,
                       actions=actions, hot=hot, paused=db.paused(), mode=cfg.mode,
                       window=f"{cfg.call_start:%H:%M}-{cfg.call_end:%H:%M}")

    @bp.get("/api/dashboard/calls")
    def calls():
        limit = min(int(request.args.get("limit", 50) or 50), 500)
        rows = db.q(CALL_SQL + "ORDER BY c.placed_at DESC LIMIT ?", (limit,))
        return jsonify(calls=[_call_row(cfg, c) for c in rows])

    @bp.get("/api/dashboard/call/<call_id>")
    def call_detail(call_id):
        c = db.one(CALL_SQL + "WHERE c.call_id=?", (call_id,))
        if not c:
            return jsonify(error="not found"), 404
        lines = [dict(l) for l in db.q("SELECT role, text, at FROM live_lines WHERE call_id=? ORDER BY id", (call_id,))]
        meeting = db.one("SELECT * FROM meetings WHERE call_id=? ORDER BY created_at DESC LIMIT 1", (call_id,))
        return jsonify(dict(_call_row(cfg, c), transcript=c["transcript"] or "", lines=lines,
                            recording_url=c["recording_url"] or "", interest=c["interest"] or "",
                            decision_maker=c["decision_maker"] or "", timeline=c["timeline"] or "",
                            budget=c["budget"] or "", pain_points=c["pain_points"] or "",
                            objections=c["objections"] or "", referral=c["referral"] or "",
                            current_tools=c["current_tools"] or "", email=c["email"] or "",
                            ended_reason=c["ended_reason"] or "", cost=c["cost"],
                            meeting_status=meeting["status"] if meeting else "",
                            tools=[t["name"] for t in db.q("SELECT name FROM tool_events WHERE call_id=?", (call_id,))]))

    @bp.get("/api/dashboard/leads")
    def leads():
        q = (request.args.get("q") or "").strip().lower()
        status = (request.args.get("status") or "").strip()
        grade = (request.args.get("grade") or "").strip()
        sql = ("SELECT l.*, (SELECT outcome FROM calls WHERE phone=l.phone ORDER BY placed_at DESC LIMIT 1) last_outcome,"
               " (SELECT placed_at FROM calls WHERE phone=l.phone ORDER BY placed_at DESC LIMIT 1) last_call,"
               " (SELECT COUNT(*) FROM calls WHERE phone=l.phone AND direction='outbound') attempts,"
               " (SELECT start_at FROM meetings WHERE phone=l.phone AND status='booked' ORDER BY start_at DESC LIMIT 1)"
               " meeting_at FROM leads l WHERE 1=1")
        args = []
        if q:
            sql += " AND (LOWER(l.first_name||' '||l.last_name||' '||l.company||' '||l.title||' '||l.email||' '||l.phone) LIKE ?)"
            args.append(f"%{q}%")
        if status:
            sql += " AND l.status=?"
            args.append(status)
        if grade:
            sql += " AND l.grade=?"
            args.append(grade)
        sql += " ORDER BY COALESCE(l.score,-1) DESC, l.updated_at DESC LIMIT 500"
        out = []
        for l in db.q(sql, args):
            nxt = ""
            if l["meeting_at"] and parse_iso(l["meeting_at"]) > now_fn():
                nxt = "Meeting " + _local(cfg, l["meeting_at"])
            elif l["status"] == "callback" and l["callback_at"]:
                nxt = "Callback " + _local(cfg, l["callback_at"])
            elif l["status"] in ("new", "retry"):
                nxt = "In the call queue" if (l["consent"] == "yes" or cfg.mode == "cold") else "Waiting for consent"
            out.append({"phone": l["phone"], "name": _name(l), "company": l["company"] or "", "title": l["title"] or "",
                        "email": l["email"] or "", "status": l["status"], "note": l["status_note"] or "",
                        "grade": l["grade"] or "", "score": l["score"], "consent": l["consent"],
                        "last_outcome": OUTCOME_LABEL.get(l["last_outcome"], l["last_outcome"] or ""),
                        "last_call": _local(cfg, l["last_call"]), "attempts": l["attempts"], "next": nxt})
        return jsonify(leads=out)

    @bp.post("/api/dashboard/pause")
    def pause():
        reason = _s((request.get_json(silent=True) or {}).get("reason"), 100) or "paused from dashboard"
        db.set_setting("paused", reason)
        return jsonify(paused=reason)

    @bp.post("/api/dashboard/resume")
    def resume():
        db.set_setting("paused", "")
        return jsonify(paused="")

    return bp
