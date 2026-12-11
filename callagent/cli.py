"""Command line: python -m callagent <command>"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from .assistant import build_assistant
from .config import Config, load_dotenv
from .db import DB, iso, parse_iso, utcnow
from .emailer import flush_outbox, queue_digest
from .leads import read_leads
from .phone import PhoneError, normalise
from .vapi_client import VapiClient, VapiError


def _now() -> datetime:
    """Current time; the automated tests can fix it with CALLAGENT_TEST_NOW."""
    fake = os.environ.get("CALLAGENT_TEST_NOW")
    return datetime.fromisoformat(fake) if fake else utcnow()


def _need(cfg: Config, purpose: str) -> None:
    probs = cfg.problems(purpose)
    if probs:
        print("Fix these settings first:", *[f"  - {p}" for p in probs], sep="\n", file=sys.stderr)
        sys.exit(2)


def cmd_import(cfg, db, a):
    p = Path(a.csv)
    if not p.exists():
        print(f"File not found: {p}", file=sys.stderr)
        return 1
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    res = read_leads(text, cfg.allowed_country_codes)
    added = updated = 0
    now = utcnow()
    for lead in res.leads:
        if db.upsert_lead(lead, now) == "added":
            added += 1
        else:
            updated += 1
    no_consent = sum(1 for l in res.leads if l["consent"] != "yes")
    dnc = sum(1 for l in res.leads if db.is_dnc(l["phone"]))
    print(f"Imported {added} new lead(s), refreshed {updated}.")
    if res.duplicates:
        print(f"Skipped {len(res.duplicates)} duplicate row(s) with the same number.")
    if res.rejected:
        print(f"Rejected {len(res.rejected)} row(s):")
        for row, name, why in res.rejected:
            print(f"  row {row} {name}: {why}")
    if cfg.mode == "warm" and no_consent:
        print(f"Note: {no_consent} lead(s) have no consent=yes and will not be called in warm mode.")
    if dnc:
        print(f"Note: {dnc} lead(s) are on the do-not-call list and will not be called.")
    return 0


def cmd_dial(cfg, db, a):
    from .dialer import run
    if not a.dry_run:
        _need(cfg, "dial")
    client = None if a.dry_run else VapiClient(cfg.vapi_api_key, cfg.vapi_base_url)
    now_fn = _now
    try:
        res = run(cfg, db, client, dry_run=a.dry_run, max_calls=a.max, now_fn=now_fn)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(("DRY RUN, nothing dialled.\n" if a.dry_run else "") + "\n".join(res.lines()))
    return 1 if res.errors and not res.placed else 0


def cmd_digest(cfg, db, a):
    _need(cfg, "email")
    day = date.fromisoformat(a.date) if a.date else _now().astimezone(cfg.tz).date()
    queued = queue_digest(db, cfg, day, _now(), force=a.force)
    sent, failed = flush_outbox(db, cfg)
    print(f"Digest for {day}: {'queued' if queued else 'already sent or nothing to send'}. "
          f"Emails sent {sent}, failed {failed}.")
    return 1 if failed else 0


def cmd_flush(cfg, db, a):
    _need(cfg, "email")
    sent, failed = flush_outbox(db, cfg)
    print(f"Emails sent {sent}, failed {failed}.")
    return 1 if failed else 0


def cmd_dnc(cfg, db, a):
    if a.action == "list":
        for r in db.q("SELECT * FROM dnc ORDER BY added_at"):
            print(f"{r['phone']}  {r['added_at']}  {r['source']}: {r['reason']}")
        return 0
    try:
        phone = normalise(a.phone, cfg.allowed_country_codes + ["1", "971", "44"])
    except PhoneError as e:
        print(f"Bad number: {e}", file=sys.stderr)
        return 1
    if a.action == "add":
        db.add_dnc(phone, a.reason or "added manually", "manual")
        print(f"{phone} added to do-not-call.")
    else:
        db.x("DELETE FROM dnc WHERE phone=?", (phone,))
        db.x("UPDATE leads SET status='review', status_note='removed from DNC manually' WHERE phone=? AND status='dnc'", (phone,))
        print(f"{phone} removed from do-not-call. Lead set to review; use requeue to call again.")
    return 0


def cmd_requeue(cfg, db, a):
    try:
        phone = normalise(a.phone, cfg.allowed_country_codes)
    except PhoneError as e:
        print(f"Bad number: {e}", file=sys.stderr)
        return 1
    lead = db.get_lead(phone)
    if not lead:
        print("No such lead.", file=sys.stderr)
        return 1
    if db.is_dnc(phone):
        print("This number is on the do-not-call list. It will not be requeued.", file=sys.stderr)
        return 1
    db.x("UPDATE leads SET callback_at=NULL, callback_tries=0 WHERE phone=?", (phone,))
    db.set_status(phone, "retry", "requeued manually")
    print(f"{phone} will be called on the next run (attempt limits still apply).")
    return 0


def cmd_status(cfg, db, a):
    for r in db.q("SELECT status, COUNT(*) c FROM leads GROUP BY status ORDER BY c DESC"):
        print(f"{r['status']:<12} {r['c']}")
    print(f"{'dnc list':<12} {db.one('SELECT COUNT(*) c FROM dnc')['c']}")
    print(f"{'unsent email':<12} {db.one('SELECT COUNT(*) c FROM outbox WHERE sent_at IS NULL')['c']}")
    return 0


def cmd_export(cfg, db, a):
    rows = db.q("SELECT l.*, c.call_id, c.placed_at, c.outcome, c.interest, c.meeting_time, c.callback_time, "
                "c.next_step, c.summary, c.recording_url FROM leads l LEFT JOIN calls c ON c.call_id = "
                "(SELECT call_id FROM calls WHERE phone=l.phone ORDER BY placed_at DESC LIMIT 1) ORDER BY l.created_at")
    with open(a.csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        cols = rows[0].keys() if rows else ["phone"]
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] for c in cols])
    print(f"Wrote {len(rows)} row(s) to {a.csv}")
    return 0


def cmd_setup(cfg, db, a):
    if not a.print:
        _need(cfg, "setup")
    assistant = build_assistant(cfg)
    if a.print:
        print(json.dumps(assistant, indent=2, ensure_ascii=False))
        return 0
    client = VapiClient(cfg.vapi_api_key, cfg.vapi_base_url)
    try:
        if cfg.assistant_id:
            res = client.update_assistant(cfg.assistant_id, assistant)
            print(f"Updated assistant {res.get('id', cfg.assistant_id)}")
        else:
            res = client.create_assistant(assistant)
            print(f"Created assistant {res.get('id')}. Put it in .env as VAPI_ASSISTANT_ID={res.get('id')}")
    except VapiError as e:
        print(f"Vapi refused the assistant: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_pause(cfg, db, a):
    db.set_setting("paused", a.reason or "paused manually")
    print("Dialling paused. Calls in progress finish normally; reports and emails keep working.")
    return 0


def cmd_resume(cfg, db, a):
    was = db.paused()
    db.set_setting("paused", "")
    print("Dialling resumed." + (f" (was paused: {was})" if was else " (it was not paused)"))
    return 0


def cmd_stats(cfg, db, a):
    from .stats import funnel, lines
    end = _now().astimezone(cfg.tz)
    start = (end - timedelta(days=a.days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    print(f"Last {a.days} day(s), {start:%d %b} to {end:%d %b %Y}:")
    for l in lines(funnel(db, start, end + timedelta(seconds=1))):
        print("  " + l)
    return 0


def cmd_report(cfg, db, a):
    from .xlsx_report import build
    end_day = date.fromisoformat(a.date) if a.date else _now().astimezone(cfg.tz).date()
    start_day = end_day - timedelta(days=a.days - 1)
    f = build(db, cfg, start_day, end_day, a.xlsx)
    print(f"Wrote {a.xlsx}: {f['dials']} call(s), {f['meetings']} meeting(s).")
    return 0


def cmd_meetings(cfg, db, a):
    from .reports import _cancel_meetings
    if a.action == "list":
        rows = db.q("SELECT m.*, l.first_name, l.company FROM meetings m LEFT JOIN leads l ON l.phone=m.phone "
                    "WHERE m.status='booked' AND m.start_at>=? ORDER BY m.start_at", (iso(_now()),))
        for m in rows:
            st = parse_iso(m["start_at"]).astimezone(cfg.tz)
            print(f"{st:%a %d %b %H:%M}  {m['first_name'] or ''} ({m['company'] or ''})  {m['email']}  {m['phone']}")
        if not rows:
            print("No upcoming meetings.")
        return 0
    try:
        phone = normalise(a.phone, cfg.allowed_country_codes)
    except PhoneError as e:
        print(f"Bad number: {e}", file=sys.stderr)
        return 1
    n = _cancel_meetings(db, cfg, phone, _now(), "cancelled", db.get_lead(phone))
    print(f"Cancelled {n} upcoming meeting(s); cancellation emails queued." if n else "No upcoming meeting for that number.")
    return 0


def cmd_setup_vapi(cfg, db, a):
    from .setup_vapi import run_setup
    probs = [p for p in cfg.problems("setup")]
    if probs:
        print("Fix these settings first:", *[f"  - {p}" for p in probs], sep="\n", file=sys.stderr)
        return 2
    twilio = {"number": os.environ.get("TWILIO_NUMBER", "").strip(), "sid": os.environ.get("TWILIO_ACCOUNT_SID", "").strip(),
              "token": os.environ.get("TWILIO_AUTH_TOKEN", "").strip()}
    client = VapiClient(cfg.vapi_api_key, cfg.vapi_base_url)
    try:
        run_setup(cfg, client, Path(a.env), twilio)
    except (VapiError, RuntimeError) as e:
        print(f"Setup stopped: {e}", file=sys.stderr)
        return 1
    print("Vapi is set up. Restart the webhook server so it picks up any new secret, then run `doctor`.")
    return 0


def cmd_doctor(cfg, db, a):
    from .doctor import check
    client = VapiClient(cfg.vapi_api_key, cfg.vapi_base_url) if cfg.vapi_api_key else None
    rep = check(cfg, db, client, smtp_send_test=a.send_test_email)
    print("\n".join(rep.lines()))
    return 1 if rep.failed else 0


def cmd_forget(cfg, db, a):
    from .privacy import forget
    try:
        phone = normalise(a.phone, cfg.allowed_country_codes + ["971", "966", "974", "965", "973", "968", "44", "1"])
    except PhoneError as e:
        print(f"Bad number: {e}", file=sys.stderr)
        return 1
    client = VapiClient(cfg.vapi_api_key, cfg.vapi_base_url) if cfg.vapi_api_key and not a.local_only else None
    out = forget(db, cfg, phone, _now(), client)
    print(f"Erased {phone}: {out['calls']} call record(s), {out['emails']} email(s), {out['meetings']} meeting(s) "
          f"cancelled; {out['vapi_deleted']} call(s) deleted in Vapi. The number stays blocked from calls.")
    for err in out["vapi_errors"]:
        print(f"  Vapi could not delete {err}", file=sys.stderr)
    print("Also delete any emails with this person in your Gmail if they asked for full erasure.")
    return 1 if out["vapi_errors"] else 0


def cmd_purge(cfg, db, a):
    from .privacy import purge
    out = purge(db, a.days, _now())
    print(f"Removed personal details from {out['calls']} call(s) older than {a.days} days and deleted "
          f"{out['emails']} old sent email(s). Outcomes and statistics are kept.")
    return 0


def cmd_serve(cfg, db, a):
    _need(cfg, "server")
    from .server import create_app
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app = create_app(cfg, db)
    app.run(host=a.host, port=a.port)
    return 0


def main(argv=None) -> int:
    load_dotenv()
    p = argparse.ArgumentParser(prog="callagent", description="KNOTiC Labs AI call agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("import", help="add or refresh leads from a CSV"); s.add_argument("csv")
    s = sub.add_parser("dial", help="call eligible leads now")
    s.add_argument("--dry-run", action="store_true"); s.add_argument("--max", type=int)
    s = sub.add_parser("digest", help="email the daily report")
    s.add_argument("--date"); s.add_argument("--force", action="store_true")
    sub.add_parser("flush-outbox", help="send any unsent emails")
    s = sub.add_parser("dnc", help="manage the do-not-call list")
    s.add_argument("action", choices=["add", "remove", "list"]); s.add_argument("phone", nargs="?")
    s.add_argument("--reason")
    s = sub.add_parser("requeue", help="allow a lead to be called again"); s.add_argument("phone")
    sub.add_parser("status", help="lead counts by status")
    s = sub.add_parser("export", help="write leads and latest call results to CSV"); s.add_argument("csv")
    s = sub.add_parser("setup-assistant", help="create or update the Vapi assistant")
    s.add_argument("--print", action="store_true", help="print the assistant JSON instead of sending it")
    s = sub.add_parser("pause", help="stop all dialling until resumed"); s.add_argument("--reason")
    sub.add_parser("resume", help="allow dialling again")
    s = sub.add_parser("stats", help="call funnel numbers"); s.add_argument("--days", type=int, default=7)
    s = sub.add_parser("report", help="write an Excel activity report"); s.add_argument("xlsx")
    s.add_argument("--days", type=int, default=1); s.add_argument("--date")
    s = sub.add_parser("meetings", help="list or cancel booked meetings")
    s.add_argument("action", choices=["list", "cancel"]); s.add_argument("phone", nargs="?")
    s = sub.add_parser("setup-vapi", help="create/update the Vapi credential, assistant and phone number routing")
    s.add_argument("--env", default=str(Path(__file__).resolve().parent.parent / ".env"))
    s = sub.add_parser("doctor", help="check every outside service and settings")
    s.add_argument("--send-test-email", action="store_true")
    s = sub.add_parser("forget", help="erase all data about a person (privacy request)"); s.add_argument("phone")
    s.add_argument("--local-only", action="store_true", help="don't delete the call records in Vapi")
    s = sub.add_parser("purge", help="remove transcripts/recordings older than N days")
    s.add_argument("--days", type=int, default=180)
    s = sub.add_parser("serve", help="run the webhook server")
    s.add_argument("--host", default="0.0.0.0"); s.add_argument("--port", type=int, default=8080)
    a = p.parse_args(argv)
    if a.cmd == "dnc" and a.action != "list" and not a.phone:
        p.error("dnc add/remove needs a phone number")
    if a.cmd == "meetings" and a.action == "cancel" and not a.phone:
        p.error("meetings cancel needs a phone number")
    if getattr(a, "days", 1) is not None and getattr(a, "days", 1) < 1:
        p.error("--days must be at least 1")

    cfg = Config.from_env()
    db = DB(cfg.db_path)
    return {
        "import": cmd_import, "dial": cmd_dial, "digest": cmd_digest, "flush-outbox": cmd_flush,
        "dnc": cmd_dnc, "requeue": cmd_requeue, "status": cmd_status, "export": cmd_export,
        "setup-assistant": cmd_setup, "serve": cmd_serve, "pause": cmd_pause, "resume": cmd_resume,
        "stats": cmd_stats, "report": cmd_report, "meetings": cmd_meetings, "setup-vapi": cmd_setup_vapi,
        "doctor": cmd_doctor, "forget": cmd_forget, "purge": cmd_purge,
    }[a.cmd](cfg, db, a) or 0
