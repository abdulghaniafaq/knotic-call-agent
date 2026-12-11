"""Third-party wiring: setup-vapi, doctor, privacy (erase/purge), signing modes, .env writing."""
import hashlib
import hmac
import json
import re
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import requests
from werkzeug.serving import make_server

from callagent.db import DB, iso
from callagent.doctor import FAIL, PASS, WARN, check
from callagent.privacy import forget, purge
from callagent.server import create_app, verify
from callagent.setup_vapi import run_setup, set_env_values
from callagent.vapi_client import VapiClient
from conftest import SECRET, TUE_11, book_flow, eocr, lead, make_cfg, sign, toolcall
from fakes import FakeVapi, SmtpSink


@pytest.fixture
def vapi():
    v = FakeVapi()
    yield v
    v.close()


# ------------------------------------------------------------------ .env writer
def test_env_writer_keeps_everything_else(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# my settings\nVAPI_API_KEY=abc\nVAPI_ASSISTANT_ID=  # filled later\nexport EMAIL_TO=a@b.co\n")
    set_env_values(p, {"VAPI_ASSISTANT_ID": "asst_9", "EMAIL_TO": "x@y.co", "NEW_KEY": "v"})
    txt = p.read_text()
    assert txt.startswith("# my settings\nVAPI_API_KEY=abc\n")
    assert "VAPI_ASSISTANT_ID=asst_9  # filled later" in txt and "EMAIL_TO=x@y.co" in txt and "NEW_KEY=v" in txt
    assert oct(p.stat().st_mode)[-3:] == "600"
    set_env_values(tmp_path / "new.env", {"A": "1"})
    assert (tmp_path / "new.env").read_text() == "A=1\n"


# ------------------------------------------------------------------ setup-vapi
def test_setup_vapi_from_scratch_with_twilio_import(tmp_path, vapi):
    env = tmp_path / ".env"
    env.write_text("VAPI_API_KEY=k\n")
    cfg = make_cfg(tmp_path, WEBHOOK_SECRET="", VAPI_ASSISTANT_ID="", VAPI_PHONE_NUMBER_ID="")
    logs = []
    written = run_setup(cfg, VapiClient("k", vapi.url), env,
                        {"number": "+14155550199", "sid": "AC123", "token": "tok"}, logs.append)
    assert set(written) == {"WEBHOOK_SECRET", "VAPI_WEBHOOK_CREDENTIAL_ID", "VAPI_PHONE_NUMBER_ID", "VAPI_ASSISTANT_ID"}
    cred = vapi.credentials[written["VAPI_WEBHOOK_CREDENTIAL_ID"]]
    plan = cred["authenticationPlan"]
    assert cred["provider"] == "custom-credential" and plan["type"] == "hmac" and plan["secretKey"] == written["WEBHOOK_SECRET"]
    assert len(written["WEBHOOK_SECRET"]) >= 40
    num = vapi.numbers[written["VAPI_PHONE_NUMBER_ID"]]
    assert num["assistantId"] is None and num["server"]["url"] == "https://calls.example.com/vapi/webhook"
    assert num["server"]["credentialId"] == written["VAPI_WEBHOOK_CREDENTIAL_ID"]
    asst = vapi.assistants["asst_new"]
    assert asst["server"]["credentialId"] == written["VAPI_WEBHOOK_CREDENTIAL_ID"]
    assert "WEBHOOK_SECRET=" in env.read_text() and "VAPI_API_KEY=k" in env.read_text()


def test_setup_vapi_is_idempotent(tmp_path, vapi):
    env = tmp_path / ".env"
    cfg = make_cfg(tmp_path, VAPI_WEBHOOK_CREDENTIAL_ID="cred_existing")
    assert run_setup(cfg, VapiClient("k", vapi.url), env, None, lambda *_: None) == {}
    assert vapi.credentials == {}                                    # nothing new created
    assert any(r["method"] == "PATCH" and r["path"] == "/assistant/asst_1" for r in vapi.requests)
    assert vapi.numbers["pn_1"]["assistantId"] is None and not env.exists()   # nothing new to save


def test_setup_vapi_partial_failure_keeps_created_ids(tmp_path, vapi):
    env = tmp_path / ".env"
    cfg = make_cfg(tmp_path, WEBHOOK_SECRET="", VAPI_PHONE_NUMBER_ID="pn_missing")
    with pytest.raises(Exception):
        run_setup(cfg, VapiClient("k", vapi.url), env, None, lambda *_: None)
    txt = env.read_text()
    assert "WEBHOOK_SECRET=" in txt and "VAPI_WEBHOOK_CREDENTIAL_ID=cred_" in txt     # nothing orphaned
    secret = re.search(r"WEBHOOK_SECRET=(\S+)", txt).group(1)
    cred = vapi.credentials[re.search(r"VAPI_WEBHOOK_CREDENTIAL_ID=(\S+)", txt).group(1)]
    assert cred["authenticationPlan"]["secretKey"] == secret


def test_setup_vapi_needs_a_number(tmp_path, vapi):
    cfg = make_cfg(tmp_path, VAPI_PHONE_NUMBER_ID="")
    with pytest.raises(RuntimeError, match="TWILIO_NUMBER"):
        run_setup(cfg, VapiClient("k", vapi.url), tmp_path / ".env", {"number": "", "sid": "", "token": ""},
                  lambda *_: None)


def test_setup_vapi_inbound_off_pins_assistant(tmp_path, vapi):
    cfg = make_cfg(tmp_path, INBOUND_ENABLED="false", VAPI_WEBHOOK_CREDENTIAL_ID="c1")
    run_setup(cfg, VapiClient("k", vapi.url), tmp_path / ".env", None, lambda *_: None)
    assert vapi.numbers["pn_1"]["assistantId"] == "asst_1"


# ------------------------------------------------------------------ signing modes
def test_body_only_signature_mode(cfg):
    raw = b'{"message": {"type": "x"}}'
    sig = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    assert verify(cfg, {"x-signature": sig}, raw)[0]
    assert not verify(cfg, {"x-signature": sig}, raw + b" ")[0]
    # a timestamped signature can't be replayed without its timestamp, nor with a stale one
    h = sign(raw)
    assert not verify(cfg, {"x-signature": h["x-signature"]}, raw)[0]
    assert not verify(cfg, sign(raw, ts_ms=1), raw)[0]


# ------------------------------------------------------------------ doctor
class LiveServer:
    def __init__(self, cfg, db):
        app = create_app(cfg, db, start_worker=False)
        self.http = make_server("127.0.0.1", 0, app, threaded=True)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


def test_doctor_all_green_except_https(tmp_path, vapi):
    smtp = SmtpSink()
    try:
        cal_file = tmp_path / "h.txt"
        cal_file.write_text("2026-12-25\n")
        cfg = make_cfg(tmp_path, VAPI_WEBHOOK_CREDENTIAL_ID="cred_1", SMTP_PORT=smtp.port, HOLIDAYS_FILE=str(cal_file),
                       TRANSFER_NUMBER="+919999988888", MEETING_LINK="https://meet.google.com/x")
        db = DB(cfg.db_path)
        srv = LiveServer(cfg, db)
        cfg.public_base_url = srv.url
        run_setup(cfg, VapiClient("k", vapi.url), tmp_path / ".env", None, lambda *_: None)
        rep = check(cfg, db, VapiClient("k", vapi.url), smtp_send_test=True)
        text = "\n".join(rep.lines())
        fails = [i for i in rep.items if i[0] == FAIL]
        assert fails == [(FAIL, "Server", "PUBLIC_BASE_URL must use https:// (Vapi requires it)")], text
        for expect in ["routes to your server", "signed requests accepted, unsigned requests refused",
                       "SMTP login works and a test email was sent", "assistant points at your server"]:
            assert expect in text
        assert "doctor test email" in smtp.messages[0]
        assert any(i[0] == WARN and "foreign" in i[2] for i in rep.items)       # +1 caller id note
        srv.http.shutdown()
    finally:
        smtp.close()


def test_doctor_catches_every_misconfiguration(tmp_path, vapi):
    cfg = make_cfg(tmp_path, SMTP_PORT="9", CALENDAR_ICS_URL="https://127.0.0.1:9/x.ics", MODE="cold",
                   ALLOWED_COUNTRY_CODES="91,971")
    db = DB(cfg.db_path)
    db.set_setting("paused", "manual")
    vapi.numbers["pn_1"].update(number="+919876543210", provider="twilio", assistantId="asst_x",
                                server={"url": "https://old.example.com"})
    rep = check(cfg, db, VapiClient("k", vapi.url), http=requests)
    text = "\n".join(rep.lines())
    for expect in ["MODE=cold needs REGISTERED_140_NUMBER", "Twilio cannot place calls to India from an Indian number",
                   "callers won't be recognised", "assistant sends webhooks to nowhere",
                   "cannot connect to 127.0.0.1:9", "cannot read the calendar feed", "UAE rules require",
                   "paused: manual", "cannot reach https://calls.example.com"]:
        assert expect in text, expect
    assert rep.failed


def test_doctor_bad_api_key_and_unsigned_server(tmp_path, vapi):
    cfg = make_cfg(tmp_path, WEBHOOK_AUTH="none")
    db = DB(cfg.db_path)
    srv = LiveServer(cfg, db)
    cfg.public_base_url = srv.url
    vapi.fail_paths["/assistant"] = 401
    rep = check(cfg, db, VapiClient("bad", vapi.url))
    text = "\n".join(rep.lines())
    assert "(API key wrong?)" in text and "accepts unsigned requests" in text
    srv.http.shutdown()


def test_doctor_gmail_wrong_password(tmp_path):
    import smtplib

    class BadLogin(smtplib.SMTP):
        def __init__(self, *a, **k):
            pass

        def ehlo(self, *a):
            return (250, b"")

        def has_extn(self, x):
            return False

        def login(self, *a):
            raise smtplib.SMTPAuthenticationError(535, b"bad")
    cfg = make_cfg(tmp_path, SMTP_USER="me@gmail.com", SMTP_PASSWORD="normal-password")
    import callagent.doctor as doc
    orig = doc.smtplib.SMTP
    doc.smtplib.SMTP = BadLogin
    try:
        rep = check(cfg, DB(cfg.db_path), None)
    finally:
        doc.smtplib.SMTP = orig
    assert any("App Password" in m for s, a, m in rep.items if s == FAIL)


# ------------------------------------------------------------------ privacy
def test_forget_erases_everything_but_keeps_block(tmp_path, vapi):
    cfg = make_cfg(tmp_path)
    db = DB(cfg.db_path)
    app = create_app(cfg, db, start_worker=False, now_fn=lambda: TUE_11).test_client()
    p = "+919876543210"
    db.upsert_lead(lead(p), TUE_11)
    db.add_call("call_1", p, TUE_11)

    def post(payload):
        body = json.dumps(payload).encode()
        return app.post("/vapi/webhook", data=body, headers=sign(body))
    book_flow(post, "call_1")
    post(eocr("call_1", outcome="meeting_booked", summary="Ravi from Acme wants a bot"))
    db.upsert_lead(lead("+919000000001", first_name="Other", last_name="Person", email="o@p.in"), TUE_11)
    out = forget(db, cfg, p, TUE_11, VapiClient("k", vapi.url))
    assert out["calls"] == 1 and out["meetings"] == 1 and vapi.deleted_calls == ["call_1"]
    assert db.get_lead(p) is None and db.is_dnc(p)
    assert db.one("SELECT reason FROM dnc WHERE phone=?", (p,))["reason"] == "erased on request"
    dump = "\n".join(str(tuple(r)) for t in ("calls", "tool_events", "leads") for r in db.q(f"SELECT * FROM {t}"))
    assert "Ravi" not in dump and "ravi@acme.in" not in dump
    left = db.q("SELECT kind FROM outbox")
    assert [r["kind"] for r in left] == ["prospect:meeting_cancelled"]        # Abdul's calendar must still be told
    assert db.get_lead("+919000000001") is not None                          # nobody else touched
    db.upsert_lead(lead(p), TUE_11 + timedelta(days=1))                       # re-imported by mistake later
    from callagent.rules import eligibility
    assert eligibility(db, cfg, p, TUE_11 + timedelta(days=1))[1] == "on do-not-call list"


def test_forget_reports_vapi_errors(tmp_path, vapi):
    cfg = make_cfg(tmp_path)
    db = DB(cfg.db_path)
    db.upsert_lead(lead(), TUE_11)
    db.add_call("c1", "+919876543210", TUE_11)
    vapi.fail_paths["/call/"] = 500
    out = forget(db, cfg, "+919876543210", TUE_11, VapiClient("k", vapi.url))
    assert out["vapi_errors"] and db.get_lead("+919876543210") is None


def test_purge_keeps_stats(tmp_path):
    cfg = make_cfg(tmp_path)
    db = DB(cfg.db_path)
    app = create_app(cfg, db, start_worker=False, now_fn=lambda: TUE_11).test_client()
    db.upsert_lead(lead(), TUE_11)
    db.add_call("old", "+919876543210", TUE_11 - timedelta(days=200))
    db.add_call("new", "+919876543210", TUE_11)
    for cid in ("old", "new"):
        body = json.dumps(eocr(cid, outcome="not_interested")).encode()
        app.post("/vapi/webhook", data=body, headers=sign(body))
    db.x("UPDATE outbox SET sent_at=?", (iso(TUE_11 - timedelta(days=199)),))
    out = purge(db, 180, TUE_11)
    assert out["calls"] == 1 and out["emails"] == 2
    old, new = db.get_call("old"), db.get_call("new")
    assert old["transcript"] == "" and old["recording_url"] == "" and old["outcome"] == "not_interested"
    assert new["transcript"] != ""
