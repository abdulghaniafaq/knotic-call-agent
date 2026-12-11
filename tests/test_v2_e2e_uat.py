"""v2 end-to-end (CLI process + live server + fake Vapi/SMTP/calendar) and UAT, incl. a randomised 4-week simulation."""
import csv
import json
import random
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import requests

from callagent.config import Config
from callagent.db import DB, iso, parse_iso
from callagent.dialer import run
from callagent.emailer import flush_outbox
from callagent.server import create_app
from callagent.vapi_client import VapiClient
from conftest import TUE_11, eocr, ist, lead, make_cfg, sign, toolcall
from fakes import FakeVapi, SmtpSink
from test_e2e import Env
from test_v2_dev import FeedServer, ics

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def e2e(tmp_path):
    e = Env(tmp_path)
    e.feed = FeedServer()
    # Abdul is busy Tue 14:00-15:00 and every Wednesday 11:00-13:00
    e.feed.body = ics("UID:1\nDTSTART;TZID=Asia/Kolkata:20261215T140000\nDTEND;TZID=Asia/Kolkata:20261215T150000",
                      "UID:2\nDTSTART;TZID=Asia/Kolkata:20261216T110000\nDTEND;TZID=Asia/Kolkata:20261216T130000\n"
                      "RRULE:FREQ=WEEKLY")
    e.env.update(CALENDAR_ICS_URL=e.feed.url, TRANSFER_NUMBER="+919999988888", MEETING_LINK="https://meet.google.com/kno-tic")
    cfg = Config.from_env(e.env)
    srv = e.http.app.extensions["callagent"]
    srv["cfg"].calendar_ics_url = cfg.calendar_ics_url
    srv["cfg"].transfer_number = cfg.transfer_number
    srv["cfg"].meeting_link = cfg.meeting_link
    yield e
    e.feed.httpd.shutdown()
    e.close()


def rj(r):
    return r.json()["results"][0]["result"]


