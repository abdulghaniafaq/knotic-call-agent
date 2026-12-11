"""Dev tests for v2 features: calendar, booking, callbacks, inbound, transfer, scoring, safety, stats, Excel."""
import json
import re
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pytest

from callagent import calendar as cal
from callagent.assistant import PER_CALL_VARS, build_assistant, call_variables, transfer_open
from callagent.config import Config
from callagent.db import DB, iso
from callagent.dialer import run
from callagent.emailer import flush_outbox, recipients, render_call
from callagent.rules import calling_window, check_callback_time, eligibility
from callagent.scoring import score_call
from callagent.server import create_app
from callagent.stats import funnel
from callagent.vapi_client import VapiClient
from conftest import SECRET, TUE_11, book_flow, eocr, ist, lead, make_cfg, sign, toolcall
from fakes import FakeVapi, SmtpSink

IST = ZoneInfo("Asia/Kolkata")
DXB = ZoneInfo("Asia/Dubai")
W0, W1 = datetime(2026, 12, 14, tzinfo=IST), datetime(2026, 12, 28, tzinfo=IST)


def ics(*events, extra=""):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + extra + "".join(
        "BEGIN:VEVENT\r\n" + e.strip().replace("\n", "\r\n") + "\r\nEND:VEVENT\r\n" for e in events) + "END:VCALENDAR\r\n"


def hm(intervals, tz=IST):
    return [(a.astimezone(tz).strftime("%d %H:%M"), b.astimezone(tz).strftime("%d %H:%M")) for a, b in intervals]


# ============================================================== ICS parsing
def test_ics_time_formats():
    feed = ics("UID:1\nDTSTART;TZID=Asia/Kolkata:20261215T140000\nDTEND;TZID=Asia/Kolkata:20261215T150000",
               "UID:2\nDTSTART:20261215T103000Z\nDTEND:20261215T110000Z",                       # 16:00-16:30 IST
               "UID:3\nDTSTART;TZID=India Standard Time:20261216T090000\nDTEND;TZID=India Standard Time:20261216T093000",
               "UID:4\nDTSTART;TZID=Asia/Dubai:20261216T100000\nDTEND;TZID=Asia/Dubai:20261216T110000",  # 11:30 IST
               "UID:5\nDTSTART:20261217T120000\nDTEND:20261217T123000",                       # floating -> IST
               "UID:6\nDTSTART;TZID=Mars/Olympus:20261217T150000\nDTEND;TZID=Mars/Olympus:20261217T153000",
               "UID:7\nDTSTART:20261218T100000Z\nDURATION:PT1H30M")
    assert hm(cal.parse_busy(feed, IST, W0, W1)) == [
        ("15 14:00", "15 15:00"), ("15 16:00", "15 16:30"), ("16 09:00", "16 09:30"), ("16 11:30", "16 12:30"),
        ("17 12:00", "17 12:30"), ("17 15:00", "17 15:30"), ("18 15:30", "18 17:00")]


def test_ics_skips_free_cancelled_and_empty():
    feed = ics("UID:a\nDTSTART;VALUE=DATE:20261215\nDTEND;VALUE=DATE:20261216\nTRANSP:TRANSPARENT",
               "UID:b\nDTSTART;VALUE=DATE:20261216\nDTEND;VALUE=DATE:20261217",               # opaque all-day = busy
               "UID:c\nDTSTART:20261217T100000Z\nDTEND:20261217T110000Z\nSTATUS:CANCELLED",
               "UID:d\nDTSTART:20261217T100000Z\nDTEND:20261217T100000Z",                    # zero length
               "UID:e\nSUMMARY:no start",
               "UID:f\nDTSTART:garbage\nDTEND:20261217T100000Z")
    assert hm(cal.parse_busy(feed, IST, W0, W1)) == [("16 00:00", "17 00:00")]
    assert cal.parse_busy("", IST, W0, W1) == []
    assert cal.parse_busy("<html>not a calendar</html>", IST, W0, W1) == []


def test_ics_recurring_rules():
    feed = ics(
        # weekly standup Mon+Wed 15:00 IST, one week skipped via EXDATE, until 31 Dec (local, no Z)
        "UID:w\nDTSTART;TZID=Asia/Kolkata:20261207T150000\nDTEND;TZID=Asia/Kolkata:20261207T153000\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20261231T235959\nEXDATE;TZID=Asia/Kolkata:20261216T150000",
        # daily every 2 days, 3 times only
        "UID:d\nDTSTART:20261214T043000Z\nDTEND:20261214T050000Z\nRRULE:FREQ=DAILY;INTERVAL=2;COUNT=3",
        # weekly Fri until a date-only UNTIL
        "UID:f\nDTSTART;TZID=Asia/Kolkata:20261204T170000\nDTEND;TZID=Asia/Kolkata:20261204T173000\n"
        "RRULE:FREQ=WEEKLY;UNTIL=20261218")
    got = hm(cal.parse_busy(feed, IST, W0, W1))
    assert got == [("14 10:00", "14 10:30"), ("14 15:00", "14 15:30"), ("16 10:00", "16 10:30"),
                   ("18 10:00", "18 10:30"), ("18 17:00", "18 17:30"), ("21 15:00", "21 15:30"),
                   ("23 15:00", "23 15:30")]


def test_ics_moved_occurrence_and_folding_and_quotes():
    feed = ics(
        "UID:r1\nDTSTART;TZID=Asia/Kolkata:20261214T120000\nDTEND;TZID=Asia/Kolkata:20261214T130000\n"
        "RRULE:FREQ=DAILY;COUNT=3\nSUMMARY:a very long\n  folded summary line",
        # the 15th occurrence moved to 17:00
        "UID:r1\nRECURRENCE-ID;TZID=Asia/Kolkata:20261215T120000\n"
        "DTSTART;TZID=\"Asia/Kolkata\";X-NOTE=\"a:b\":20261215T170000\nDTEND;TZID=Asia/Kolkata:20261215T180000")
    assert hm(cal.parse_busy(feed, IST, W0, W1)) == [("14 12:00", "14 13:00"), ("15 17:00", "15 18:00"),
                                                     ("16 12:00", "16 13:00")]


