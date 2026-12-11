"""UAT: business scenarios from Abdul's point of view, each with acceptance criteria."""
import json
from datetime import timedelta

import pytest

from callagent.assistant import build_assistant
from callagent.db import DB
from callagent.dialer import run
from callagent.emailer import build_digest, flush_outbox
from callagent.server import create_app
from callagent.vapi_client import VapiClient
from conftest import TUE_11, book_flow, eocr, ist, lead, make_cfg, sign, toolcall
from fakes import FakeVapi, SmtpSink


@pytest.fixture
def world(tmp_path):
    cfg = make_cfg(tmp_path)
    db = DB(cfg.db_path)
    vapi, smtp = FakeVapi(), SmtpSink()
    cfg.smtp_port = smtp.port
    clock = {"now": TUE_11}
    client = create_app(cfg, db, start_worker=False, now_fn=lambda: clock["now"]).test_client()

    class W:
        pass
    w = W()
    w.cfg, w.db, w.vapi, w.smtp, w.http, w.clock = cfg, db, vapi, smtp, client, clock
    w.api = VapiClient("k", vapi.url)

    def dial(now):
        clock["now"] = now
        return run(cfg, db, w.api, now_fn=lambda: now, sleep_fn=lambda s: None)

    def send(payload):
        body = json.dumps(payload).encode()
        r = client.post("/vapi/webhook", data=body, headers=sign(body))
        assert r.status_code == 200, r.data
        return r

    def last_call(phone):
        return db.one("SELECT call_id FROM calls WHERE phone=? ORDER BY placed_at DESC LIMIT 1", (phone,))["call_id"]

    def mail():
        flush_outbox(db, cfg)
        return "\n".join(m.replace("=\r\n", "").replace("\r\n ", " ") for m in smtp.messages)

    w.dial, w.send, w.last_call, w.mail = dial, send, last_call, mail
    yield w
    vapi.close()
    smtp.close()


P = "+919876543210"


def test_uat01_interested_prospect_books_meeting(world):
    """GIVEN a warm lead WHEN they agree to a meeting THEN the agent offers real free times, books one,
    the prospect gets a calendar invite (Abdul in Cc), and Abdul gets a report with time, score,
    what they care about, recording and transcript. The lead is closed."""
    world.db.upsert_lead(lead(P), TUE_11)
    assert len(world.dial(TUE_11).placed) == 1
    cid = world.last_call(P)
    slot, res = book_flow(world.send, cid, P, email="ravi.kumar@acme.in")
    assert "Booked for Tuesday 15 December at 2 PM" in res
    world.send(eocr(cid, outcome="meeting_booked", interest="hot", ended="assistant-ended-call",
                    summary="Ravi wants automated follow-ups for portal leads.",
                    extra_sd={"pain_points": "Portal leads go cold", "next_step": "Prepare demo",
                              "decision_maker": "yes", "timeline": "1-3 months"}))
    m = world.mail()
    for must in ["HOT LEAD: Meeting booked: Ravi Kumar", "Tue 15 Dec, 2:00 PM IST", "ravi.kumar@acme.in",
                 "Portal leads go cold", "Prepare demo", "https://storage.vapi.ai/rec.wav", "User: Hello, yes tell me.",
                 "Confirmed: Abdul x Acme Realty, Tue 15 Dec", "METHOD:REQUEST", "Cc: abdul@example.com", "Reply STOP", "From: Abdul Ghani <abdul@example.com>"]:
        assert must in m, must
    assert world.db.get_lead(P)["status"] == "done" and world.db.get_lead(P)["grade"] == "A"
    assert world.dial(TUE_11 + timedelta(days=1)).placed == []


def test_uat02_wants_info_by_email(world):
    world.db.upsert_lead(lead(P), TUE_11)
    world.dial(TUE_11)
    cid = world.last_call(P)
    world.send(toolcall(cid, "send_info", {"topic": "AI voice agents"}))
    world.send(eocr(cid, outcome="interested_send_info", interest="warm"))
    m = world.mail()
    assert "Interested, wants info by email: Ravi Kumar" in m and "Send info to: ravi@acme.in" in m
    assert "KNOTiC Labs: the details you asked for" in m and "overview of AI voice agents" in m


def test_uat03_callback_requested_is_not_auto_redialled(world):
    world.db.upsert_lead(lead(P), TUE_11)
    world.dial(TUE_11)
    world.send(eocr(world.last_call(P), outcome="callback_requested", interest="warm",
                    extra_sd={"callback_time": "Thursday after 4 PM"}))
    # no exact time agreed via the tool: Abdul decides, no surprise calls
    assert world.db.get_lead(P)["status"] == "callback"
    assert "Thursday after 4 PM" in world.mail()
    assert world.dial(TUE_11 + timedelta(days=2)).placed == []
    world.db.set_status(P, "retry", "requeued manually")                # what `requeue` does
    assert len(world.dial(TUE_11 + timedelta(days=2)).placed) == 1


def test_uat04_gatekeeper_referral(world):
    world.db.upsert_lead(lead(P), TUE_11)
    world.dial(TUE_11)
    world.send(eocr(world.last_call(P), outcome="not_right_person", interest="none",
                    extra_sd={"referral": "Meera Shah, Head of Operations"}))
    assert "Referred to: Meera Shah, Head of Operations" in world.mail()


