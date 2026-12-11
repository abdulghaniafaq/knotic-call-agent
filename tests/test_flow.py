"""Dev tests: dialer against a fake Vapi, webhook handling, reports and email."""
import json
from datetime import timedelta

import pytest

from callagent.db import DB
from callagent.dialer import run
from callagent.emailer import build_digest, flush_outbox, queue_digest, render_call
from callagent.server import create_app, verify
from callagent.vapi_client import VapiClient
from conftest import SECRET, TUE_11, book_flow, eocr, ist, lead, make_cfg, sign, toolcall
from fakes import FakeVapi, SmtpSink


@pytest.fixture
def vapi():
    v = FakeVapi()
    yield v
    v.close()


@pytest.fixture
def smtp():
    s = SmtpSink()
    yield s
    s.close()


def clock(start, step=timedelta(seconds=0)):
    t = [start]

    def now():
        cur = t[0]
        t[0] = cur + step
        return cur
    return now


# ---------------------------------------------------------------- dialer
def test_dialer_places_calls_with_right_payload(cfg, db, vapi):
    db.upsert_lead(lead(), TUE_11)
    db.upsert_lead(lead("+919000000001", consent="no"), TUE_11)
    db.upsert_lead(lead("+919000000002", first_name="", company=""), TUE_11)
    client = VapiClient("vk_test", vapi.url)
    res = run(cfg, db, client, now_fn=clock(TUE_11), sleep_fn=lambda s: None)
    assert len(res.placed) == 2 and res.skipped == [("+919000000001", res.skipped[0][1])]
    body = vapi.calls()[0]
    assert body["assistantId"] == "asst_1" and body["phoneNumberId"] == "pn_1"
    assert body["customer"] == {"number": "+919876543210", "name": "Ravi Kumar"}
    assert body["assistantOverrides"]["variableValues"]["greeting_name"] == "Ravi"
    assert vapi.calls()[1]["assistantOverrides"]["variableValues"]["greeting_name"] == "there"
    assert vapi.auth_seen[0] == "Bearer vk_test"
    assert db.get_lead("+919876543210")["status"] == "in_progress"
    # second run straight away: nobody callable (in progress / no consent)
    res2 = run(cfg, db, client, now_fn=clock(TUE_11 + timedelta(minutes=5)), sleep_fn=lambda s: None)
    assert res2.placed == []


def test_dialer_outside_hours_places_nothing(cfg, db, vapi):
    db.upsert_lead(lead(), TUE_11)
    res = run(cfg, db, VapiClient("k", vapi.url), now_fn=clock(ist(2026, 12, 19, 11)), sleep_fn=lambda s: None)
    assert res.placed == [] and "Saturday" in res.stopped and vapi.calls() == []


def test_dialer_stops_when_window_closes_mid_run(cfg, db, vapi):
    for i in range(5):
        db.upsert_lead(lead(f"+91900000000{i}"), TUE_11)
    cfg.seconds_between_calls = 60
    start = ist(2026, 12, 15, 17, 53)
    res = run(cfg, db, VapiClient("k", vapi.url), now_fn=clock(start, timedelta(minutes=1)),
              sleep_fn=lambda s: None)
    assert 1 <= len(res.placed) < 5
    assert all("18:00" in why for _, why in res.skipped)


def test_dialer_max_calls_and_gap(cfg, db, vapi):
    for i in range(5):
        db.upsert_lead(lead(f"+91900000000{i}"), TUE_11)
    cfg.seconds_between_calls = 45
    sleeps = []
    res = run(cfg, db, VapiClient("k", vapi.url), max_calls=3, now_fn=clock(TUE_11), sleep_fn=sleeps.append)
    assert len(res.placed) == 3 and "limit of 3" in res.stopped and sleeps == [45, 45]


def test_dialer_dry_run_calls_nobody(cfg, db, vapi):
    db.upsert_lead(lead(), TUE_11)
    res = run(cfg, db, None, dry_run=True, now_fn=clock(TUE_11))
    assert res.placed == [("+919876543210", "(dry run)")] and vapi.calls() == []
    assert db.get_lead("+919876543210")["status"] == "new"