def test_ics_event_overlapping_window_edges_and_cap():
    feed = ics("UID:x\nDTSTART;TZID=Asia/Kolkata:20261213T230000\nDTEND;TZID=Asia/Kolkata:20261214T010000",
               "UID:y\nDTSTART:20200101T000000Z\nDTEND:20200101T000100Z\nRRULE:FREQ=MINUTELY")
    got = cal.parse_busy(feed, IST, W0, W1)
    assert ("13 23:00", "14 01:00") in hm(got)
    assert len(got) <= cal.MAX_OCCURRENCES + 1


# ============================================================== feed fetching
class FeedServer:
    def __init__(self):
        self.body, self.status, self.hits = ics(), 200, 0
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                me.hits += 1
                b = me.body.encode()
                self.send_response(me.status)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/cal.ics"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def feedsrv():
    f = FeedServer()
    yield f
    f.httpd.shutdown()


def test_feed_cache_failure_and_bad_content(feedsrv):
    f = cal.BusyFeed(feedsrv.url, ttl=300)
    assert "BEGIN:VCALENDAR" in f.text() and feedsrv.hits == 1
    f.text()
    assert feedsrv.hits == 1                         # cached
    f._at = 0
    feedsrv.status = 500
    assert "BEGIN:VCALENDAR" in f.text()             # keeps last good copy
    assert "500" in f.last_error
    g = cal.BusyFeed(feedsrv.url)
    feedsrv.status, feedsrv.body = 200, "<html>login page</html>"
    assert g.text() is None and "not an iCal feed" in g.last_error
    h = cal.BusyFeed("http://127.0.0.1:9/x.ics", timeout=1)
    assert h.text() is None and h.last_error
    assert cal.BusyFeed("").text() is None


# ============================================================== slots
@pytest.fixture
def nofeed():
    return cal.BusyFeed("")


def test_free_slots_basics(cfg, db, nofeed):
    # Tue 11:00 + 3h notice -> first slot 14:00 today; one per day; weekend skipped
    s = cal.free_slots(db, cfg, TUE_11, feed=nofeed)
    assert [x.strftime("%a %H:%M") for x in s] == ["Tue 14:00", "Wed 11:00", "Thu 11:00"]
    fri_5pm = ist(2026, 12, 18, 17, 0)
    s = cal.free_slots(db, cfg, fri_5pm, feed=nofeed)
    assert [x.strftime("%a %d %H:%M") for x in s] == ["Mon 21 11:00", "Tue 22 11:00", "Wed 23 11:00"]


def test_free_slots_day_part_holiday_horizon(tmp_path, nofeed):
    c = make_cfg(tmp_path, HOLIDAYS="2026-12-16", BOOKING_HORIZON_DAYS="3")
    d = DB(c.db_path)
    assert [x.strftime("%a %H:%M") for x in cal.free_slots(d, c, TUE_11, date(2026, 12, 17), "afternoon", 3, nofeed)] \
        == ["Thu 14:00", "Thu 14:30", "Thu 15:00"]                                       # afternoon = after lunch
    assert cal.free_slots(d, c, TUE_11, date(2026, 12, 16), feed=nofeed) == []          # holiday
    assert cal.free_slots(d, c, TUE_11, date(2026, 12, 25), feed=nofeed) == []          # beyond horizon
    assert cal.free_slots(d, c, TUE_11, date(2026, 12, 1), feed=nofeed) == []           # past
    assert [x.strftime("%a %H:%M") for x in cal.free_slots(d, c, TUE_11, date(2026, 12, 17), "morning", 9, nofeed)] \
        == ["Thu 11:00", "Thu 11:30"]


def test_free_slots_respect_busy_and_buffer(tmp_path, feedsrv):
    c = make_cfg(tmp_path, CALENDAR_ICS_URL=feedsrv.url)
    d = DB(c.db_path)
    feedsrv.body = ics("UID:1\nDTSTART;TZID=Asia/Kolkata:20261216T110000\nDTEND;TZID=Asia/Kolkata:20261216T120000")
    f = cal.BusyFeed(feedsrv.url)
    s = cal.free_slots(d, c, TUE_11, date(2026, 12, 16), "", 3, f)
    # 11:00-12:00 busy + 10 min buffer -> 12:00 start would end 12:20 and starts inside buffer -> first is 12:30
    assert [x.strftime("%H:%M") for x in s] == ["12:30", "13:00", "13:30"]


def test_validate_slot(cfg, db, nofeed):
    ok = ist(2026, 12, 16, 15, 0)
    assert cal.validate_slot(db, cfg, ok, TUE_11, nofeed) == ""
    assert cal.validate_slot(db, cfg, ist(2026, 12, 16, 15, 10), TUE_11, nofeed) == "outside meeting hours"
    assert cal.validate_slot(db, cfg, ist(2026, 12, 16, 17, 50), TUE_11, nofeed) == "outside meeting hours"
    assert cal.validate_slot(db, cfg, ist(2026, 12, 19, 11, 0), TUE_11, nofeed) == "outside meeting hours"
    assert cal.validate_slot(db, cfg, ist(2026, 12, 15, 12, 0), TUE_11, nofeed) == "too soon"
    assert cal.validate_slot(db, cfg, ist(2027, 1, 30, 12, 0), TUE_11, nofeed) == "too far ahead"
    db.x("INSERT INTO meetings (uid, phone, start_at, end_at, status) VALUES ('m','+91x',?,?, 'booked')",
         (iso(ok), iso(ok + timedelta(minutes=20))))
    assert cal.validate_slot(db, cfg, ok, TUE_11, nofeed) == "already taken"
    assert cal.validate_slot(db, cfg, ok + timedelta(minutes=30), TUE_11, nofeed) == ""   # exactly 10 min gap: fine
    assert cal.validate_slot(db, cfg, ok - timedelta(minutes=30), TUE_11, nofeed) == ""   # 14:30-14:50, 10 min gap
    db.x("UPDATE meetings SET end_at=?", (iso(ok + timedelta(minutes=25)),))                       # runs to 15:25
    assert cal.validate_slot(db, cfg, ok + timedelta(minutes=30), TUE_11, nofeed) == "already taken"   # only 5 min gap
    db.x("UPDATE meetings SET status='cancelled'")
    assert cal.validate_slot(db, cfg, ok, TUE_11, nofeed) == ""


