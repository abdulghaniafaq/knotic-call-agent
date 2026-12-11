"""Dev tests: phone parsing, CSV import, config, rules, assistant build."""
import json
from datetime import date, timedelta

import pytest

from callagent.assistant import PER_CALL_VARS, build_assistant, call_variables
from callagent.config import Config, load_dotenv
from callagent.db import DB
from callagent.leads import read_leads
from callagent.phone import PhoneError, normalise
from callagent.rules import calling_window, eligibility, resolve_stale
from conftest import TUE_11, ist, lead, make_cfg

# ---------------------------------------------------------------- phones
@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "+919876543210"),
    ("+91 98765 43210", "+919876543210"),
    ("+91-98765-43210", "+919876543210"),
    ("(+91) 98765 43210", "+919876543210"),
    ("919876543210", "+919876543210"),
    ("09876543210", "+919876543210"),
    ("0091 9876543210", "+919876543210"),
    ("+91 0 9876543210", "+919876543210"),
    ("022 2345 6789", "+912223456789"),        # Mumbai landline
    ("+91 80 4123 4567", "+918041234567"),     # Bengaluru landline
    ("98765 43210 ext 22", "+919876543210"),
    ("98765 43210 x22", "+919876543210"),
    ("abc, 9876543210", "+919876543210"),      # first bad, second good
    ("9876543210 / 9123456789", "+919876543210"),
    ("  9876543210  ", "+919876543210"),
    (" 9876543210", "+919876543210"),     # non-breaking space from Excel
])
def test_phone_valid(raw, expected):
    assert normalise(raw, ["91"]) == expected


@pytest.mark.parametrize("raw", [
    "", None, "   ", "abc", "12345", "98765432", "987654321012345", "1800 123 4567", "+91 1234567890",
    "0000000000", "+971 50 123 4567", "+1 415 555 0100", "N/A", "+91 98765 4321",
])
def test_phone_invalid(raw):
    with pytest.raises(PhoneError):
        normalise(raw, ["91"])


def test_phone_other_country_when_allowed():
    assert normalise("+971 50 123 4567", ["91", "971"]) == "+971501234567"


# ---------------------------------------------------------------- CSV import
def test_csv_our_template():
    text = ("first_name,last_name,company,title,email,phone,consent,consent_source,notes\n"
            "Ravi,Kumar,Acme,COO,RAVI@ACME.IN,9876543210,yes,replied,\n")
    r = read_leads(text, ["91"])
    assert len(r.leads) == 1 and not r.rejected
    l = r.leads[0]
    assert l["phone"] == "+919876543210" and l["email"] == "ravi@acme.in" and l["consent"] == "yes"


def test_csv_apollo_headers_bom_and_fallback_phone():
    text = ("﻿First Name,Last Name,Title,Company,Email,Mobile Phone,Corporate Phone\n"
            "Asha,Rao,Head of Sales,\"Rao, Sons & Co\",asha@rao.in,,+91 80 4123 4567\n")
    r = read_leads(text, ["91"])
    assert r.leads[0]["phone"] == "+918041234567"
    assert r.leads[0]["company"] == "Rao, Sons & Co"
    assert r.leads[0]["consent"] == "no"      # Apollo exports carry no consent


def test_csv_rejects_dupes_blanks_and_bad_rows():
    text = ("Name,Phone,Consent,Email\n"
            "Ravi Kumar,9876543210,Yes,bad-email\n"
            ",,,\n"
            "Ravi Again,+91 98765 43210,yes,\n"
            "No Phone,,yes,\n"
            "Toll Free,1800 123 4567,yes,\n"
            "Ünïcode Nàme,9123456789,TRUE,u@x.in\n")
    r = read_leads(text, ["91"])
    assert [l["phone"] for l in r.leads] == ["+919876543210", "+919123456789"]
    assert r.leads[0]["first_name"] == "Ravi" and r.leads[0]["last_name"] == "Kumar"
    assert r.leads[0]["email"] == ""          # invalid email dropped
    assert r.leads[1]["first_name"] == "Ünïcode" and r.leads[1]["consent"] == "yes"
    assert len(r.duplicates) == 1
    assert {x[1] for x in r.rejected} == {"No Phone", "Toll Free"}