def test_dialer_vapi_errors(cfg, db, vapi):
    db.upsert_lead(lead("+919000000001"), TUE_11)   # 400 -> error, keep going
    db.upsert_lead(lead("+919000000002"), TUE_11)   # 500 then OK -> retried once, placed
    db.upsert_lead(lead("+919000000003"), TUE_11)   # 429 twice -> error, stays callable
    db.upsert_lead(lead("+919000000004"), TUE_11)   # fine
    vapi.script["+919000000001"] = [(400, {"message": ["customer.number must be valid"]})]
    vapi.script["+919000000002"] = [(500, {"message": "boom"})]
    vapi.script["+919000000003"] = [(429, {"message": "slow down"}), (429, {"message": "slow down"})]
    sleeps = []
    res = run(cfg, db, VapiClient("k", vapi.url), now_fn=clock(TUE_11), sleep_fn=sleeps.append)
    placed = [p for p, _ in res.placed]
    assert placed == ["+919000000002", "+919000000004"]
    assert db.get_lead("+919000000001")["status"] == "error"
    assert "must be valid" in db.get_lead("+919000000001")["status_note"]
    assert db.get_lead("+919000000003")["status"] == "new"
    assert db.attempts_total("+919000000003") == 0          # failed API call is not a dial attempt
    assert 15 in sleeps


def test_dialer_fatal_auth_error_stops_run(cfg, db, vapi):
    db.upsert_lead(lead("+919000000001"), TUE_11)
    db.upsert_lead(lead("+919000000002"), TUE_11)
    vapi.script["+919000000001"] = [(401, {"message": "Invalid key"})]
    res = run(cfg, db, VapiClient("bad", vapi.url), now_fn=clock(TUE_11), sleep_fn=lambda s: None)
    assert res.placed == [] and "API key" in res.stopped and len(vapi.calls()) == 1


def test_dialer_network_down(cfg, db):
    db.upsert_lead(lead(), TUE_11)
    res = run(cfg, db, VapiClient("k", "http://127.0.0.1:9", timeout=1), now_fn=clock(TUE_11),
              sleep_fn=lambda s: None)
    assert res.placed == [] and "network error" in res.errors[0][1]
    assert db.get_lead("+919876543210")["status"] == "new"


def test_dialer_dnc_arriving_mid_run(cfg, db, vapi):
    db.upsert_lead(lead("+919000000001"), TUE_11)
    db.upsert_lead(lead("+919000000002"), TUE_11)
    cfg.seconds_between_calls = 10

    def sleep(_):  # while waiting between calls, the second lead opts out
        db.add_dnc("+919000000002", "opted out by email", "manual", TUE_11)
    res = run(cfg, db, VapiClient("k", vapi.url), now_fn=clock(TUE_11), sleep_fn=sleep)
    assert [p for p, _ in res.placed] == ["+919000000001"]
    assert ("+919000000002", "on do-not-call list") in res.skipped


def test_two_runs_cannot_overlap(cfg, db, vapi):
    from callagent.dialer import RunLock
    with RunLock(cfg.db_path):
        with pytest.raises(RuntimeError):
            run(cfg, db, VapiClient("k", vapi.url), now_fn=clock(TUE_11))