def test_parse_and_describe(cfg):
    assert cal.parse_slot("2026-12-16T15:00+05:30", cfg) == ist(2026, 12, 16, 15)
    assert cal.parse_slot("2026-12-16T15:00", cfg) == ist(2026, 12, 16, 15)
    assert cal.parse_slot("2026-12-16 15:00", cfg) == ist(2026, 12, 16, 15)
    assert cal.parse_slot("2026-12-16T09:30:00Z", cfg) == ist(2026, 12, 16, 15)
    for bad in ["", None, "tomorrow 4pm", "2026-13-40T10:00"]:
        assert cal.parse_slot(bad, cfg) is None
    assert cal.describe(ist(2026, 12, 16, 15), cfg) == "Wed 16 Dec, 3:00 PM IST"
    assert cal.describe(ist(2026, 12, 16, 15), cfg, DXB) == "Wed 16 Dec, 3:00 PM IST (1:30 PM UAE their time)"


def test_ics_invite_round_trip():
    start = ist(2026, 12, 16, 15)
    txt = cal.build_ics("uid-1@x", start, start + timedelta(minutes=20), "KNOTiC x Rao, Sons; Co",
                        "Line one\nLine two " + "é" * 120, "https://meet.google.com/abc-defg-hij",
                        "Abdul Ghani", "abdul@knotic.co", "Asha", "asha@rao.in")
    assert all(len(l.encode()) <= 75 for l in txt.split("\r\n"))
    assert "SUMMARY:KNOTiC x Rao\\, Sons\\; Co" in txt.replace("\r\n ", "")
    assert "METHOD:REQUEST" in txt and "RSVP=TRUE:mailto:asha@rao.in" in txt.replace("\r\n ", "")
    assert hm(cal.parse_busy(txt, IST, W0, W1)) == [("16 15:00", "16 15:20")]   # our own parser reads it back
    canc = cal.build_ics("uid-1@x", start, start, "s", "d", "", "A", "a@b.co", "", "c@d.co", "CANCEL", 1)
    assert "METHOD:CANCEL" in canc and "STATUS:CANCELLED" in canc and "SEQUENCE:1" in canc


# ============================================================== webhook tools (booking etc.)
def post(client, payload):
    body = json.dumps(payload).encode()
    return client.post("/vapi/webhook", data=body, headers=sign(body))


@pytest.fixture
def clock():
    return {"now": TUE_11}


@pytest.fixture
def app(cfg, db, clock):
    return create_app(cfg, db, start_worker=False, now_fn=lambda: clock["now"]).test_client()


def seed(db, call_id="call_1", phone="+919876543210", **kw):
    db.upsert_lead(lead(phone, **kw), TUE_11)
    db.add_call(call_id, phone, TUE_11)
    db.set_status(phone, "in_progress")


def result(r):
    return r.json["results"][0]["result"]


def test_check_availability_outputs(app, db):
    seed(db)
    txt = result(post(app, toolcall("call_1", "check_availability", {})))
    assert "Tuesday 15 December at 2 PM [slot id 2026-12-15T14:00:00+05:30]" in txt and "without the slot ids" in txt
    txt = result(post(app, toolcall("call_1", "check_availability", {"day": "2026-12-17", "part_of_day": "afternoon"},
                                    tc_id="t2")))
    assert txt.count("slot id 2026-12-17T1") == 3 and "11:00" not in txt
    txt = result(post(app, toolcall("call_1", "check_availability", {"day": "2026-12-19"}, tc_id="t3")))
    assert txt.startswith("Nothing is free that day.") and "Tuesday 15 December" in txt
    txt = result(post(app, toolcall("call_1", "check_availability", {"day": "next week", "part_of_day": "evening"},
                                    tc_id="t4")))
    assert "Free times:" in txt


def test_availability_shows_lead_local_time(app, db):
    seed(db, "c_uae", "+971501234567")
    txt = result(post(app, toolcall("c_uae", "check_availability", {}, number="+971501234567")))
    assert "Tuesday 15 December at 2 PM India time (12:30 PM your time)" in txt


def test_book_meeting_happy_path_and_invite(app, db, cfg):
    seed(db)
    slot, res = book_flow(lambda p: post(app, p), "call_1", email="  RAVI.K@Acme.IN. ")
    assert "Booked for Tuesday 15 December at 2 PM" in res and "ravi.k@acme.in" in res
    m = db.one("SELECT * FROM meetings")
    assert m["status"] == "booked" and m["email"] == "ravi.k@acme.in" and m["call_id"] == "call_1"
    ob = db.one("SELECT * FROM outbox WHERE kind='prospect:meeting_confirmation'")
    assert recipients(cfg, ob["to_json"]) == (["ravi.k@acme.in"], ["abdul@example.com"])
    assert "METHOD:REQUEST" in ob["ics"] and ob["ics_method"] == "REQUEST"
    assert "Confirmed: Abdul x Acme Realty, Tue 15 Dec, 2:00 PM IST" == ob["subject"]      # spoken company name
    assert "{" not in ob["body_text"] and "Reply STOP" in ob["body_text"]