def test_csv_semicolon_and_no_phone_column():
    r = read_leads("name;phone;consent\nA B;9876543210;yes\n", ["91"])
    assert r.leads[0]["phone"] == "+919876543210"
    r = read_leads("name,email\nA,a@b.co\n", ["91"])
    assert not r.leads and "no phone column" in r.rejected[0][2]
    assert read_leads("", ["91"]).leads == []
    assert read_leads("﻿", ["91"]).leads == []


def test_csv_header_only():
    r = read_leads("first_name,phone\n", ["91"])
    assert r.leads == [] and r.rejected == []


# ---------------------------------------------------------------- config
def test_config_defaults_and_errors(tmp_path):
    c = Config.from_env({})
    assert c.mode == "warm" and c.call_days == [0, 1, 2, 3, 4] and c.max_attempts_per_week == 2
    bad = Config.from_env({"CALL_START": "25:00", "MAX_ATTEMPTS_PER_DAY": "two", "CALL_DAYS": "Mon,Funday",
                           "HOLIDAYS": "2027-01-26,26/01/2027", "TIMEZONE": "Mars/Base"})
    joined = " ".join(bad.load_errors)
    for frag in ["CALL_START", "MAX_ATTEMPTS_PER_DAY", "Funday", "26/01/2027", "Mars/Base"]:
        assert frag in joined
    assert date(2027, 1, 26) in bad.holidays


def test_config_blocks_cold_without_140(tmp_path):
    c = make_cfg(tmp_path, MODE="cold")
    assert any("140" in p for p in c.problems("dial"))
    c = make_cfg(tmp_path, MODE="cold", REGISTERED_140_NUMBER="true")
    assert not c.problems("dial")


def test_config_missing_keys(tmp_path):
    c = Config.from_env({})
    probs = " ".join(c.problems("dial"))
    assert "VAPI_API_KEY" in probs and "VAPI_ASSISTANT_ID" in probs
    assert "WEBHOOK_SECRET" in " ".join(c.problems("server"))
    assert "EMAIL_TO" in " ".join(c.problems("email"))
    assert "https://" in " ".join(c.problems("setup"))
    c2 = Config.from_env({"CALL_START": "18:00", "CALL_END": "10:00"})
    assert any("earlier" in p for p in c2.problems("dial"))


