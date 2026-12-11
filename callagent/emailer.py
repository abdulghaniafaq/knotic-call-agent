"""Email reports: one per call, plus a daily digest. Emails go through an outbox so none are lost."""
from __future__ import annotations

import html
import json
import smtplib
import ssl
import threading
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .config import Config
from .db import DB, iso, parse_iso, utcnow
from .reports import NOT_CONNECTED, OUTCOME_LABEL
from .stats import funnel, lines as stat_lines

MAX_TRANSCRIPT = 6000
MAX_SEND_ATTEMPTS = 6


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def _local(cfg: Config, s: str | None) -> str:
    dt = parse_iso(s)
    return dt.astimezone(cfg.tz).strftime("%a %d %b %Y, %I:%M %p") if dt else ""


def _dur(sec) -> str:
    if sec is None:
        return ""
    return f"{sec // 60}m {sec % 60:02d}s"


def should_email(cfg: Config, outcome: str, direction: str = "outbound") -> bool:
    if cfg.email_per_call == "none":
        return False
    if outcome in {"meeting_booked", "do_not_call", "transferred"}:
        return True
    if direction == "inbound" and outcome in NOT_CONNECTED:
        return True          # someone tried to call us and we missed them: always worth knowing
    if cfg.email_per_call == "connected" and outcome in NOT_CONNECTED:
        return False
    return True


def render_call(cfg: Config, rep: dict) -> tuple[str, str, str]:
    lead = rep.get("lead") or {}
    name = f"{lead.get('first_name') or ''} {lead.get('last_name') or ''}".strip() or rep.get("phone") or "Unknown caller"
    company = lead.get("company") or ""
    label = OUTCOME_LABEL.get(rep["outcome"], rep["outcome"])
    if rep.get("direction") == "inbound":
        label = ("Missed incoming call" if rep["outcome"] in NOT_CONNECTED else f"Incoming call: {label}")
    hot = rep.get("grade") == "A" or rep["outcome"] == "transferred"
    subject = ("[AI Call] HOT LEAD: " if hot else "[AI Call] ") + f"{label}: {name}" + (f", {company}" if company else "")
    subject = subject.replace("\r", " ").replace("\n", " ")[:200]

    tools = rep.get("tools") or {}
    rows = [
        ("Outcome", label),
        ("Lead score", f"{rep['score']}/100 (grade {rep['grade']})" if rep.get("score") is not None else ""),
        ("Interest", (rep.get("interest") or "").capitalize()),
        ("Meeting", rep.get("meeting_time")),
        ("Invite sent to", rep.get("meeting_email")),
        ("Callback", rep.get("callback_time")),
        ("Send info to", (tools.get("send_info") or {}).get("email") or (lead.get("email") if "send_info" in tools else "")),
        ("Next step", rep.get("next_step")),
        ("Decision maker", rep.get("decision_maker") if rep.get("decision_maker") not in ("", "unknown") else ""),
        ("Timeline", rep.get("timeline") if rep.get("timeline") not in ("", "unknown") else ""),
        ("Budget", rep.get("budget") if rep.get("budget") not in ("", "unknown") else ""),
        ("What they said is painful", rep.get("pain_points")),
        ("Tools they use", rep.get("current_tools")),
        ("Objections", rep.get("objections")),
        ("Referred to", rep.get("referral")),
        ("AI mistakes to check", rep.get("agent_issues")),
        ("Contact", name),
        ("Title", lead.get("title")),
        ("Company", company),
        ("Phone", rep.get("phone")),
        ("Email on file", lead.get("email")),
        ("Called" if rep.get("direction") != "inbound" else "They called", _local(cfg, rep.get("placed_at"))),
        ("Duration", _dur(rep.get("duration_s"))),
        ("Ended because", rep.get("ended_reason")),
        ("Recording", rep.get("recording_url")),
        ("Vapi call id", rep.get("call_id")),
    ]
    rows = [(k, v) for k, v in rows if v]

    transcript = rep.get("transcript") or ""
    cut = len(transcript) > MAX_TRANSCRIPT
    transcript = transcript[:MAX_TRANSCRIPT] + ("\n... (transcript cut; full text in the Vapi dashboard)" if cut else "")
    summary = rep.get("summary") or "No summary was produced for this call."

    text = "\n".join([subject, "", *[f"{k}: {v}" for k, v in rows], "", "Summary:", summary, "",
                      "Transcript:", transcript or "(none)"])
    table = "".join(
        f"<tr><td style='padding:4px 12px 4px 0;color:#555;vertical-align:top'>{_e(k)}</td>"
        f"<td style='padding:4px 0'>{_link(v) if k == 'Recording' else _e(v)}</td></tr>" for k, v in rows)
    body = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'>"
            f"<h2 style='margin:0 0 12px'>{_e(label)}: {_e(name)}</h2>"
            f"<table style='border-collapse:collapse'>{table}</table>"
            f"<h3>Summary</h3><p>{_e(summary)}</p>"
            f"<h3>Transcript</h3><pre style='white-space:pre-wrap;font-family:inherit;background:#f6f6f6;"
            f"padding:12px'>{_e(transcript or '(none)')}</pre></div>")
    return subject, text, body