def test_double_booking_is_refused(app, db):
    seed(db, "c1", "+919000000001")
    seed(db, "c2", "+919000000002")
    slot, res = book_flow(lambda p: post(app, p), "c1", "+919000000001", tc="x")
    r = post(app, toolcall("c2", "book_meeting", {"slot_id": slot}, tc_id="y", number="+919000000002"))
    txt = result(r)
    assert "can't be booked (already taken)" in txt and "slot id" in txt and slot not in txt.split("offer:")[-1]
    assert db.one("SELECT COUNT(*) c FROM meetings WHERE status='booked'")["c"] == 1


def test_simultaneous_booking_race(cfg, db, clock):
    """10 different prospects try to book the same slot at the same instant: exactly one wins."""
    from concurrent.futures import ThreadPoolExecutor
    flask_app = create_app(cfg, db, start_worker=False, now_fn=lambda: clock["now"])
    for i in range(10):
        seed(db, f"c{i}", f"+91900000000{i}")
    slot = "2026-12-16T15:00:00+05:30"

    def go(i):
        body = json.dumps(toolcall(f"c{i}", "book_meeting", {"slot_id": slot}, tc_id=f"r{i}",
                                   number=f"+91900000000{i}")).encode()
        return flask_app.test_client().post("/vapi/webhook", data=body, headers=sign(body)).json
    with ThreadPoolExecutor(10) as pool:
        out = list(pool.map(go, range(10)))
    wins = [o for o in out if "Booked for" in o["results"][0]["result"]]
    assert len(wins) == 1
    assert db.one("SELECT COUNT(*) c FROM meetings WHERE status='booked'")["c"] == 1


def test_reschedule_cancels_previous(app, db):
    seed(db)
    first, _ = book_flow(lambda p: post(app, p), "call_1", tc="a")
    second, res = book_flow(lambda p: post(app, p), "call_1", pick=1, tc="b")
    assert "Booked for Wednesday 16 December" in res
    rows = {r["start_at"]: r["status"] for r in db.q("SELECT * FROM meetings")}
    assert sorted(rows.values()) == ["booked", "cancelled"]
    canc = db.one("SELECT * FROM outbox WHERE kind='prospect:meeting_cancelled'")
    assert "METHOD:CANCEL" in canc["ics"] and "SEQUENCE:1" in canc["ics"]


def test_booking_without_prospect_emails_or_for_dnc(tmp_path, clock):
    c = make_cfg(tmp_path, PROSPECT_EMAILS="false")
    d = DB(c.db_path)
    a = create_app(c, d, start_worker=False, now_fn=lambda: clock["now"]).test_client()
    seed(d)
    _, res = book_flow(lambda p: post(a, p), "call_1")
    assert "Abdul will send the invite to ravi@acme.in" in res
    ob = d.one("SELECT * FROM outbox")
    assert recipients(c, ob["to_json"]) == (["abdul@example.com"], [])     # only to Abdul, to forward


def test_dnc_cancels_meetings_and_never_emails_prospect(app, db, cfg):
    seed(db)
    book_flow(lambda p: post(app, p), "call_1")
    post(app, toolcall("call_1", "mark_do_not_call", {"reason": "changed my mind, stop calling"}, tc_id="dnc"))
    assert db.one("SELECT status FROM meetings")["status"] == "cancelled"
    canc = db.one("SELECT * FROM outbox WHERE kind='prospect:meeting_cancelled'")
    assert recipients(cfg, canc["to_json"])[0] == ["abdul@example.com"]
    r = post(app, toolcall("call_1", "send_info", {"email": "ravi@acme.in"}, tc_id="after"))
    assert "Noted" in result(r)
    assert db.one("SELECT COUNT(*) c FROM outbox WHERE kind='prospect:info'")["c"] == 0


def test_send_info_email_content(app, db, cfg):
    seed(db)
    r = post(app, toolcall("call_1", "send_info", {"email": "ravi@acme.in", "topic": "WhatsApp bots"}))
    assert "being emailed to ravi@acme.in" in result(r)
    ob = db.one("SELECT * FROM outbox WHERE kind='prospect:info'")
    assert "overview of WhatsApp bots" in ob["body_text"] and "AI lead agents" in ob["body_text"]
    assert "Edit this" not in ob["body_text"] and "<a href='https://knotic.co'>" in ob["body_html"]


# ============================================================== callbacks
@pytest.mark.parametrize("local,ok,suggest", [
    ("2026-12-17T16:00", True, None),
    ("2026-12-15T11:05", False, "2026-12-15T11:30"),     # too soon -> 30 min from now
    ("2026-12-14T16:00", False, "2026-12-15T11:30"),     # in the past
    ("2026-12-19T12:00", False, "2026-12-21T10:00"),     # Saturday -> Monday 10:00
    ("2026-12-16T08:00", False, "2026-12-16T10:00"),     # before hours -> same day 10:00
    ("2026-12-16T17:58", False, "2026-12-17T10:00"),     # too late -> next day 10:00
    ("2027-02-20T12:00", False, None),                   # > 30 days
])
def test_callback_time_rules(cfg, local, ok, suggest):
    when = datetime.fromisoformat(local).replace(tzinfo=IST)
    got_ok, why, alt = check_callback_time(cfg, when, TUE_11, "+919876543210")
    assert got_ok is ok, why
    if suggest:
        assert alt.astimezone(IST).strftime("%Y-%m-%dT%H:%M") == suggest
    elif not ok:
        assert alt is None