# ---------------------------------------------------------------- webhook security
def post(client, payload, headers=None, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    return client.post("/vapi/webhook", data=body, headers=headers if headers is not None else sign(body))


@pytest.fixture
def app_client(cfg, db):
    app = create_app(cfg, db, start_worker=False, now_fn=lambda: TUE_11)
    return app.test_client()


def test_signature_checks(cfg, app_client):
    body = json.dumps({"message": {"type": "status-update"}}).encode()
    assert post(app_client, None, sign(body), body).status_code == 200
    assert post(app_client, None, {}, body).status_code == 401
    assert post(app_client, None, sign(body, secret="wrong"), body).status_code == 401
    old = sign(body, ts_ms=1_000_000_000_000)
    assert post(app_client, None, old, body).status_code == 401
    tampered = sign(body)
    assert post(app_client, None, tampered, body + b" ").status_code == 401
    h = sign(body)
    h["x-signature"] = "sha256=" + h["x-signature"]
    assert post(app_client, None, h, body).status_code == 200
    h = sign(body)
    h["x-timestamp"] = "abc"
    assert post(app_client, None, h, body).status_code == 401


def test_secret_mode_and_none_mode(tmp_path):
    c = make_cfg(tmp_path, WEBHOOK_AUTH="secret")
    assert verify(c, {"x-vapi-secret": SECRET}, b"{}")[0]
    assert not verify(c, {"x-vapi-secret": "nope"}, b"{}")[0]
    assert not verify(c, {}, b"{}")[0]
    c2 = make_cfg(tmp_path, WEBHOOK_AUTH="none")
    assert verify(c2, {}, b"{}")[0]


def test_bad_bodies(app_client):
    for raw in [b"not json", b"[]", b"{}", b'{"message": "x"}', b"\xff\xfe", b""]:
        r = post(app_client, None, sign(raw), raw)
        assert r.status_code == 400, raw
    r = post(app_client, {"message": {"type": "speech-update"}})
    assert r.status_code == 200 and r.json["ignored"] == "speech-update"
    assert app_client.get("/health").json == {"ok": True}


def test_oversized_body_rejected(app_client):
    raw = b'{"message": {"type": "x", "pad": "' + b"a" * (6 * 1024 * 1024) + b'"}}'
    assert post(app_client, None, sign(raw), raw).status_code == 413


# ---------------------------------------------------------------- tool calls
def seed_call(db, call_id="call_1", phone="+919876543210", **kw):
    db.upsert_lead(lead(phone, **kw), TUE_11)
    db.add_call(call_id, phone, TUE_11)
    db.set_status(phone, "in_progress")


def test_tool_do_not_call(app_client, db):
    seed_call(db)
    r = post(app_client, toolcall("call_1", "mark_do_not_call", {"reason": "stop calling"}))
    assert r.status_code == 200
    assert r.json["results"][0]["toolCallId"] == "tc_1" and "will not be called" in r.json["results"][0]["result"]
    assert db.is_dnc("+919876543210") and db.get_lead("+919876543210")["status"] == "dnc"


def test_tool_book_meeting_paths(app_client, db, monkeypatch):
    import callagent.reports as rp
    monkeypatch.setattr(rp, "datetime", rp.datetime)
    seed_call(db)
    slot, res = book_flow(lambda p: post(app_client, p), "call_1")
    assert "Booked for" in res and "ravi@acme.in" in res              # email on file used
    seed_call(db, "call_2", "+919000000001", email="")
    r = post(app_client, toolcall("call_2", "book_meeting", {"slot_id": slot, "email": "not-an-email"},
                                  tc_id="d", number="+919000000001"))
    assert "best email address" in r.json["results"][0]["result"]
    r = post(app_client, toolcall("call_2", "book_meeting", {}, tc_id="e", number="+919000000001"))
    assert "check_availability first" in r.json["results"][0]["result"]


def test_tool_odd_inputs(app_client, db):
    seed_call(db)
    r = post(app_client, toolcall("call_1", "launch_rockets", {}, tc_id="r1"))
    assert "not available" in r.json["results"][0]["result"]
    r = post(app_client, toolcall("call_1", "send_info", "{not json", tc_id="r2"))
    assert r.status_code == 200 and "ravi@acme.in" in r.json["results"][0]["result"]
    # unknown call and unknown number: DNC tool still answers politely
    r = post(app_client, toolcall("call_zzz", "mark_do_not_call", {}, tc_id="r3", number=""))
    assert r.status_code == 200 and "goodbye" in r.json["results"][0]["result"]
    # same tool call delivered twice -> same answer, stored once
    a = post(app_client, toolcall("call_1", "send_info", {"email": "x@y.co"}, tc_id="dup")).json
    b = post(app_client, toolcall("call_1", "send_info", {"email": "z@y.co"}, tc_id="dup")).json
    assert a == b
    assert db.one("SELECT COUNT(*) c FROM tool_events WHERE tool_call_id='dup'")["c"] == 1
    r = post(app_client, {"message": {"type": "tool-calls", "toolCallList": "garbage"}})
    assert r.status_code == 200 and r.json["results"] == []


def test_tool_dnc_by_number_when_call_unknown(app_client, db):
    db.upsert_lead(lead(), TUE_11)
    post(app_client, toolcall("call_from_dashboard", "mark_do_not_call", {"reason": "no"}))
    assert db.is_dnc("+919876543210")


# ---------------------------------------------------------------- end-of-call reports
@pytest.mark.parametrize("ended,conv,sd_outcome,expected_outcome,expected_status", [
    ("customer-did-not-answer", False, "other", "no_answer", "retry"),
    ("customer-busy", False, "other", "busy", "retry"),
    ("voicemail", False, "other", "voicemail", "retry"),
    ("twilio-failed-to-connect-call", False, "other", "failed", "retry"),
    ("call.start.error-get-phone-number", False, "other", "failed", "retry"),
    ("silence-timed-out", False, "other", "no_answer", "retry"),
    ("customer-ended-call", True, "not_interested", "not_interested", "done"),
    ("assistant-ended-call", True, "meeting_booked", "other", "review"),   # AI claims a meeting nobody booked
    ("customer-ended-call", True, "callback_requested", "callback_requested", "callback"),
    ("customer-ended-call", True, "not_right_person", "not_right_person", "done"),
    ("customer-ended-call", True, "garbage-value", "other", "review"),
    ("pipeline-error-openai-llm-failed", True, "other", "other", "review"),
    ("exceeded-max-duration", True, "interested_send_info", "interested_send_info", "done"),
])
def test_report_outcomes(app_client, db, ended, conv, sd_outcome, expected_outcome, expected_status):
    seed_call(db)
    r = post(app_client, eocr("call_1", ended=ended, conversation=conv, outcome=sd_outcome))
    assert r.status_code == 200
    c = db.get_call("call_1")
    assert c["outcome"] == expected_outcome
    assert db.get_lead("+919876543210")["status"] == expected_status
    assert c["duration_s"] == 135 and c["recording_url"].startswith("https://")


def test_report_duplicate_is_ignored(app_client, db):
    seed_call(db)
    post(app_client, eocr("call_1", outcome="not_interested"))
    post(app_client, eocr("call_1", outcome="interested_send_info"))
    assert db.get_call("call_1")["outcome"] == "not_interested"
    assert db.one("SELECT COUNT(*) c FROM outbox")["c"] == 1


def test_report_tools_override_analysis(app_client, db):
    seed_call(db)
    book_flow(lambda p: post(app_client, p), "call_1")
    post(app_client, eocr("call_1", outcome="other", interest="bogus"))
    c = db.get_call("call_1")
    assert c["outcome"] == "meeting_booked" and c["meeting_time"] == "Tue 15 Dec, 2:00 PM IST" and c["interest"] == "hot"
    seed_call(db, "call_2", "+919000000001")
    post(app_client, toolcall("call_2", "mark_do_not_call", {}, number="+919000000001", tc_id="t2"))
    post(app_client, eocr("call_2", number="+919000000001", outcome="meeting_booked", interest="hot"))
    c2 = db.get_call("call_2")
    assert c2["outcome"] == "do_not_call" and c2["interest"] == "none"
    assert db.get_lead("+919000000001")["status"] == "dnc"


def test_report_dnc_from_analysis_only(app_client, db):
    seed_call(db)
    post(app_client, eocr("call_1", outcome="do_not_call"))
    assert db.is_dnc("+919876543210")


def test_report_missing_and_alternative_fields(app_client, db):
    seed_call(db)
    p = eocr("call_1")
    m = p["message"]
    del m["analysis"], m["startedAt"], m["endedAt"], m["cost"]
    m["artifact"] = {"transcript": "AI: hi\nUser: yes go on", "recording": {"mono": {"combinedUrl": "https://r/x.wav"}},
                     "structuredOutputs": {"so1": {"name": "call_report",
                                                   "result": {"outcome": "interested_send_info", "interest_level": "warm"}}}}
    assert post(app_client, p).status_code == 200
    c = db.get_call("call_1")
    assert c["outcome"] == "interested_send_info" and c["recording_url"] == "https://r/x.wav"
    assert c["duration_s"] is None and c["cost"] is None and c["summary"] == ""


def test_report_structured_data_as_string_and_junk(app_client, db):
    seed_call(db)
    p = eocr("call_1")
    p["message"]["analysis"]["structuredData"] = json.dumps({"outcome": "not_interested", "interest_level": "cold"})
    post(app_client, p)
    assert db.get_call("call_1")["outcome"] == "not_interested"
    seed_call(db, "call_2", "+919000000001")
    p = eocr("call_2", number="+919000000001")
    p["message"]["analysis"] = "junk"
    p["message"]["artifact"] = None
    p["message"]["endedReason"] = None
    assert post(app_client, p).status_code == 200
    assert db.get_call("call_2")["outcome"] == "no_answer"     # nobody spoke as far as we can tell


def test_report_for_unknown_call(app_client, db):
    r = post(app_client, eocr("call_dashboard_test", number="+919111111111", outcome="other"))
    assert r.status_code == 200
    assert db.get_call("call_dashboard_test")["outcome"] == "other"
    r = post(app_client, {"message": {"type": "end-of-call-report"}})
    assert r.status_code == 200


def test_retry_then_exhausted(app_client, db, cfg):
    seed_call(db, "c1")
    post(app_client, eocr("c1", ended="customer-did-not-answer", conversation=False))
    assert db.get_lead("+919876543210")["status"] == "retry"
    db.add_call("c2", "+919876543210", TUE_11 + timedelta(days=1))
    post(app_client, eocr("c2", ended="customer-busy", conversation=False))
    db.add_call("c3", "+919876543210", TUE_11 + timedelta(days=8))
    post(app_client, eocr("c3", ended="voicemail", conversation=False))
    assert db.get_lead("+919876543210")["status"] == "exhausted"


def test_processing_error_returns_500_for_retry(app_client, db, monkeypatch):
    import callagent.server as srv
    seed_call(db)
    monkeypatch.setattr(srv, "handle_end_of_call", lambda *a: 1 / 0)
    assert post(app_client, eocr("call_1")).status_code == 500
    monkeypatch.setattr(srv, "handle_tool_calls", lambda *a: 1 / 0)
    r = post(app_client, toolcall("call_1", "book_meeting", {}))
    assert r.status_code == 200 and r.json["results"][0]["toolCallId"] == "tc_1"


# ---------------------------------------------------------------- email
def test_email_rules(app_client, db, cfg):
    seed_call(db, "a", "+919000000001")
    seed_call(db, "b", "+919000000002")
    post(app_client, eocr("a", number="+919000000001", ended="customer-did-not-answer", conversation=False))
    book_flow(lambda p: post(app_client, p), "b", "+919000000002")
    post(app_client, eocr("b", number="+919000000002", outcome="meeting_booked", interest="hot"))
    subjects = [r["subject"] for r in db.q("SELECT subject FROM outbox WHERE kind='call'")]
    assert len(subjects) == 1 and "Meeting booked: Ravi Kumar, Acme" in subjects[0]


def test_email_all_and_none(tmp_path):
    for mode, expected in [("all", 2), ("none", 0)]:
        c = make_cfg(tmp_path / mode, EMAIL_PER_CALL=mode, DB_PATH=str(tmp_path / mode / "d.db"))
        d = DB(c.db_path)
        cl = create_app(c, d, start_worker=False).test_client()
        seed_call(d, "a", "+919000000001")
        seed_call(d, "b", "+919000000002")
        post(cl, eocr("a", number="+919000000001", ended="customer-busy", conversation=False))
        post(cl, eocr("b", number="+919000000002", outcome="do_not_call"))
        assert d.one("SELECT COUNT(*) c FROM outbox")["c"] == expected, mode


def test_email_escapes_and_truncates(cfg):
    rep = dict(call_id="x", phone="+919876543210", outcome="other", interest="", summary="<b>hi</b>",
               transcript="<script>alert(1)</script>" + "x" * 10000, recording_url="javascript:alert(1)",
               duration_s=65, ended_reason="customer-ended-call", placed_at="2026-12-15T05:30:00+00:00",
               lead={"first_name": "A\r\nBcc: evil@x.com", "last_name": "", "company": "C&Co", "email": "", "title": ""},
               tools={})
    subject, text, body = render_call(cfg, rep)
    assert "\n" not in subject and "\r" not in subject
    assert "<script>" not in body and "&lt;script&gt;" in body and "<b>hi</b>" not in body
    assert "href='javascript" not in body
    assert "transcript cut" in text and len(text) < 9000
    assert "Tue 15 Dec 2026, 11:00 AM" in text and "1m 05s" in text


def test_smtp_send_retry_and_failure(cfg, db, smtp):
    cfg.smtp_port = smtp.port
    cfg.smtp_user, cfg.smtp_password = "bot@knotic.co", "app-pass"
    db.queue_email("call", "k1", "Subj ✓ ünicode", "text body", "<p>html</p>", TUE_11)
    smtp.reject_data = True
    assert flush_outbox(db, cfg) == (0, 1)
    assert "554" in db.one("SELECT last_error FROM outbox")["last_error"]
    smtp.reject_data = False
    assert flush_outbox(db, cfg) == (1, 0)
    assert flush_outbox(db, cfg) == (0, 0)          # nothing left, no resend
    assert len(smtp.messages) == 1 and "bot@knotic.co" in smtp.logins[0]
    assert "abdul@example.com" in smtp.messages[0]


def test_smtp_down_keeps_email_for_later(cfg, db):
    cfg.smtp_port = 9
    db.queue_email("call", "k1", "s", "t", "<p>h</p>", TUE_11)
    assert flush_outbox(db, cfg) == (0, 1)
    row = db.one("SELECT * FROM outbox")
    assert row["sent_at"] is None and row["attempts"] == 1 and "connect" in row["last_error"]
    for _ in range(10):
        flush_outbox(db, cfg)
    assert db.one("SELECT attempts FROM outbox")["attempts"] == 6    # gives up after 6 tries


def test_digest(app_client, db, cfg):
    seed_call(db, "a", "+919000000001")
    seed_call(db, "b", "+919000000002", first_name="Asha", company="")
    seed_call(db, "c", "+919000000003")
    book_flow(lambda p: post(app_client, p), "a", "+919000000001")
    post(app_client, eocr("a", number="+919000000001", outcome="meeting_booked"))
    post(app_client, eocr("b", number="+919000000002", ended="customer-busy", conversation=False))
    # c has no report yet
    day = TUE_11.astimezone(cfg.tz).date()
    subject, text, html_body, n = build_digest(db, cfg, day)
    assert n == 3 and "1 meeting(s) booked" in subject
    assert "Tue 15 Dec, 2:00 PM IST" in text and "Busy: 1" in text and "Awaiting report: 1" in text
    assert "Upcoming meetings:" in text and "Last 7 days:" in text
    assert "Asha" in text
    assert queue_digest(db, cfg, day, TUE_11) is True
    assert queue_digest(db, cfg, day, TUE_11) is False      # once per day unless forced
    assert queue_digest(db, cfg, day, TUE_11 + timedelta(minutes=1), force=True) is True


def test_digest_empty_day(db, cfg):
    day = TUE_11.astimezone(cfg.tz).date()
    s, t, h, n = build_digest(db, cfg, day)
    assert n == 0 and "No calls were placed today." in t
    cfg.digest_when_empty = False
    assert queue_digest(db, cfg, day, TUE_11) is False


def test_digest_counts_ist_day_boundaries(db, cfg):
    db.upsert_lead(lead(), TUE_11)
    db.add_call("late", "+919876543210", ist(2026, 12, 15, 23, 50))   # still Tue in IST
    db.add_call("early", "+919876543210", ist(2026, 12, 16, 0, 10))   # Wed in IST
    assert build_digest(db, cfg, ist(2026, 12, 15, 12).astimezone(cfg.tz).date())[3] == 1
    assert build_digest(db, cfg, ist(2026, 12, 16, 12).astimezone(cfg.tz).date())[3] == 1


def test_duplicate_reports_racing(cfg, db):
    """Same report delivered by 20 threads at once: stored once, emailed once."""
    from concurrent.futures import ThreadPoolExecutor
    app = create_app(cfg, db, start_worker=False)
    seed_call(db)
    body = json.dumps(eocr("call_1", outcome="meeting_booked", interest="hot")).encode()

    def hit(_):
        return app.test_client().post("/vapi/webhook", data=body, headers=sign(body)).status_code
    with ThreadPoolExecutor(20) as pool:
        assert set(pool.map(hit, range(20))) == {200}
    assert db.one("SELECT COUNT(*) c FROM outbox")["c"] == 1