def _link(url: str) -> str:
    if str(url).startswith("https://"):
        return f"<a href='{_e(url)}'>Listen to recording</a>"
    return _e(url)


def queue_call_email(db: DB, cfg: Config, rep: dict, now: datetime) -> bool:
    if not should_email(cfg, rep["outcome"], rep.get("direction", "outbound")):
        return False
    subject, text, body = render_call(cfg, rep)
    return db.queue_email("call", f"call:{rep['call_id']}", subject, text, body, now)


def build_digest(db: DB, cfg: Config, day) -> tuple[str, str, str, int]:
    tz = cfg.tz
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    end = start + timedelta(days=1)
    calls = db.q("SELECT c.*, l.first_name, l.last_name, l.company, l.title, l.email FROM calls c "
                 "LEFT JOIN leads l ON l.phone=c.phone WHERE c.placed_at>=? AND c.placed_at<? "
                 "ORDER BY c.placed_at", (iso(start), iso(end)))
    counts: dict[str, int] = {}
    for c in calls:
        key = c["outcome"] or ("awaiting report" if c["state"] == "placed" else c["state"])
        counts[key] = counts.get(key, 0) + 1
    actions = [c for c in calls if c["outcome"] in
               {"meeting_booked", "transferred", "interested_send_info", "callback_requested", "not_right_person",
                "other"} or c["agent_issues"]]
    upcoming = db.q("SELECT m.*, l.first_name, l.last_name, l.company FROM meetings m LEFT JOIN leads l ON "
                    "l.phone=m.phone WHERE m.status='booked' AND m.start_at>=? ORDER BY m.start_at LIMIT 20", (iso(start),))
    due_cb = db.q("SELECT * FROM leads WHERE status='callback' AND callback_at IS NOT NULL ORDER BY callback_at LIMIT 20")
    pending = db.one("SELECT COUNT(*) c FROM leads WHERE status IN ('new','retry')")["c"]
    dnc_today = db.one("SELECT COUNT(*) c FROM dnc WHERE added_at>=? AND added_at<?", (iso(start), iso(end)))["c"]
    week = funnel(db, start - timedelta(days=6), end)
    paused = db.paused()

    subject = f"[AI Call] Daily report {day:%a %d %b %Y}: {len(calls)} call(s)"
    if counts.get("meeting_booked"):
        subject += f", {counts['meeting_booked']} meeting(s) booked"
    if paused:
        subject += " [CALLING PAUSED]"

    def nm(c):
        return (f"{c['first_name'] or ''} {c['last_name'] or ''}".strip() or c["phone"] or "?") + \
               (f" ({c['company']})" if c["company"] else "")

    def detail(c):
        bits = [c["meeting_time"] or c["callback_time"] or c["referral"] or c["next_step"] or ""]
        if c["grade"]:
            bits.append(f"grade {c['grade']}")
        if c["agent_issues"]:
            bits.append(f"AI issue: {c['agent_issues']}")
        return " | ".join(b for b in bits if b)

    def label(c):
        base = OUTCOME_LABEL.get(c["outcome"], c["outcome"] or "awaiting report")
        return ("Incoming: " + base) if c["direction"] == "inbound" else base

    lines = [subject, ""]
    if paused:
        lines += [f"CALLING IS PAUSED: {paused}. Run `python -m callagent resume` once fixed.", ""]
    if not calls:
        lines.append("No calls were placed today.")
    for k, v in sorted(counts.items(), key=lambda kv: -kv[1]):
        lines.append(f"{OUTCOME_LABEL.get(k, k.capitalize())}: {v}")
    if actions:
        lines += ["", "Your action items:"]
        lines += [f"- {label(c)}: {nm(c)} {detail(c)}".rstrip() for c in actions]
    if upcoming:
        lines += ["", "Upcoming meetings:"]
        lines += [f"- {_local(cfg, m['start_at'])}: {(m['first_name'] or '')} {(m['last_name'] or '')} "
                  f"({m['company'] or m['email']})" for m in upcoming]
    if due_cb:
        lines += ["", "Scheduled callbacks:"]
        lines += [f"- {_local(cfg, l['callback_at'])}: {l['first_name'] or l['phone']} ({l['company'] or ''})" for l in due_cb]
    lines += ["", f"Leads still waiting to be called: {pending}", f"Added to do-not-call today: {dnc_today}",
              "", "Last 7 days:", *[f"  {x}" for x in stat_lines(week)]]
    if calls:
        lines += ["", "All calls today:"]
        lines += [f"- {_local(cfg, c['placed_at'])}  {nm(c)}  {label(c)}" for c in calls]
    text = "\n".join(lines)

    def row(c):
        return (f"<tr><td style='padding:4px 10px 4px 0'>{_e(_local(cfg, c['placed_at']))}</td>"
                f"<td style='padding:4px 10px 4px 0'>{_e(nm(c))}</td>"
                f"<td style='padding:4px 10px 4px 0'>{_e(label(c))}</td>"
                f"<td style='padding:4px 0'>{_e(detail(c))}</td></tr>")
    body = ["<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'>",
            f"<h2>{_e(subject.replace('[AI Call] ', ''))}</h2>"]
    if paused:
        body.append(f"<p style='color:#b00020'><b>Calling is paused:</b> {_e(paused)}</p>")
    if not calls:
        body.append("<p>No calls were placed today.</p>")
    else:
        body.append("<p>" + " &middot; ".join(f"{_e(OUTCOME_LABEL.get(k, k))}: <b>{v}</b>"
                                              for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) + "</p>")
    if actions:
        body.append("<h3>Your action items</h3><ul>" + "".join(
            f"<li><b>{_e(label(c))}</b>: {_e(nm(c))} {_e(detail(c))}</li>" for c in actions) + "</ul>")
    if upcoming:
        body.append("<h3>Upcoming meetings</h3><ul>" + "".join(
            f"<li>{_e(_local(cfg, m['start_at']))}: {_e((m['first_name'] or '') + ' ' + (m['last_name'] or ''))} "
            f"({_e(m['company'] or m['email'])})</li>" for m in upcoming) + "</ul>")
    if due_cb:
        body.append("<h3>Scheduled callbacks</h3><ul>" + "".join(
            f"<li>{_e(_local(cfg, l['callback_at']))}: {_e(l['first_name'] or l['phone'])} ({_e(l['company'] or '')})</li>"
            for l in due_cb) + "</ul>")
    body.append(f"<p>Leads still waiting to be called: <b>{pending}</b><br>"
                f"Added to do-not-call today: <b>{dnc_today}</b></p>")
    body.append("<h3>Last 7 days</h3><table style='border-collapse:collapse'>" + "".join(
        f"<tr><td style='padding:2px 12px 2px 0;color:#555'>{_e(x.split(': ', 1)[0])}</td>"
        f"<td><b>{_e(x.split(': ', 1)[1])}</b></td></tr>" for x in stat_lines(week)) + "</table>")
    if calls:
        body.append("<h3>All calls today</h3><table style='border-collapse:collapse'>" + "".join(row(c) for c in calls) + "</table>")
    body.append("</div>")
    return subject, text, "".join(body), len(calls)