def test_schedule_callback_tool(app, db):
    seed(db)
    r = post(app, toolcall("call_1", "schedule_callback", {"local_time": "2026-12-17T16:00", "reason": "in a meeting"}))
    assert "Callback set for Thursday 17 December at 04:00 PM" in result(r)
    assert db.get_lead("+919876543210")["callback_at"] == iso(ist(2026, 12, 17, 16))
    r = post(app, toolcall("call_1", "schedule_callback", {"local_time": "Saturday noon"}, tc_id="b"))
    assert "Ask for the day and time again" in result(r)
    r = post(app, toolcall("call_1", "schedule_callback", {"local_time": "2026-12-19T12:00"}, tc_id="c"))
    assert "not possible" in result(r) and "local_time 2026-12-21T10:00" in result(r)


def test_callback_uae_lead_uses_their_time(app, db):
    seed(db, "c_uae", "+971501234567")
    post(app, toolcall("c_uae", "schedule_callback", {"local_time": "2026-12-17T16:00"}, number="+971501234567"))
    cb = db.get_lead("+971501234567")["callback_at"]
    assert cb == iso(datetime(2026, 12, 17, 16, tzinfo=DXB))             # 16:00 Dubai, not 16:00 India


def test_callback_dial_lifecycle(cfg, db, app, clock):
    """callback set -> not called early -> called on time first in queue -> missed -> moved -> missed -> review"""
    vapi = FakeVapi()
    try:
        api = VapiClient("k", vapi.url)
        p = "+919876543210"
        seed(db)
        db.upsert_lead(lead("+919000000001"), TUE_11)                     # a normal new lead, imported earlier
        post(app, toolcall("call_1", "schedule_callback", {"local_time": "2026-12-17T16:00"}))
        post(app, eocr("call_1", outcome="callback_requested", interest="warm"))
        assert db.get_lead(p)["status"] == "callback"
        dial = lambda t: run(cfg, db, api, now_fn=lambda: t, sleep_fn=lambda s: None)
        r = dial(ist(2026, 12, 17, 15, 0))
        assert [x for x, _ in r.placed] == ["+919000000001"]
        assert any("callback due Thu 17 Dec 16:00" in why for x, why in r.skipped if x == p)
        r = dial(ist(2026, 12, 17, 16, 1))
        assert [x for x, _ in r.placed] == [p]
        assert vapi.calls()[-1]["assistantOverrides"]["variableValues"]["call_context"].startswith("They asked us to call")
        cid = r.placed[0][1]
        assert db.get_call(cid)["purpose"] == "callback"
        clock["now"] = ist(2026, 12, 17, 16, 2)
        post(app, eocr(cid, ended="customer-did-not-answer", conversation=False))
        l = db.get_lead(p)
        assert l["status"] == "callback" and l["callback_at"] == iso(ist(2026, 12, 18, 16))
        r = dial(ist(2026, 12, 18, 16, 0))
        cid2 = r.placed[0][1]
        post(app, eocr(cid2, ended="customer-busy", conversation=False))
        assert db.get_lead(p)["status"] == "review"
        assert dial(ist(2026, 12, 21, 16, 0)).placed == []
    finally:
        vapi.close()


def test_callback_exempt_from_weekly_cap_but_not_dnc(cfg, db):
    p = "+919876543210"
    db.upsert_lead(lead(p), TUE_11)
    db.add_call("a", p, TUE_11 - timedelta(days=2))
    db.add_call("b", p, TUE_11 - timedelta(days=1))
    db.x("UPDATE leads SET status='callback', callback_at=? WHERE phone=?", (iso(TUE_11), p))
    assert eligibility(db, cfg, p, TUE_11) == (True, "callback due")
    db.add_dnc(p, "x", "t", TUE_11)
    assert eligibility(db, cfg, p, TUE_11)[1] == "on do-not-call list"


# ============================================================== inbound calls
def test_inbound_known_caller(app, db):
    db.upsert_lead(lead(first_name="Ravi", company="Acme"), TUE_11)
    r = post(app, {"message": {"type": "assistant-request", "call": {"id": "in_1", "type": "inboundPhoneCall",
                                                                      "customer": {"number": "+919876543210"}}}})
    a = r.json["assistant"]
    assert a["firstMessage"].startswith("Hi Ravi, thanks for calling back.")
    s = json.dumps(a)
    assert "{{" not in s and "[[" not in s
    assert "calling us back" in a["model"]["messages"][0]["content"]
    assert db.get_call("in_1")["direction"] == "inbound"


def test_inbound_unknown_caller_creates_lead_and_learns_name(app, db):
    r = post(app, {"message": {"type": "assistant-request", "call": {"id": "in_2", "customer": {"number": "+919111111111"}}}})
    assert r.json["assistant"]["firstMessage"].startswith("Hello, thanks for calling KNOTiC Labs.")
    l = db.get_lead("+919111111111")
    assert l["status"] == "inbound" and l["consent"] == "yes"
    post(app, eocr("in_2", "+919111111111", outcome="other", extra_sd={"caller_name": "Meera Shah",
                                                                     "caller_company": "Shah Infra",
                                                                     "caller_email": "meera@shahinfra.in"}))
    l = db.get_lead("+919111111111")
    assert (l["first_name"], l["last_name"], l["company"], l["email"]) == ("Meera", "Shah", "Shah Infra", "meera@shahinfra.in")
    assert "Incoming call: Needs review: Meera Shah" in db.one("SELECT subject FROM outbox WHERE kind='call'")["subject"]


def test_inbound_does_not_count_as_attempt_and_missed_inbound_is_reported(app, db, cfg):
    db.upsert_lead(lead(), TUE_11)
    post(app, {"message": {"type": "assistant-request", "call": {"id": "in_3", "customer": {"number": "+919876543210"}}}})
    post(app, eocr("in_3", ended="customer-ended-call", conversation=False))
    assert db.attempts_total("+919876543210") == 0
    assert db.get_lead("+919876543210")["status"] == "new"            # missed inbound changes nothing
    assert eligibility(db, cfg, "+919876543210", TUE_11) == (True, "ok")
    assert "Missed incoming call" in db.one("SELECT subject FROM outbox WHERE kind='call'")["subject"]