def test_v2_full_journey(e2e, tmp_path):
    ravi, asha, meera = "+919876543210", "+919123456789", "+918123456789"
    (tmp_path / "leads.csv").write_text(
        "first_name,last_name,title,company,email,phone,consent,consent_source\n"
        "Ravi,Kumar,COO,Acme Realty,ravi@acme.in,9876543210,yes,replied to email\n"
        "Asha,Rao,Head of Sales,Rao Estates,asha@rao.in,9123456789,yes,website form\n"
        "Meera,Shah,CEO,Shah Infra,meera@shah.in,8123456789,yes,LinkedIn\n")
    e2e.cli("import", "leads.csv")
    out = e2e.cli("dial", now="2026-12-15T11:00:00+05:30")
    assert "Placed 3 call(s)" in out

    # --- Ravi books: Abdul's 14:00-15:00 block (+10 min buffer) is respected
    r = e2e.vapi_posts(toolcall(e2e.call_id(ravi), "check_availability", {"day": "2026-12-15"}, tc_id="a1"))
    txt = rj(r)

    assert "at 2 PM" not in txt and "at 2:30 PM" not in txt and "at 3:30 PM" in txt
    slot = re.findall(r"slot id ([0-9T:+\-]+)", txt)[0]
    assert rj(e2e.vapi_posts(toolcall(e2e.call_id(ravi), "book_meeting", {"slot_id": slot}, tc_id="a2"))).startswith("Booked")
    e2e.vapi_posts(eocr(e2e.call_id(ravi), ravi, outcome="meeting_booked", interest="hot",
                        extra_sd={"decision_maker": "yes", "timeline": "now"}))

    # --- Asha: busy now, asks for Thursday 4 PM
    r = e2e.vapi_posts(toolcall(e2e.call_id(asha), "schedule_callback", {"local_time": "2026-12-17T16:00"}, tc_id="b1",
                                number=asha))
    assert "Callback set for Thursday 17 December" in rj(r)
    e2e.vapi_posts(eocr(e2e.call_id(asha), asha, outcome="callback_requested", interest="warm"))

    # --- Meera: wants to talk now -> transferred live
    e2e.vapi_posts(eocr(e2e.call_id(meera), meera, ended="assistant-forwarded-call", outcome="other", interest="hot"))

    mails = "\n".join(m.replace("=\r\n", "") for m in e2e.wait_mail(4))
    assert "Confirmed: Abdul x Acme Realty, Tue 15 Dec, 3:30 PM IST" in mails
    assert "https://meet.google.com/kno-tic" in mails and "method=\"REQUEST\"" in mails
    assert "HOT LEAD: Meeting booked: Ravi Kumar" in mails and "HOT LEAD: Transferred to you live: Meera Shah" in mails
    assert "Asked for a callback: Asha Rao" in mails and "Thu 17 Dec, 04:00 PM their time (scheduled)" in mails

    # --- Wednesday: nobody due; Thursday 15:59 not yet; 16:00 Asha is called back
    assert "Placed 0" in e2e.cli("dial", now="2026-12-16T11:00:00+05:30")
    assert "Placed 0" in e2e.cli("dial", now="2026-12-17T15:59:00+05:30")
    out = e2e.cli("dial", now="2026-12-17T16:00:00+05:30")
    assert "Placed 1" in out and asha in out
    assert "call us back" not in json.dumps(e2e.vapi.calls()[-1])
    assert e2e.vapi.calls()[-1]["assistantOverrides"]["variableValues"]["call_context"].startswith("They asked us to call")

    # --- Asha later calls the number herself: agent recognises her
    e2e.clock["now"] = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
    r = requests.post(e2e.base + "/vapi/webhook", data=(b := json.dumps(
        {"message": {"type": "assistant-request", "call": {"id": "in_1", "type": "inboundPhoneCall",
                                                            "customer": {"number": asha}}}}).encode()),
                      headers=sign(b), timeout=5)
    assert r.json()["assistant"]["firstMessage"].startswith("Hi Asha, thanks for calling back.")

    # --- commands
    T = "2026-12-15T12:00:00+05:30"
    out = e2e.cli("meetings", "list", now=T)
    assert "Tue 15 Dec 15:30  Ravi (Acme Realty)  ravi@acme.in" in out
    out = e2e.cli("stats", "--days", "7", now="2026-12-18T20:00:00+05:30")
    assert "Meetings booked: 1" in out and "Live transfers: 1" in out
    out = e2e.cli("report", "week.xlsx", "--days", "7", "--date", "2026-12-18")
    assert "4 call(s), 1 meeting(s)" in out
    from openpyxl import load_workbook
    wb = load_workbook(tmp_path / "week.xlsx")
    assert wb["Calls"].max_row == 6 and wb["Meetings"].max_row == 2          # 5 calls incl. inbound, 1 meeting
    assert "paused" in e2e.cli("pause", "--reason", "Diwali week").lower()
    assert "paused (Diwali week)" in e2e.cli("dial", now="2026-12-21T11:00:00+05:30")
    assert "resumed" in e2e.cli("resume")
    out = e2e.cli("forget", meera, "--local-only")
    assert "Erased +918123456789" in out
    assert e2e.db.get_lead(meera) is None and e2e.db.is_dnc(meera)
    out = e2e.cli("purge", "--days", "1", now="2026-12-30T10:00:00+05:30")
    assert "Removed personal details" in out
    out = e2e.cli("doctor", expect=1)
    assert "[FAIL] Server" in out and "[PASS] Calendar" in out


def test_cli_setup_vapi_writes_env(e2e, tmp_path):
    env = tmp_path / ".env"
    env.write_text("# keep me\n")
    e2e.env.update(WEBHOOK_SECRET="", VAPI_ASSISTANT_ID="", VAPI_WEBHOOK_CREDENTIAL_ID="")
    e2e.vapi.numbers["pn_e2e"] = {"id": "pn_e2e", "provider": "twilio", "number": "+14155550100"}
    out = e2e.cli("setup-vapi", "--env", str(env))
    assert "Vapi is set up" in out
    txt = env.read_text()
    assert txt.startswith("# keep me") and "VAPI_ASSISTANT_ID=asst_new" in txt and "VAPI_WEBHOOK_CREDENTIAL_ID=cred_" in txt
    e2e.env["PUBLIC_BASE_URL"] = "http://not-https.example"
    assert "https://" in e2e.cli("setup-vapi", "--env", str(env), expect=2)


