"""Tool calls during a call, inbound call setup, and end-of-call reports."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta

from . import calendar as cal
from .alerts import queue_alert
from .assistant import build_assistant, call_variables, substitute
from .config import Config
from .db import DB, iso, parse_iso
from .prospect import can_email, queue_prospect
from .rules import check_callback_time, next_open_time
from .scoring import score_call

NOT_CONNECTED = {"no_answer", "busy", "voicemail", "failed"}
OUTCOMES = {"meeting_booked", "transferred", "interested_send_info", "callback_requested", "not_interested",
            "not_right_person", "do_not_call", "other"}
INTEREST = {"hot", "warm", "cold", "none"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

OUTCOME_LABEL = {
    "meeting_booked": "Meeting booked",
    "transferred": "Transferred to you live",
    "interested_send_info": "Interested, wants info by email",
    "callback_requested": "Asked for a callback",
    "not_interested": "Not interested",
    "not_right_person": "Not the right person",
    "do_not_call": "Asked not to be called",
    "other": "Needs review",
    "no_answer": "No answer",
    "busy": "Busy",
    "voicemail": "Voicemail",
    "failed": "Call failed",
}


def _s(v, limit: int = 2000) -> str:
    if v is None:
        return ""
    if not isinstance(v, str):
        v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
    return v.strip()[:limit]


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def call_id_of(msg: dict) -> str:
    return _s(_d(msg.get("call")).get("id"), 200)


def number_of(msg: dict) -> str:
    for src in (msg.get("customer"), _d(msg.get("call")).get("customer")):
        if isinstance(src, dict) and src.get("number"):
            return _s(src["number"], 40)
    return ""


def call_type_of(msg: dict) -> str:
    return _s(_d(msg.get("call")).get("type"), 60)


def user_spoke(msg: dict) -> bool:
    art = _d(msg.get("artifact"))
    msgs = art.get("messages") or msg.get("messages") or []
    if isinstance(msgs, list) and msgs:
        return any(isinstance(m, dict) and m.get("role") == "user" and _s(m.get("message") or m.get("content"))
                   for m in msgs)
    transcript = _s(art.get("transcript") or msg.get("transcript"), 100000)
    return bool(re.search(r"^\s*(user|customer)\s*:", transcript, re.IGNORECASE | re.MULTILINE))


def classify_ended_reason(reason: str, spoke: bool) -> str | None:
    """A not-connected outcome, 'transferred', or None if a normal conversation happened."""
    r = (reason or "").lower()
    if "forwarded" in r or "transfer" in r:
        return "transferred" if spoke else "failed"
    if "voicemail" in r:
        return "voicemail"
    if "busy" in r:
        return "busy"
    if "did-not-answer" in r or "no-answer" in r or "not-answer" in r:
        return "no_answer"
    if r.startswith("call.start.error") or "fault" in r or "failed" in r or "error" in r:
        # an error after a real conversation started is treated as a conversation (sent for review)
        return "failed" if not spoke else None
    if not spoke:
        return "no_answer"
    return None


def structured_data(msg: dict) -> dict:
    sd = _d(msg.get("analysis")).get("structuredData")
    if isinstance(sd, str):
        try:
            sd = json.loads(sd)
        except ValueError:
            sd = None
    if isinstance(sd, dict) and sd:
        return sd
    outs = _d(msg.get("artifact")).get("structuredOutputs")
    if isinstance(outs, dict):
        for v in outs.values():
            if isinstance(v, dict) and isinstance(v.get("result"), dict) and "outcome" in v["result"]:
                return v["result"]
    return {}


def summary_of(msg: dict) -> str:
    return _s(_d(msg.get("analysis")).get("summary") or msg.get("summary"), 4000)


def recording_of(msg: dict) -> str:
    art = _d(msg.get("artifact"))
    url = art.get("recordingUrl") or msg.get("recordingUrl") or ""
    rec = art.get("recording")
    if not url and isinstance(rec, dict):
        url = rec.get("url") or _d(rec.get("mono")).get("combinedUrl") or ""
    return _s(url, 1000)


def duration_of(msg: dict) -> int | None:
    if isinstance(msg.get("durationSeconds"), (int, float)):
        return int(round(msg["durationSeconds"]))
    a, b = parse_iso(msg.get("startedAt")), parse_iso(msg.get("endedAt"))
    if a and b and b >= a:
        return int((b - a).total_seconds())
    return None


def _clean_email(v) -> str:
    e = _s(v, 200).lower().replace(" ", "").replace("(at)", "@").replace("[at]", "@")
    e = e.rstrip(".")
    return e if EMAIL_RE.match(e) else ""


def resolve_lead_phone(db: DB, msg: dict) -> tuple[str, str]:
    """(call_id, phone): by our call record first, then by the number in the message."""
    call_id = call_id_of(msg)
    if call_id:
        row = db.get_call(call_id)
        if row and row["phone"]:
            return call_id, row["phone"]
    return call_id, number_of(msg)


# ------------------------------------------------------------------ meetings
def _cancel_meetings(db: DB, cfg: Config, phone: str, now: datetime, reason: str, lead=None) -> int:
    rows = db.q("SELECT * FROM meetings WHERE phone=? AND status='booked' AND start_at>?", (phone, iso(now)))
    for m in rows:
        seq = (m["sequence"] or 0) + 1
        db.x("UPDATE meetings SET status='cancelled', sequence=? WHERE uid=?", (seq, m["uid"]))
        start, end = parse_iso(m["start_at"]), parse_iso(m["end_at"])
        when = cal.describe(start, cfg, cfg.tz_for(phone))
        ics = cal.build_ics(m["uid"], start, end, _summary(lead), "Cancelled", cfg.meeting_link, cfg.organizer_name,
                            cfg.organizer_email, _name(lead), m["email"], "CANCEL", seq, now)
        to = [m["email"]] if can_email(db, cfg, "", m["email"]) and reason != "do_not_call" else []
        recipients = to or list(cfg.email_to)
        cc = list(cfg.email_to) if to else []
        queue_prospect(db, cfg, "meeting_cancelled", f"cancel:{m['uid']}:{seq}", recipients, cc,
                       {"first_name": (lead["first_name"] if lead else ""), "company": _company(lead),
                        "when": when}, now, ics, "CANCEL")
    return len(rows)


def _name(lead) -> str:
    return f"{lead['first_name']} {lead['last_name']}".strip() if lead else ""


def _company(lead) -> str:
    from .openings import spoken_company
    return spoken_company(lead["company"]) if lead and lead["company"] else ""


def _summary(lead) -> str:
    company = _company(lead) or "intro"
    return f"KNOTiC Labs x {company}"


# ------------------------------------------------------------------ tools
def handle_tool_calls(db: DB, cfg: Config, msg: dict, now: datetime, feed=None) -> list[dict]:
    call_id, phone = resolve_lead_phone(db, msg)
    lead = db.get_lead(phone) if phone else None
    lead_tz = cfg.tz_for(phone) if phone else cfg.tz
    items = msg.get("toolCallList") or msg.get("toolCalls") or []
    results = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        tc_id = _s(item.get("id"), 200)
        fn = _d(item.get("function"))
        name = _s(fn.get("name") or item.get("name"), 100)
        args = fn.get("arguments", item.get("arguments", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if tc_id:
            prev = db.one("SELECT result FROM tool_events WHERE tool_call_id=?", (tc_id,))
            if prev:                     # same tool call delivered again: same answer, no repeat side effects
                results.append({"toolCallId": tc_id, "result": prev["result"]})
                continue

        if name == "mark_do_not_call":
            reason = _s(args.get("reason"), 300) or "asked not to be called"
            if phone:
                db.add_dnc(phone, reason, "caller request on call", now)
                _cancel_meetings(db, cfg, phone, now, "do_not_call", lead)
                result = ("Done. This number will not be called again. Apologise briefly, "
                          "say goodbye and end the call.")
            else:
                result = "Noted. Apologise briefly, say goodbye and end the call."

        elif name == "check_availability":
            day = None
            if _s(args.get("day")):
                try:
                    day = date.fromisoformat(_s(args.get("day"))[:10])
                except ValueError:
                    day = None
            part = _s(args.get("part_of_day")).lower()
            part = part if part in ("morning", "afternoon") else ""
            f = feed or cal.feed_for(cfg)
            slots = cal.free_slots(db, cfg, now, day, part, 3, f)
            note = ""
            if day and not slots:
                slots = cal.free_slots(db, cfg, now, None, part, 3, f)
                note = "Nothing is free that day. "
            if cfg.calendar_ics_url and f.last_error and f._text is None:
                queue_alert(db, cfg, "Calendar feed unreachable",
                            f"The agent could not read your calendar ({f.last_error}). Meetings it books may clash "
                            "with your other events until this is fixed. Check CALENDAR_ICS_URL.", now, "calendar")
            if not slots:
                result = ("No free times in the next days. Offer to have the founder email them with times, "
                          "and call send_info.")
            else:
                listed = "; ".join(f"{i + 1}) {cal.spoken(s, cfg, lead_tz)} [slot id {s.isoformat()}]"
                                   for i, s in enumerate(slots))
                result = f"{note}Free times: {listed}. Offer two of these exactly as written, without the slot ids."

        elif name == "book_meeting":
            slot = cal.parse_slot(_s(args.get("slot_id"), 60), cfg)
            email = _clean_email(args.get("email")) or (lead["email"] if lead and lead["email"] else "")
            if slot is None:
                result = "Call check_availability first, then book with one of the slot ids it returns."
            elif not email:
                result = "Ask for the best email address for the calendar invite, then call book_meeting again with it."
            else:
                why = cal.validate_slot(db, cfg, slot, now, feed or cal.feed_for(cfg))
                if why:
                    alts = cal.free_slots(db, cfg, now, None, "", 2, feed or cal.feed_for(cfg))
                    alt_txt = "; ".join(f"{cal.spoken(s, cfg, lead_tz)} [slot id {s.isoformat()}]" for s in alts)
                    result = (f"That time can't be booked ({why}). Apologise and offer: {alt_txt}."
                              if alts else f"That time can't be booked ({why}). Offer to email them times instead.")
                else:
                    _cancel_meetings(db, cfg, phone, now, "rescheduled", lead)      # one active meeting per lead
                    uid = cal.new_uid()
                    end = slot + timedelta(minutes=cfg.meeting_minutes)
                    notes = _s(args.get("notes"), 300)
                    db.x("INSERT INTO meetings (uid, phone, call_id, start_at, end_at, email, notes, status, sequence,"
                         " created_at) VALUES (?,?,?,?,?,?,?, 'booked', 0, ?)",
                         (uid, phone, call_id, iso(slot), iso(end), email, notes, iso(now)))
                    when = cal.describe(slot, cfg, lead_tz)
                    desc = f"Intro call with {cfg.organizer_name} (KNOTiC Labs). {notes}".strip()
                    if cfg.meeting_link:
                        desc += f"\nJoin: {cfg.meeting_link}"
                    ics = cal.build_ics(uid, slot, end, _summary(lead), desc, cfg.meeting_link, cfg.organizer_name,
                                        cfg.organizer_email, _name(lead), email, "REQUEST", 0, now)
                    topic = notes[:1].lower() + notes[1:] if notes[1:2].islower() else notes
                    vals = {"first_name": lead["first_name"] if lead else "", "company": _company(lead),
                            "when": when, "topic": topic}
                    if can_email(db, cfg, phone, email):
                        queue_prospect(db, cfg, "meeting_confirmation", f"invite:{uid}", [email], list(cfg.email_to),
                                       vals, now, ics, "REQUEST")
                        sent = f"The calendar invite is being sent to {email}."
                    else:
                        queue_prospect(db, cfg, "meeting_confirmation", f"invite:{uid}", list(cfg.email_to), [],
                                       vals, now, ics, "REQUEST")
                        sent = f"{cfg.organizer_name.split()[0]} will send the invite to {email}."
                    result = (f"Booked for {cal.spoken(slot, cfg, lead_tz)}. {sent} Read the time back to them, "
                              "thank them, and end the call.")

        elif name == "schedule_callback":
            raw = _s(args.get("local_time"), 40)
            when = None
            try:
                when = datetime.fromisoformat(raw.replace(" ", "T", 1))
                when = when.replace(tzinfo=lead_tz) if when.tzinfo is None else when
            except ValueError:
                when = None
            if when is None:
                result = "Ask for the day and time again, then call schedule_callback with format YYYY-MM-DDTHH:MM."
            elif not phone:
                result = "Noted. Say the founder will reach out, thank them, and end the call."
            else:
                ok, why, alt = check_callback_time(cfg, when, now, phone)
                if ok:
                    if lead is None:
                        db.upsert_lead({"phone": phone, "consent": "yes", "consent_source": "asked for a callback"}, now)
                    db.x("UPDATE leads SET callback_at=?, callback_tries=0 WHERE phone=?", (iso(when), phone))
                    loc = when.astimezone(lead_tz)
                    result = (f"Callback set for {loc:%A %d %B at %I:%M %p} their time. Confirm this to them, "
                              "thank them, and end the call.")
                else:
                    if alt:
                        loc = alt.astimezone(lead_tz)
                        result = (f"That time is not possible ({why}). Suggest {loc:%A %d %B at %I:%M %p} instead "
                                  f"(local_time {loc:%Y-%m-%dT%H:%M}) and call schedule_callback again if they agree.")
                    else:
                        result = f"That time is not possible ({why}). Ask for a time within the next few weeks."

        elif name == "send_info":
            email = _clean_email(args.get("email")) or (lead["email"] if lead and lead["email"] else "")
            topic = _s(args.get("topic"), 200)
            if not email:
                result = "Ask which email address to send the details to, then call send_info again."
            else:
                if can_email(db, cfg, phone, email):
                    services = _services()
                    queue_prospect(db, cfg, "info", f"info:{call_id or phone}:{email}", [email], [],
                                   {"first_name": lead["first_name"] if lead else "",
                                    "company": _company(lead),
                                    "topic_phrase": f" of {topic}" if topic else "", "services": services}, now)
                    result = f"Done. The details are being emailed to {email}. Confirm this to them."
                else:
                    result = f"Noted. {cfg.organizer_name.split()[0]} will email the details to {email}. Confirm this to them."
        else:
            result = "That action is not available. Continue the conversation without it."

        if tc_id:
            db.add_tool_event(tc_id, call_id, phone, name, args, result, now)
        results.append({"toolCallId": tc_id, "result": result})
    return results


def _services() -> str:
    from .config import ROOT
    return (ROOT / "agent" / "services.md").read_text(encoding="utf-8").strip()


# ------------------------------------------------------------------ inbound
def handle_assistant_request(db: DB, cfg: Config, msg: dict, now: datetime) -> dict:
    """Someone called our number. Answer with an assistant that knows who they are."""
    phone = number_of(msg)
    call_id = call_id_of(msg)
    if not cfg.inbound_enabled:
        if cfg.transfer_number:
            return {"destination": {"type": "number", "number": cfg.transfer_number}}
        return {"error": "Sorry, this line is not taking calls right now. Please email us at knotic dot co."}
    lead = db.get_lead(phone) if phone else None
    if lead:
        v = call_variables(lead, "inbound", cfg, now)
        if db.is_dnc(phone):
            v["call_context"] += (" IMPORTANT: they previously asked not to be called by us. Do not pitch. "
                                  "Politely help with whatever they are calling about.")
        first = "inbound_known"
    else:
        fake = {"phone": phone or "", "first_name": "", "last_name": "", "company": "", "title": "",
                "notes": "", "consent_source": ""}
        v = call_variables(fake, "inbound", cfg, now)
        v.update(contact_name="a caller we don't have on record yet", company="their company",
                 call_context="Unknown caller dialled KNOTiC's number, maybe returning a missed call. Find out their "
                              "name, company and what prompted the call, then help.")
        first = "inbound_unknown"
        if phone:
            db.upsert_lead({"phone": phone, "consent": "yes", "consent_source": "called KNOTiC's number"}, now)
            db.set_status(phone, "inbound", "called us", now)
    if call_id:
        db.add_call(call_id, phone, now, "inbound", "inbound")
    return {"assistant": substitute(build_assistant(cfg, first_message=first), v)}


# ------------------------------------------------------------------ end of call
def handle_end_of_call(db: DB, cfg: Config, msg: dict, now: datetime) -> dict | None:
    """Store the report. Returns a dict describing the call for emailing, or None if it was a duplicate."""
    call_id, phone = resolve_lead_phone(db, msg)
    if not call_id:
        call_id = f"unknown-{iso(now)}-{phone or 'nonumber'}"
    existing = db.get_call(call_id)
    if existing and existing["report_received_at"]:
        return None   # duplicate delivery
    if not existing:
        ctype = call_type_of(msg).lower()
        direction = "inbound" if "inbound" in ctype else "manual"   # dashboard/test calls don't count as attempts
        db.add_call(call_id, phone, parse_iso(msg.get("startedAt")) or now, direction, direction)
    call = db.get_call(call_id)

    art = _d(msg.get("artifact"))
    ended = _s(msg.get("endedReason"), 200)
    spoke = user_spoke(msg)
    sd = structured_data(msg)
    tools = {r["name"]: json.loads(r["args_json"] or "{}") for r in db.tool_events_for(call_id)}
    meeting = db.one("SELECT * FROM meetings WHERE call_id=? AND status='booked' ORDER BY created_at DESC LIMIT 1",
                     (call_id,))

    outcome = classify_ended_reason(ended, spoke)
    if outcome is None:
        outcome = _s(sd.get("outcome"), 50).lower()
        if outcome not in OUTCOMES:
            outcome = "other"
    if "mark_do_not_call" in tools or (phone and db.is_dnc(phone) and call["direction"] == "outbound"):
        outcome = "do_not_call"
    elif meeting and outcome not in NOT_CONNECTED:
        outcome = "meeting_booked"
    elif outcome == "transferred":
        pass
    elif "send_info" in tools and outcome in {"other", "not_interested"}:
        outcome = "interested_send_info"
    elif outcome == "meeting_booked" and not meeting:
        outcome = "other"           # the AI thinks a meeting was booked but none was: Abdul should check
    lead_row = db.get_lead(phone) if phone else None
    if outcome == "other" and lead_row and lead_row["callback_at"] and "schedule_callback" in tools:
        outcome = "callback_requested"

    interest = _s(sd.get("interest_level"), 20).lower()
    if interest not in INTEREST:
        interest = {"meeting_booked": "hot", "transferred": "hot", "interested_send_info": "warm",
                    "callback_requested": "warm"}.get(outcome, "")
    if outcome in NOT_CONNECTED:
        interest = ""
    if outcome == "do_not_call":
        interest = "none"

    def enum(key, allowed):
        v = _s(sd.get(key), 40).lower()
        return v if v in allowed else ("" if outcome in NOT_CONNECTED else "unknown")
    decision = enum("decision_maker", {"yes", "no", "unknown"})
    timeline = enum("timeline", {"now", "1-3 months", "3-6 months", "later", "unknown"})
    budget = enum("budget", {"has budget", "exploring", "no budget", "unknown"})
    pain = _s(sd.get("pain_points"), 1000)
    score, grade = (None, "")
    if outcome not in NOT_CONNECTED:
        score, grade, _ = score_call(outcome, interest, decision, timeline, budget, pain)

    meeting_time = ""
    if meeting:
        meeting_time = cal.describe(parse_iso(meeting["start_at"]), cfg, cfg.tz_for(phone))
    callback_time = _s(sd.get("callback_time"), 200)
    if lead_row and lead_row["callback_at"] and outcome == "callback_requested":
        cb = parse_iso(lead_row["callback_at"])
        callback_time = f"{cb.astimezone(cfg.tz_for(phone)):%a %d %b, %I:%M %p} their time (scheduled)"

    fields = dict(
        state="ended", ended_reason=ended, outcome=outcome, interest=interest,
        summary=summary_of(msg), next_step=_s(sd.get("next_step"), 500),
        meeting_time=meeting_time, callback_time=callback_time,
        referral=_s(sd.get("referral"), 300), pain_points=pain, objections=_s(sd.get("objections"), 1000),
        transcript=_s(art.get("transcript") or msg.get("transcript"), 60000),
        recording_url=recording_of(msg), duration_s=duration_of(msg),
        cost=float(msg["cost"]) if isinstance(msg.get("cost"), (int, float)) else None,
        structured_json=json.dumps(sd, ensure_ascii=False)[:20000] if sd else "",
        decision_maker=decision, timeline=timeline, budget=budget,
        current_tools=_s(sd.get("current_tools"), 300), agent_issues=_s(sd.get("agent_issues"), 1000),
        score=score, grade=grade, report_received_at=iso(now),
    )
    db.update_call(call_id, **fields)

    lead = db.get_lead(phone) if phone else None
    if lead:
        # details learned from an unknown inbound caller
        updates = {k: _s(sd.get(src), 120) for k, src in (("first_name", "caller_name"), ("company", "caller_company"))
                   if _s(sd.get(src)) and not lead[k]}
        if "first_name" in updates and " " in updates["first_name"]:
            updates["first_name"], updates["last_name"] = updates["first_name"].split(" ", 1)
        em = _clean_email(sd.get("caller_email"))
        if em and not lead["email"]:
            updates["email"] = em
        if updates:
            db.x(f"UPDATE leads SET {', '.join(k + '=?' for k in updates)} WHERE phone=?", [*updates.values(), phone])
        if score is not None:
            db.x("UPDATE leads SET score=?, grade=? WHERE phone=?", (score, grade, phone))
        _move_lead(db, cfg, lead, call, outcome, now)
        lead = db.get_lead(phone)

        if (outcome == "voicemail" and cfg.followup_on_voicemail and call["direction"] == "outbound"
                and can_email(db, cfg, phone, lead["email"])):
            queue_prospect(db, cfg, "voicemail", f"voicemail:{phone}", [lead["email"]], [],
                           {"first_name": lead["first_name"], "company": _company(lead)}, now)
    if call["direction"] == "outbound" and outcome == "failed":
        _maybe_auto_pause(db, cfg, now)

    report = dict(fields)
    report.update(call_id=call_id, phone=phone, tools=tools, placed_at=call["placed_at"],
                  direction=call["direction"], purpose=call["purpose"], lead=dict(lead) if lead else None,
                  meeting_email=meeting["email"] if meeting else "")
    return report


def _move_lead(db: DB, cfg: Config, lead, call, outcome: str, now: datetime) -> None:
    phone = lead["phone"]
    if outcome == "do_not_call":
        if not db.is_dnc(phone):
            db.add_dnc(phone, "asked not to be called (from call report)", "call report", now)
        _cancel_meetings(db, cfg, phone, now, "do_not_call", lead)
        return
    if outcome in NOT_CONNECTED:
        if call["direction"] != "outbound":
            return                                   # a missed inbound call changes nothing
        if call["purpose"] == "callback":
            if (lead["callback_tries"] or 0) < cfg.callback_max_tries:
                nxt = next_open_time(cfg, parse_iso(lead["callback_at"]) or now, phone)
                db.x("UPDATE leads SET callback_at=? WHERE phone=?", (iso(nxt), phone))
                db.set_status(phone, "callback", f"missed callback; trying again {nxt.astimezone(cfg.tz_for(phone)):%a %d %b %H:%M}", now)
            else:
                db.set_status(phone, "review", "missed the requested callback twice; follow up by email", now)
        elif db.attempts_total(phone) >= cfg.max_attempts_total:
            db.set_status(phone, "exhausted", f"no conversation after {cfg.max_attempts_total} attempts", now)
        else:
            db.set_status(phone, "retry", OUTCOME_LABEL[outcome], now)
        return
    if outcome == "callback_requested":
        cb = parse_iso(lead["callback_at"])
        if cb and cb > now:
            db.set_status(phone, "callback", f"callback {cb.astimezone(cfg.tz_for(phone)):%a %d %b %H:%M}", now)
        else:
            db.x("UPDATE leads SET callback_at=NULL WHERE phone=?", (phone,))
            db.set_status(phone, "callback", "callback asked for but no time agreed; Abdul to arrange", now)
        return
    if outcome == "other":
        db.set_status(phone, "review", "conversation happened but the result is unclear", now)
        return
    db.set_status(phone, "done", OUTCOME_LABEL[outcome], now)


def _maybe_auto_pause(db: DB, cfg: Config, now: datetime) -> None:
    n = cfg.auto_pause_after_failures
    if n <= 0 or db.paused():
        return
    rows = db.q("SELECT outcome FROM calls WHERE direction='outbound' AND report_received_at IS NOT NULL "
                "ORDER BY report_received_at DESC, rowid DESC LIMIT ?", (n,))
    if len(rows) == n and all(r["outcome"] == "failed" for r in rows):
        reason = f"auto-paused after {n} failed calls in a row"
        db.set_setting("paused", reason)
        queue_alert(db, cfg, "Calling paused automatically",
                    f"The last {n} calls all failed to connect. Your number may be blocked or flagged as spam, "
                    "or the phone provider may have a problem. Check the Vapi call logs, then run "
                    "`python -m callagent resume`.", now, "autopause")