def test_inbound_dnc_caller_is_helped_not_pitched(app, db):
    db.upsert_lead(lead(), TUE_11)
    db.add_dnc("+919876543210", "asked", "t", TUE_11)
    a = post(app, {"message": {"type": "assistant-request", "call": {"id": "in_4", "customer": {"number": "+919876543210"}}}}).json
    assert "Do not pitch" in a["assistant"]["model"]["messages"][0]["content"]


def test_inbound_disabled_and_failure_fallback(tmp_path, clock, monkeypatch):
    c = make_cfg(tmp_path, INBOUND_ENABLED="false", TRANSFER_NUMBER="+91 99999 88888")
    d = DB(c.db_path)
    a = create_app(c, d, start_worker=False, now_fn=lambda: clock["now"]).test_client()
    r = post(a, {"message": {"type": "assistant-request", "call": {"id": "x"}}}).json
    assert r == {"destination": {"type": "number", "number": "+919999988888"}}
    c2 = make_cfg(tmp_path / "b", DB_PATH=str(tmp_path / "b.db"))
    d2 = DB(c2.db_path)
    a2 = create_app(c2, d2, start_worker=False, now_fn=lambda: clock["now"]).test_client()
    import callagent.server as srv
    monkeypatch.setattr(srv, "handle_assistant_request", lambda *x: 1 / 0)
    assert post(a2, {"message": {"type": "assistant-request", "call": {"id": "y"}}}).json == {"assistantId": "asst_1"}


def test_inbound_answer_is_fast(app, db):
    import time
    db.upsert_lead(lead(), TUE_11)
    t = time.time()
    for i in range(20):
        post(app, {"message": {"type": "assistant-request", "call": {"id": f"f{i}", "customer": {"number": "+919876543210"}}}})
    assert (time.time() - t) / 20 < 0.5          # Vapi allows 7.5 s


# ============================================================== transfer
def test_transfer_tool_and_availability(tmp_path):
    c = make_cfg(tmp_path, TRANSFER_NUMBER="+91 99999 88888", TRANSFER_START="12:00", TRANSFER_END="17:00")
    a = build_assistant(c)
    tr = [t for t in a["model"]["tools"] if t["type"] == "transferCall"][0]
    assert tr["destinations"][0]["number"] == "+919999988888"
    assert transfer_open(c, ist(2026, 12, 15, 12, 0)) and not transfer_open(c, ist(2026, 12, 15, 11, 59))
    assert not transfer_open(c, ist(2026, 12, 15, 17, 0)) and not transfer_open(c, ist(2026, 12, 19, 13, 0))
    bad = Config.from_env({"TRANSFER_NUMBER": "call abdul"})
    assert bad.transfer_number == "" and any("TRANSFER_NUMBER" in e for e in bad.load_errors)


def test_transferred_call_report(app, db):
    seed(db)
    post(app, eocr("call_1", ended="assistant-forwarded-call", outcome="other", interest="hot"))
    c = db.get_call("call_1")
    assert c["outcome"] == "transferred" and db.get_lead("+919876543210")["status"] == "done"
    assert db.one("SELECT subject FROM outbox")["subject"].startswith("[AI Call] HOT LEAD: Transferred to you live")
    seed(db, "c2", "+919000000001")
    post(app, eocr("c2", "+919000000001", ended="assistant-forwarded-call", conversation=False))
    assert db.get_call("c2")["outcome"] == "failed"


# ============================================================== scoring
@pytest.mark.parametrize("args,score,grade", [
    (("meeting_booked", "hot", "yes", "now", "has budget", "slow follow-ups"), 100, "A"),
    (("meeting_booked", "hot", "unknown", "unknown", "unknown", ""), 55, "B"),
    (("interested_send_info", "warm", "no", "3-6 months", "exploring", ""), 39, "C"),
    (("not_interested", "hot", "yes", "now", "has budget", "x"), 20, "C"),
    (("not_right_person", "cold", "no", "later", "no budget", ""), 8, "D"),
    (("do_not_call", "hot", "yes", "now", "has budget", "x"), 0, "D"),
    (("other", "", "", "", "", ""), 5, "D"),
])
def test_scoring(args, score, grade):
    s, g, why = score_call(*args)
    assert (s, g) == (score, grade), why


def test_score_stored_on_call_and_lead(app, db):
    seed(db)
    post(app, eocr("call_1", outcome="interested_send_info", interest="warm",
                   extra_sd={"decision_maker": "yes", "timeline": "1-3 months", "budget": "WHATEVER",
                             "agent_issues": "Repeated the opening line twice"}))
    c, l = db.get_call("call_1"), db.get_lead("+919876543210")
    # warm 20 + decision maker 20 + 1-3 months 20 + wants info 5 = 65
    assert (c["score"], c["grade"], c["budget"]) == (65, "B", "unknown") and (l["score"], l["grade"]) == (65, "B")
    body = db.one("SELECT body_text FROM outbox")["body_text"]
    assert "Lead score: 65/100 (grade B)" in body and "AI mistakes to check: Repeated the opening line twice" in body


# ============================================================== safety
def test_pause_and_resume(cfg, db):
    vapi = FakeVapi()
    try:
        db.upsert_lead(lead(), TUE_11)
        db.set_setting("paused", "holiday week")
        r = run(cfg, db, VapiClient("k", vapi.url), now_fn=lambda: TUE_11, sleep_fn=lambda s: None)
        assert r.placed == [] and "paused (holiday week)" in r.stopped and vapi.calls() == []
        db.set_setting("paused", "")
        assert len(run(cfg, db, VapiClient("k", vapi.url), now_fn=lambda: TUE_11, sleep_fn=lambda s: None).placed) == 1
    finally:
        vapi.close()