def test_dotenv_loader(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# comment\nA=1\nexport B='two words'\nC=\"x\"\nD=val # trailing\nBROKEN\nA=override\n")
    env = {"C": "keep"}
    load_dotenv(p, env)
    assert env == {"A": "1", "B": "two words", "C": "keep", "D": "val"}


def test_dotenv_empty_value_with_comment(tmp_path):
    p = tmp_path / ".env"
    p.write_text("VAPI_API_KEY=                 # private key\nURL=https://x.y/#frag\nN=5   # five\n")
    env = {}
    load_dotenv(p, env)
    assert env == {"VAPI_API_KEY": "", "URL": "https://x.y/#frag", "N": "5"}


def test_example_env_file_is_clean():
    from callagent.config import ROOT
    env = {}
    load_dotenv(ROOT / ".env.example", env)
    assert all(not v.startswith("#") for v in env.values())
    c = Config.from_env(env)
    assert c.load_errors == [] and c.vapi_api_key == "" and c.mode == "warm"


def test_holidays_file(tmp_path):
    f = tmp_path / "h.txt"
    f.write_text("2027-01-26  # Republic Day\n\n2027-08-15\n")
    c = make_cfg(tmp_path, HOLIDAYS_FILE=str(f))
    assert c.holidays == {date(2027, 1, 26), date(2027, 8, 15)}
    c2 = Config.from_env({"HOLIDAYS_FILE": str(tmp_path / "missing.txt")})
    assert any("not found" in e for e in c2.load_errors)


# ---------------------------------------------------------------- calling window
@pytest.mark.parametrize("when,ok", [
    (ist(2026, 12, 15, 9, 59), False),   # before 10:00
    (ist(2026, 12, 15, 10, 0), True),
    (ist(2026, 12, 15, 17, 55), True),   # 17:55 + 5 min = 18:00 exactly
    (ist(2026, 12, 15, 17, 56), False),  # would run past 18:00
    (ist(2026, 12, 15, 18, 0), False),
    (ist(2026, 12, 15, 23, 30), False),
    (ist(2026, 12, 19, 11, 0), False),   # Saturday
    (ist(2026, 12, 20, 11, 0), False),   # Sunday
    (ist(2026, 12, 14, 11, 0), True),    # Monday
])
def test_window(cfg, when, ok):
    assert calling_window(cfg, when)[0] is ok


def test_window_holiday_and_custom_days(tmp_path):
    c = make_cfg(tmp_path, HOLIDAYS="2026-12-15", CALL_DAYS="Mon,Tue,Wed,Thu,Fri,Sat")
    assert calling_window(c, TUE_11) == (False, "15 Dec 2026 is a holiday")
    assert calling_window(c, ist(2026, 12, 19, 11))[0] is True


def test_window_uses_ist_not_utc(cfg):
    # 04:20 UTC = 09:50 IST -> closed even though UTC "looks" like morning
    from datetime import datetime, timezone
    assert calling_window(cfg, datetime(2026, 12, 15, 4, 20, tzinfo=timezone.utc))[0] is False
    assert calling_window(cfg, datetime(2026, 12, 15, 4, 31, tzinfo=timezone.utc))[0] is True


# ---------------------------------------------------------------- eligibility
def test_eligibility_rules(cfg, db):
    db.upsert_lead(lead(), TUE_11)
    assert eligibility(db, cfg, "+919876543210", TUE_11) == (True, "ok")
    assert eligibility(db, cfg, "+919999999999", TUE_11)[1] == "not in lead list"

    db.upsert_lead(lead("+919000000001", consent="no"), TUE_11)
    assert "no consent" in eligibility(db, cfg, "+919000000001", TUE_11)[1]

    db.upsert_lead(lead("+919000000002"), TUE_11)
    db.add_dnc("+919000000002", "asked", "test", TUE_11)
    assert eligibility(db, cfg, "+919000000002", TUE_11)[1] == "on do-not-call list"

    db.upsert_lead(lead("+919000000003"), TUE_11)
    db.set_status("+919000000003", "done")
    assert eligibility(db, cfg, "+919000000003", TUE_11)[1] == "status is done"


def test_dnc_before_import_still_blocks(cfg, db):
    db.add_dnc("+919000000009", "asked earlier", "manual", TUE_11)
    db.upsert_lead(lead("+919000000009"), TUE_11)
    assert eligibility(db, cfg, "+919000000009", TUE_11)[1] == "on do-not-call list"


def test_attempt_limits(cfg, db):
    p = "+919876543210"
    db.upsert_lead(lead(p), TUE_11)
    db.add_call("c1", p, TUE_11 - timedelta(hours=1))
    db.set_status(p, "retry")
    assert eligibility(db, cfg, p, TUE_11)[1] == "daily attempt limit reached"
    # next day: second attempt this week allowed
    wed = TUE_11 + timedelta(days=1)
    assert eligibility(db, cfg, p, wed) == (True, "ok")
    db.add_call("c2", p, wed)
    thu = TUE_11 + timedelta(days=2)
    assert eligibility(db, cfg, p, thu)[1] == "weekly attempt limit reached"
    # 7 days after the first attempt the weekly window has moved on, but total cap (3) still allows one
    later = TUE_11 + timedelta(days=7, minutes=1)
    assert eligibility(db, cfg, p, later) == (True, "ok")
    db.add_call("c3", p, later)
    much_later = TUE_11 + timedelta(days=30)
    assert eligibility(db, cfg, p, much_later)[1] == "total attempt limit reached"


def test_daily_limit_resets_at_ist_midnight(cfg, db):
    p = "+919876543210"
    db.upsert_lead(lead(p), TUE_11)
    db.add_call("c1", p, ist(2026, 12, 15, 17, 50))
    # the daily count is per India day: the 16th starts at 00:00 IST (18:30 UTC on the 15th)
    day16 = ist(2026, 12, 16, 0, 0)
    assert db.attempts_since(p, day16) == 0
    assert db.attempts_since(p, ist(2026, 12, 15, 0, 0)) == 1
    assert eligibility(db, cfg, p, ist(2026, 12, 16, 10, 0)) == (True, "ok")
    # still outside calling hours at 00:10 even though it's a new day
    assert "outside calling hours" in eligibility(db, cfg, p, ist(2026, 12, 16, 0, 10))[1]


def test_cold_mode_rules(tmp_path):
    c = make_cfg(tmp_path, MODE="cold")
    d = DB(c.db_path)
    d.upsert_lead(lead(consent="no", ncpr_checked="yes"), TUE_11)
    assert "140" in eligibility(d, c, "+919876543210", TUE_11)[1]
    c2 = make_cfg(tmp_path, MODE="cold", REGISTERED_140_NUMBER="yes")
    assert eligibility(d, c2, "+919876543210", TUE_11) == (True, "ok")
    d.upsert_lead(lead("+919000000001", consent="no", ncpr_checked="no"), TUE_11)
    assert "NCPR" in eligibility(d, c2, "+919000000001", TUE_11)[1]


def test_stale_in_progress(cfg, db):
    p = "+919876543210"
    db.upsert_lead(lead(p), TUE_11)
    db.add_call("c1", p, TUE_11)
    db.set_status(p, "in_progress")
    resolve_stale(db, cfg, p, TUE_11 + timedelta(minutes=30))
    assert db.get_lead(p)["status"] == "in_progress"           # still waiting
    resolve_stale(db, cfg, p, TUE_11 + timedelta(minutes=121))
    assert db.get_lead(p)["status"] == "retry"
    assert db.get_call("c1")["state"] == "report_missing"


def test_upsert_keeps_status_and_fills_blanks(cfg, db):
    db.upsert_lead(lead(), TUE_11)
    db.set_status("+919876543210", "done")
    assert db.upsert_lead(lead(email="", title="CEO"), TUE_11) == "updated"
    l = db.get_lead("+919876543210")
    assert l["status"] == "done" and l["email"] == "ravi@acme.in" and l["title"] == "CEO"


# ---------------------------------------------------------------- assistant
def test_assistant_build_warm(cfg):
    a = build_assistant(cfg)
    s = json.dumps(a)
    assert "[[" not in s
    assert a["server"]["url"] == "https://calls.example.com/vapi/webhook"
    assert a["firstMessage"] == "{{opening_line}}"          # composed per lead by the dialler (openings.py)
    prompt = a["model"]["messages"][0]["content"]
    assert "Never claim or imply that you are human" in prompt
    assert "Never quote prices" in prompt and "mark_do_not_call" in prompt
    assert "AI lead agents" in prompt            # services injected
    tool_names = {t.get("function", {}).get("name") or t["type"] for t in a["model"]["tools"]}
    assert tool_names == {"check_availability", "book_meeting", "schedule_callback", "send_info",
                          "mark_do_not_call", "endCall"}
    # every per-call variable used in the prompt or messages is one the dialer sends
    import re
    used = set(re.findall(r"\{\{(\w+)\}\}", s))
    assert used <= set(PER_CALL_VARS), used - set(PER_CALL_VARS)
    assert "end-of-call-report" in a["serverMessages"] and "tool-calls" in a["serverMessages"]
    enum = a["analysisPlan"]["structuredDataPlan"]["schema"]["properties"]["outcome"]["enum"]
    from callagent.reports import OUTCOMES
    assert set(enum) == OUTCOMES


def test_assistant_build_cold_and_credential(tmp_path):
    c = make_cfg(tmp_path, MODE="cold", REGISTERED_140_NUMBER="true", VAPI_WEBHOOK_CREDENTIAL_ID="cred_9")
    a = build_assistant(c)
    assert a["firstMessage"] == "{{opening_line}}"
    assert a["server"]["credentialId"] == "cred_9"


def test_call_variables_missing_fields(cfg, db):
    db.upsert_lead(lead(first_name="", last_name="", company="", title="", consent_source="", notes=""), TUE_11)
    v = call_variables(db.get_lead("+919876543210"), "warm", cfg, TUE_11)
    assert v["now_local"] == "Tuesday, 15 December 2026, 11:00 AM" and v["transfer_available"] == "no"
    assert v["greeting_name"] == "there" and v["company"] == "your company"
    assert v["contact_name"] == "the person who answers" and v["title_phrase"] == "role not known"
    assert set(v) == set(PER_CALL_VARS) and all(isinstance(x, str) and x for x in v.values())
    db.upsert_lead(lead("+919000000001", notes="Wants WhatsApp bot"), TUE_11)
    v2 = call_variables(db.get_lead("+919000000001"), "warm")
    assert "replied to email 9 Dec" in v2["call_context"] and "WhatsApp bot" in v2["call_context"]