def queue_digest(db: DB, cfg: Config, day, now: datetime, force: bool = False) -> bool:
    subject, text, body, n = build_digest(db, cfg, day)
    if n == 0 and not cfg.digest_when_empty and not force:
        return False
    key = f"digest:{day.isoformat()}" + (f":{iso(now)}" if force else "")
    return db.queue_email("digest", key, subject, text, body, now)


# sending ----------------------------------------------------------------
def _smtp(cfg: Config):
    if cfg.smtp_port == 465:
        s = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=20, context=ssl.create_default_context())
    else:
        s = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20)
        s.ehlo()
        if s.has_extn("starttls"):
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
    if cfg.smtp_user and cfg.smtp_password:
        s.login(cfg.smtp_user, cfg.smtp_password)
    return s


def flush_outbox(db: DB, cfg: Config, now: datetime | None = None) -> tuple[int, int]:
    """Send every unsent email. Returns (sent, failed)."""
    now = now or utcnow()
    pending = db.q("SELECT * FROM outbox WHERE sent_at IS NULL AND attempts<? ORDER BY id", (MAX_SEND_ATTEMPTS,))
    if not pending:
        return 0, 0
    sent = failed = 0
    try:
        conn = _smtp(cfg)
    except Exception as e:  # SMTP down or bad login: record and try later
        for m in pending:
            db.x("UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?", (f"connect: {e}"[:500], m["id"]))
        return 0, len(pending)
    try:
        for m in pending:
            to, cc = recipients(cfg, m["to_json"])
            if not to:
                db.x("UPDATE outbox SET attempts=?, last_error='no recipient' WHERE id=?", (MAX_SEND_ATTEMPTS, m["id"]))
                failed += 1
                continue
            msg = EmailMessage()
            msg["Subject"] = m["subject"]
            sender = cfg.email_from or cfg.smtp_user or (cfg.email_to[0] if cfg.email_to else "")
            msg["From"] = f"{cfg.organizer_name} <{sender}>" if m["kind"].startswith("prospect:") else sender
            msg["To"] = ", ".join(to)
            if cc:
                msg["Cc"] = ", ".join(cc)
            msg["Date"] = formatdate(localtime=False)
            msg["Message-ID"] = make_msgid(domain="knotic-call-agent")
            msg.set_content(m["body_text"])
            msg.add_alternative(m["body_html"], subtype="html")
            if m["ics"]:
                msg.add_attachment(m["ics"], subtype="calendar", filename="invite.ics",
                                   params={"method": m["ics_method"] or "REQUEST"})
            try:
                conn.send_message(msg, to_addrs=to + cc)
                db.x("UPDATE outbox SET sent_at=?, attempts=attempts+1, last_error='' WHERE id=?", (iso(now), m["id"]))
                sent += 1
            except Exception as e:
                db.x("UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?", (str(e)[:500], m["id"]))
                failed += 1
    finally:
        try:
            conn.quit()
        except Exception:
            pass
    return sent, failed


def recipients(cfg: Config, to_json: str) -> tuple[list[str], list[str]]:
    """Outbox rows store either nothing (= internal report addresses), a list, or {"to": [...], "cc": [...]}."""
    if not to_json:
        return list(cfg.email_to), []
    try:
        data = json.loads(to_json)
    except ValueError:
        return [], []
    if isinstance(data, list):
        return [x for x in data if x], []
    if isinstance(data, dict):
        to = [x for x in data.get("to") or [] if x]
        cc = [x for x in data.get("cc") or [] if x and x not in to]
        return to, cc
    return [], []


class OutboxWorker(threading.Thread):
    def __init__(self, db: DB, cfg: Config, interval: float = 5.0):
        super().__init__(daemon=True, name="outbox")
        self.db, self.cfg, self.interval = db, cfg, interval
        self.wake = threading.Event()
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            try:
                flush_outbox(self.db, self.cfg)
            except Exception:
                pass
            self.wake.wait(self.interval)
            self.wake.clear()

    def stop(self):
        self.stop_flag.set()
        self.wake.set()