def test_pause_mid_run(cfg, db):
    vapi = FakeVapi()
    try:
        for i in range(4):
            db.upsert_lead(lead(f"+91900000000{i}"), TUE_11)
        cfg.seconds_between_calls = 5
        r = run(cfg, db, VapiClient("k", vapi.url), now_fn=lambda: TUE_11,
                sleep_fn=lambda s: db.set_setting("paused", "stop now"))
        assert len(r.placed) == 1 and "paused during the run" in r.stopped
    finally:
        vapi.close()


def test_auto_pause_after_failures(app, db, cfg):
    for i in range(6):
        seed(db, f"c{i}", f"+91900000000{i}")
    for i in range(4):
        post(app, eocr(f"c{i}", f"+91900000000{i}", ended="twilio-failed-to-connect-call", conversation=False))
    assert db.paused() == ""
    post(app, eocr("c4", "+919000000004", ended="sip-outbound-call-failed-to-connect", conversation=False))
    assert db.paused() == "auto-paused after 5 failed calls in a row"
    alerts = db.q("SELECT * FROM outbox WHERE kind='alert'")
    assert len(alerts) == 1 and "Calling paused automatically" in alerts[0]["subject"]


def test_no_auto_pause_when_mixed(app, db):
    for i in range(6):
        seed(db, f"c{i}", f"+91900000000{i}")
    for i in range(5):
        if i == 2:
            post(app, eocr(f"c{i}", f"+91900000000{i}", outcome="not_interested"))
        else:
            post(app, eocr(f"c{i}", f"+91900000000{i}", ended="twilio-failed-to-connect-call", conversation=False))
    assert db.paused() == ""


def test_fatal_vapi_error_sends_one_alert(cfg, db):
    vapi = FakeVapi()
    try:
        db.upsert_lead(lead("+919000000001"), TUE_11)
        vapi.script["+919000000001"] = [(402, {"message": "Out of credits"}), (402, {"message": "Out of credits"})]
        for _ in range(2):
            run(cfg, db, VapiClient("k", vapi.url), now_fn=lambda: TUE_11, sleep_fn=lambda s: None)
        alerts = db.q("SELECT * FROM outbox WHERE kind='alert'")
        assert len(alerts) == 1 and "Out of credits" in alerts[0]["body_text"]
    finally:
        vapi.close()


# ============================================================== country time zones
@pytest.mark.parametrize("phone,when,ok", [
    ("+971501234567", ist(2026, 12, 15, 10, 30), False),   # 09:00 Dubai: too early there
    ("+971501234567", ist(2026, 12, 15, 11, 30), True),    # 10:00 Dubai
    ("+971501234567", ist(2026, 12, 15, 19, 20), True),    # 17:50 Dubai: still OK although India is closed
    ("+966501234567", ist(2026, 12, 18, 13, 0), False),    # Friday in Saudi: weekend
    ("+966501234567", ist(2026, 12, 20, 13, 0), True),     # Sunday in Saudi: working day
    ("+971501234567", ist(2026, 12, 20, 13, 0), False),    # Sunday in UAE: weekend
    ("+447700900123", ist(2026, 12, 15, 16, 0), True),     # 10:30 London
    ("+919876543210", ist(2026, 12, 20, 13, 0), False),    # Sunday in India
])
def test_local_calling_hours(cfg, phone, when, ok):
    assert calling_window(cfg, when, phone)[0] is ok


def test_dialer_mixed_countries(tmp_path):
    c = make_cfg(tmp_path, ALLOWED_COUNTRY_CODES="91,971,966")
    d = DB(c.db_path)
    vapi = FakeVapi()
    try:
        for p in ["+919876543210", "+971501234567", "+966501234567"]:
            d.upsert_lead(lead(p), TUE_11)
        # Tue 19:20 IST = 17:50 Dubai = 16:50 Riyadh
        r = run(c, d, VapiClient("k", vapi.url), now_fn=lambda: ist(2026, 12, 15, 19, 20), sleep_fn=lambda s: None)
        assert sorted(x for x, _ in r.placed) == ["+966501234567", "+971501234567"]
        v = vapi.calls()[0]["assistantOverrides"]["variableValues"]
        assert set(v) == set(PER_CALL_VARS) and "Asia/" in v["lead_timezone"]
    finally:
        vapi.close()


# ============================================================== stats + excel
def test_funnel_numbers(app, db):
    outcomes = [("customer-did-not-answer", False, "other"), ("customer-busy", False, "other"),
                ("customer-ended-call", True, "not_interested"), ("customer-ended-call", True, "interested_send_info"),
                ("twilio-failed-to-connect-call", False, "other")]
    for i, (e, conv, o) in enumerate(outcomes):
        seed(db, f"c{i}", f"+91900000000{i}")
        post(app, eocr(f"c{i}", f"+91900000000{i}", ended=e, conversation=conv, outcome=o))
    seed(db, "c9", "+919000000009")
    book_flow(lambda p: post(app, p), "c9", "+919000000009")
    post(app, eocr("c9", "+919000000009", outcome="meeting_booked", interest="hot"))
    f = funnel(db, TUE_11 - timedelta(days=1), TUE_11 + timedelta(days=1))
    assert (f["dials"], f["reported"], f["connected"], f["meetings"], f["no_answer"], f["failed"]) == (6, 6, 3, 1, 2, 1)
    assert f["connect_rate"] == 50.0 and f["meeting_rate"] == 33.3 and f["cost"] == round(0.21 * 6, 2)
    assert f["cost_per_meeting"] == round(0.21 * 6, 2) and f["avg_talk_s"] == 135
    empty = funnel(db, TUE_11 + timedelta(days=5), TUE_11 + timedelta(days=6))
    assert empty["connect_rate"] == 0.0 and empty["cost_per_meeting"] is None