# ====================================================================== randomised 4-week UAT
@pytest.mark.parametrize("seed", [20261208, 42, 777, 2027, 99999])
def test_uat_random_four_weeks(tmp_path, seed):
    """120 leads (India + UAE), dialler every 30 minutes 08:00-22:00 IST for 4 weeks, random realistic outcomes,
    duplicate and lost webhooks, inbound calls. Then every safety rule is checked on every single call."""
    rnd = random.Random(seed)
    feed = FeedServer()
    feed.body = ics("UID:s\nDTSTART;TZID=Asia/Kolkata:20261214T150000\nDTEND;TZID=Asia/Kolkata:20261214T160000\n"
                    "RRULE:FREQ=DAILY")
    vapi, smtp = FakeVapi(), SmtpSink()
    try:
        cfg = make_cfg(tmp_path, ALLOWED_COUNTRY_CODES="91,971", CALENDAR_ICS_URL=feed.url, HOLIDAYS="2026-12-25",
                       SMTP_PORT=smtp.port, AUTO_PAUSE_AFTER_FAILURES="0")
        db = DB(cfg.db_path)
        clock = {"now": TUE_11}
        app = create_app(cfg, db, start_worker=False, now_fn=lambda: clock["now"]).test_client()
        api = VapiClient("k", vapi.url)

        def post(p):
            b = json.dumps(p).encode()
            r = app.post("/vapi/webhook", data=b, headers=sign(b))
            assert r.status_code == 200
            return r

        phones = []
        for i in range(120):
            p = f"+97150{i:07d}" if i % 6 == 0 else f"+919{i:09d}"
            consent = "yes" if rnd.random() < 0.85 else "no"
            db.upsert_lead(lead(p, first_name=f"L{i}", email=f"l{i}@x.in", consent=consent), TUE_11)
            phones.append(p)
        dnc_time = {}
        placed_log = []      # (time, phone, purpose)
        tc = 0
        start = datetime(2026, 12, 14, 8, 0, tzinfo=IST)
        for step in range(28 * 28):
            now = start + timedelta(minutes=30 * (step % 28) + 0) + timedelta(days=step // 28)
            clock["now"] = now
            res = run(cfg, db, api, max_calls=4, now_fn=lambda: now, sleep_fn=lambda s: None)
            for phone, cid in res.placed:
                placed_log.append((now, phone, db.get_call(cid)["purpose"]))
                roll = rnd.random()
                tc += 1
                if roll < 0.03:
                    continue                                               # report lost
                if roll < 0.35:
                    payload = eocr(cid, phone, ended="customer-did-not-answer", conversation=False)
                elif roll < 0.45:
                    payload = eocr(cid, phone, ended="customer-busy", conversation=False)
                elif roll < 0.55:
                    payload = eocr(cid, phone, ended="voicemail", conversation=False)
                elif roll < 0.68:
                    payload = eocr(cid, phone, outcome="not_interested")
                elif roll < 0.75:
                    post(toolcall(cid, "send_info", {}, tc_id=f"t{tc}", number=phone))
                    payload = eocr(cid, phone, outcome="interested_send_info", interest="warm")
                elif roll < 0.84:
                    txt = post(toolcall(cid, "check_availability", {}, tc_id=f"a{tc}", number=phone)).json["results"][0]["result"]
                    ids = re.findall(r"slot id ([0-9T:+\-]+)", txt)
                    if ids:
                        post(toolcall(cid, "book_meeting", {"slot_id": rnd.choice(ids)}, tc_id=f"b{tc}", number=phone))
                    payload = eocr(cid, phone, outcome="meeting_booked", interest="hot")
                elif roll < 0.92:
                    when = (now + timedelta(hours=rnd.choice([-3, 1, 5, 26, 50, 75]))).astimezone(cfg.tz_for(phone))
                    post(toolcall(cid, "schedule_callback", {"local_time": when.strftime("%Y-%m-%dT%H:%M")},
                                  tc_id=f"c{tc}", number=phone))
                    payload = eocr(cid, phone, outcome="callback_requested", interest="warm")
                elif roll < 0.97:
                    post(toolcall(cid, "mark_do_not_call", {}, tc_id=f"d{tc}", number=phone))
                    dnc_time[phone] = now
                    payload = eocr(cid, phone, outcome="do_not_call")
                else:
                    payload = eocr(cid, phone, ended="assistant-forwarded-call", outcome="other", interest="hot")
                post(payload)
                if rnd.random() < 0.15:
                    post(payload)                                          # duplicate delivery
            if rnd.random() < 0.03:                                       # someone calls us
                p = rnd.choice(phones)
                cid = f"in_{step}"
                post({"message": {"type": "assistant-request", "call": {"id": cid, "customer": {"number": p}}}})
                post(eocr(cid, p, ended="customer-ended-call", conversation=rnd.random() < 0.5, outcome="other"))

        assert len(placed_log) > 150
        # 1. hours, weekends (per country) and holidays
        for t, p, purpose in placed_log:
            loc = t.astimezone(cfg.tz_for(p))
            assert loc.weekday() in cfg.days_for(p) and loc.date().isoformat() != "2026-12-25", (t, p)
            assert (10, 0) <= (loc.hour, loc.minute) <= (17, 55), (loc, p)
        # 2. never called after a do-not-call request
        for t, p, _ in placed_log:
            assert p not in dnc_time or t <= dnc_time[p], p          # the opt-out call itself is the last one
        # 3. attempt limits for ordinary calls
        by = {}
        for t, p, purpose in placed_log:
            by.setdefault(p, []).append((t, purpose))
        for p, items in by.items():
            normal = [t for t, pu in items if pu != "callback"]
            assert len(normal) <= 3, p
            days = [t.astimezone(cfg.tz_for(p)).date() for t in normal]
            assert len(days) == len(set(days)), p
            for t in normal:
                assert sum(1 for x in normal if t - timedelta(days=7) < x <= t) <= 2, p
            assert sum(1 for _, pu in items if pu == "callback") <= 2 * 3, p
        # 4. no consent, no call (unless they asked for a callback)
        for t, p, purpose in placed_log:
            if purpose != "callback":
                assert db.get_lead(p) is None or db.get_lead(p)["consent"] == "yes", p
        # 5. meetings: inside hours, never overlapping each other (with buffer) or the daily 15:00-16:00 block
        ms = sorted((parse_iso(m["start_at"]), parse_iso(m["end_at"])) for m in db.q(
            "SELECT * FROM meetings WHERE status='booked'"))
        assert ms
        for i, (s, e) in enumerate(ms):
            ls = s.astimezone(IST)
            assert ls.weekday() < 5 and (11, 0) <= (ls.hour, ls.minute) and e.astimezone(IST).time() <= datetime(
                2000, 1, 1, 18, 0).time()
            block_s = ls.replace(hour=15, minute=0)
            block_e = ls.replace(hour=16, minute=0)
            buf = timedelta(minutes=10)
            assert e.astimezone(IST) + buf <= block_s or ls - buf >= block_e, (ls, "clashes with the 15:00-16:00 block")
            if i:
                assert s >= ms[i - 1][1] + timedelta(minutes=10), (ms[i - 1], s)
        # 6. one report email per call; no prospect email to anyone after they opted out
        dup = db.q("SELECT dedupe_key, COUNT(*) c FROM outbox GROUP BY dedupe_key HAVING c>1")
        assert dup == []
        for row in db.q("SELECT * FROM outbox WHERE kind LIKE 'prospect:%' AND kind!='prospect:meeting_cancelled'"):
            to = json.loads(row["to_json"])["to"]
            for p, t in dnc_time.items():
                l = f"l{phones.index(p)}@x.in"
                if l in to:
                    assert parse_iso(row["created_at"]) <= t, (l, row["kind"])
        # 7. callbacks never early
        for t, p, purpose in placed_log:
            if purpose == "callback":
                assert t.minute in (0, 30)
        # 8. every queued email actually sends
        sent, failed = flush_outbox(db, cfg)
        assert failed == 0 and sent == db.one("SELECT COUNT(*) c FROM outbox")["c"]
    finally:
        feed.httpd.shutdown()
        vapi.close()
        smtp.close()