def test_uat05_stop_calling_is_permanent(world):
    """GIVEN a prospect says 'don't call me' mid-call THEN the number is blocked before the call even ends,
    and no later run, CSV re-import or retry rule ever calls it again."""
    world.db.upsert_lead(lead(P), TUE_11)
    world.dial(TUE_11)
    cid = world.last_call(P)
    world.send(toolcall(cid, "mark_do_not_call", {"reason": "don't call me again"}))
    assert world.db.is_dnc(P)                                           # blocked during the call
    world.send(eocr(cid, outcome="not_interested"))                     # analysis disagrees: DNC still wins
    assert world.db.get_call(cid)["outcome"] == "do_not_call"
    world.db.upsert_lead(lead(P, consent="yes"), TUE_11 + timedelta(days=3))
    for d in range(1, 30):
        assert world.dial(TUE_11 + timedelta(days=d)).placed == []
    assert "Asked not to be called: Ravi Kumar" in world.mail()


def test_uat06_no_answer_follows_attempt_limits_over_three_weeks(world):
    """Dialler runs every weekday at 11:00 and 15:00 for 3 weeks; the lead never answers.
    Max 1 call a day, 2 in any 7 days, 3 in total, then marked exhausted."""
    world.db.upsert_lead(lead(P), TUE_11)
    placed_times = []
    for d in range(21):
        for hh in (11, 15):
            now = ist(2026, 12, 15, hh) + timedelta(days=d)
            res = world.dial(now)
            for phone, cid in res.placed:
                placed_times.append(now)
                world.send(eocr(cid, ended="customer-did-not-answer", conversation=False))
    assert len(placed_times) == 3
    for i, t in enumerate(placed_times):
        assert t.astimezone(world.cfg.tz).weekday() < 5
        week = [x for x in placed_times if t - timedelta(days=7) < x <= t]
        assert len(week) <= 2
    days = [t.astimezone(world.cfg.tz).date() for t in placed_times]
    assert len(days) == len(set(days))
    assert world.db.get_lead(P)["status"] == "exhausted"
    assert world.mail() == ""                                           # no-answers don't spam the inbox


def test_uat07_voicemail(world):
    world.db.upsert_lead(lead(P), TUE_11)
    world.dial(TUE_11)
    world.send(eocr(world.last_call(P), ended="voicemail", conversation=False))
    assert world.db.get_call(world.last_call(P))["outcome"] == "voicemail"
    assert world.db.get_lead(P)["status"] == "retry"
    a = build_assistant(world.cfg)
    assert "AI assistant" in a["voicemailMessage"] and "follow up by email" in a["voicemailMessage"]


def test_uat08_no_consent_never_called(world):
    world.db.upsert_lead(lead(P, consent="no"), TUE_11)
    for d in range(10):
        assert world.dial(TUE_11 + timedelta(days=d)).placed == []
    assert world.vapi.calls() == []


def test_uat09_calls_only_in_hours_over_a_full_week(world):
    """Dialler is triggered every 15 minutes, all day, for 7 days, with 60 fresh leads.
    Every single call must start Mon-Fri between 10:00 and 17:55 IST."""
    for i in range(60):
        world.db.upsert_lead(lead(f"+9190000{i:05d}"), TUE_11)
    world.cfg.max_calls_per_run = 2
    start = ist(2026, 12, 14, 0, 0)          # Monday 00:00 IST
    placed = []
    for k in range(7 * 24 * 4):
        now = start + timedelta(minutes=15 * k)
        for phone, cid in world.dial(now).placed:
            placed.append(now)
            world.send(eocr(cid, number=phone, outcome="not_interested"))
    assert len(placed) == 60
    for t in placed:
        local = t.astimezone(world.cfg.tz)
        assert local.weekday() < 5 and (10, 0) <= (local.hour, local.minute) <= (17, 55), local


def test_uat10_email_outage_loses_nothing(world):
    world.db.upsert_lead(lead(P), TUE_11)
    world.db.upsert_lead(lead("+919000000001", first_name="Asha"), TUE_11)
    world.dial(TUE_11)
    world.cfg.smtp_port = 9                                             # mail server down
    world.send(eocr(world.last_call(P), outcome="meeting_booked", interest="hot"))
    world.send(eocr(world.last_call("+919000000001"), number="+919000000001", outcome="not_interested"))
    assert flush_outbox(world.db, world.cfg) == (0, 2)
    world.cfg.smtp_port = world.smtp.port                               # back up
    m = world.mail()
    assert m.count("Subject: [AI Call]") == 2
    world.mail()
    assert len(world.smtp.messages) == 2                                # no duplicates


def test_uat11_lost_report_is_recovered(world):
    world.db.upsert_lead(lead(P), TUE_11)
    world.dial(TUE_11)
    day = TUE_11.astimezone(world.cfg.tz).date()
    assert "Awaiting report: 1" in build_digest(world.db, world.cfg, day)[1]
    world.dial(TUE_11 + timedelta(days=1))                              # 24h later, still no report
    assert world.db.get_call(world.db.q("SELECT call_id FROM calls ORDER BY placed_at")[0]["call_id"])["state"] == "report_missing"
    assert len(world.db.q("SELECT * FROM calls")) == 2                  # lead was given its next attempt


def test_uat12_script_compliance(world):
    a = build_assistant(world.cfg)
    from callagent.assistant import call_variables
    world.db.upsert_lead(lead(P), TUE_11)
    first = call_variables(world.db.get_lead(P), "warm", world.cfg, TUE_11)["opening_line"]
    prompt = a["model"]["messages"][0]["content"]
    assert "AI assistant" in first and "recorded" in first and "Abdul" in first and "KNOTiC Labs" in first
    for rule in ["Never claim or imply that you are human", "call the mark_do_not_call tool immediately",
                 "Never quote prices", "Never invent clients", "Do not pitch to a gatekeeper",
                 "Keep the whole call under 4 minutes", "Do not ask for or accept sensitive information"]:
        assert rule in prompt, rule
    for role_line in ["faster execution and profit", "operational scale", "lead volume and closures"]:
        assert role_line in prompt
    assert a["maxDurationSeconds"] <= 300
    assert a["artifactPlan"]["recordingEnabled"] is True