def test_excel_report(app, db, cfg, tmp_path):
    from openpyxl import load_workbook
    from callagent.xlsx_report import build
    seed(db, first_name="=HYPERLINK(\"http://evil\")", company="+cmd|' /C calc'!A0")
    post(app, eocr("call_1", outcome="not_interested", summary="said \x07bell and -2 things",
                   extra_sd={"next_step": "@SUM(1)"}))
    out = tmp_path / "r.xlsx"
    f = build(db, cfg, date(2026, 12, 15), date(2026, 12, 15), str(out))
    wb = load_workbook(out)
    assert wb.sheetnames == ["Summary", "Calls", "Meetings", "Pipeline"]
    calls = wb["Calls"]
    row = [c.value for c in calls[2]]
    assert row[2].startswith("'=HYPERLINK") and row[3].startswith("'+cmd") and row[16] == "'@SUM(1)"
    assert "\x07" not in row[21]
    assert isinstance(row[0], datetime) and row[0].hour == 11
    assert f["dials"] == 1


# ============================================================== migration + emails
def test_v1_database_upgrades(tmp_path):
    import importlib.util
    from pathlib import Path
    v1 = Path("/home/claude/knotic-call-agent-v1-backup/callagent/db.py")
    if not v1.exists():
        pytest.skip("v1 backup not present")
    spec = importlib.util.spec_from_file_location("v1db", v1)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    old = m.DB(str(tmp_path / "old.db"))
    old.x("INSERT INTO leads (phone, status, consent) VALUES ('+919876543210', 'retry', 'yes')")
    old.x("INSERT INTO calls (call_id, phone, placed_at) VALUES ('c1', '+919876543210', ?)", (iso(TUE_11),))
    old.conn.close()
    d = DB(str(tmp_path / "old.db"))
    assert d.get_call("c1")["direction"] == "outbound" and d.attempts_total("+919876543210") == 1
    assert d.get_lead("+919876543210")["status"] == "retry"


def test_smtp_message_with_invite_and_cc(app, db, cfg):
    sink = SmtpSink()
    try:
        cfg.smtp_port = sink.port
        seed(db)
        book_flow(lambda p: post(app, p), "call_1")
        assert flush_outbox(db, cfg) == (1, 0)
        raw = sink.messages[0]
        assert "To: ravi@acme.in" in raw and "Cc: abdul@example.com" in raw
        assert "From: Abdul Ghani <" in raw
        assert 'Content-Type: text/calendar; charset="utf-8"; method="REQUEST"' in raw
        assert 'filename="invite.ics"' in raw
    finally:
        sink.close()


def test_recipients_parsing(cfg):
    assert recipients(cfg, "") == (["abdul@example.com"], [])
    assert recipients(cfg, '["a@b.co", ""]') == (["a@b.co"], [])
    assert recipients(cfg, '{"to": ["a@b.co"], "cc": ["a@b.co", "c@d.co"]}') == (["a@b.co"], ["c@d.co"])
    assert recipients(cfg, "garbage") == ([], [])
    assert recipients(cfg, '{"to": []}') == ([], [])


def test_outbox_row_without_recipient_is_not_retried(db, cfg):
    sink = SmtpSink()
    try:
        cfg.smtp_port = sink.port
        db.queue_email("x", "k", "s", "t", "<p>h</p>", TUE_11, to=[])
        db.x("UPDATE outbox SET to_json='{\"to\": []}'")
        assert flush_outbox(db, cfg) == (0, 1)
        assert flush_outbox(db, cfg) == (0, 0)
    finally:
        sink.close()


def test_all_prospect_templates_render_cleanly(cfg):
    from callagent.prospect import render
    for name in ["meeting_confirmation", "meeting_cancelled", "info", "voicemail"]:
        for vals in [{}, {"first_name": "Ravi", "company": "Acme", "when": "Wed 16 Dec, 3:00 PM IST",
                          "topic": "x", "services": "- a", "topic_phrase": " of y"}]:
            subject, text, html_body = render(name, cfg, vals)
            assert "{" not in subject + text and "}" not in subject + text, (name, vals)
            assert "Reply STOP" in text and "Abdul Ghani" in text
            assert "\n" not in subject and subject


def test_voicemail_followup_once(app, db, cfg):
    vapi = FakeVapi()
    try:
        seed(db)
        post(app, eocr("call_1", ended="voicemail", conversation=False))
        db.add_call("call_2", "+919876543210", TUE_11 + timedelta(days=1))
        post(app, eocr("call_2", ended="voicemail", conversation=False))
        rows = db.q("SELECT * FROM outbox WHERE kind='prospect:voicemail'")
        assert len(rows) == 1 and "Sorry I missed you, Ravi" in rows[0]["subject"]
    finally:
        vapi.close()


def test_assistant_prompt_consistency(tmp_path):
    """Every tool the prompt mentions exists, every {{var}} is supplied, no leftovers, for all 4 openings."""
    c = make_cfg(tmp_path, TRANSFER_NUMBER="+919999988888")
    for fm in ["warm", "cold", "inbound_known", "inbound_unknown"]:
        a = build_assistant(c, first_message=fm)
        s = json.dumps(a)
        assert "[[" not in s
        assert set(re.findall(r"\{\{(\w+)\}\}", s)) <= set(PER_CALL_VARS)
        prompt = a["model"]["messages"][0]["content"]
        names = {t.get("function", {}).get("name") for t in a["model"]["tools"]} - {None}
        for tool in re.findall(r"\b(check_availability|book_meeting|schedule_callback|send_info|mark_do_not_call)\b", prompt):
            assert tool in names
        if fm.startswith("inbound"):
            assert "AI assistant" in a["firstMessage"] and "recorded" in a["firstMessage"]
        else:
            assert a["firstMessage"] == "{{opening_line}}"
        assert "Edit this" not in prompt
