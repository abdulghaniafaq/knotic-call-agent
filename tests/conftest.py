import hashlib
import hmac
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from callagent.config import Config  # noqa: E402
from callagent.db import DB  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
SECRET = "test-secret-123"


def ist(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=IST).astimezone(timezone.utc)


# Tue 15 Dec 2026, 11:00 IST: inside calling hours
TUE_11 = ist(2026, 12, 15, 11)


def make_cfg(tmp_path, **over) -> Config:
    env = {
        "VAPI_API_KEY": "vk_test", "VAPI_ASSISTANT_ID": "asst_1", "VAPI_PHONE_NUMBER_ID": "pn_1",
        "WEBHOOK_SECRET": SECRET, "EMAIL_TO": "abdul@example.com", "SMTP_HOST": "127.0.0.1",
        "DB_PATH": str(tmp_path / "t.db"), "SECONDS_BETWEEN_CALLS": "0",
        "PUBLIC_BASE_URL": "https://calls.example.com",
    }
    env.update({k: str(v) for k, v in over.items()})
    cfg = Config.from_env(env)
    assert not cfg.load_errors, cfg.load_errors
    return cfg


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def db(cfg):
    return DB(cfg.db_path)


def lead(phone="+919876543210", **kw):
    base = dict(phone=phone, first_name="Ravi", last_name="Kumar", company="Acme Realty Pvt Ltd",
                title="COO", email="ravi@acme.in", consent="yes", consent_source="replied to email 9 Dec",
                ncpr_checked="no", notes="")
    base.update(kw)
    return base


def sign(body: bytes, secret=SECRET, ts_ms=None):
    ts = str(int(time.time() * 1000) if ts_ms is None else ts_ms)
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"x-timestamp": ts, "x-signature": sig, "Content-Type": "application/json"}


def eocr(call_id, number="+919876543210", ended="customer-ended-call", outcome="not_interested",
         interest="cold", conversation=True, summary="Prospect said no.", extra_sd=None, **kw):
    msgs = [{"role": "system", "message": "prompt"}, {"role": "bot", "message": "Hi Ravi, this is Aria..."}]
    transcript = "AI: Hi Ravi, this is Aria, an AI assistant..."
    if conversation:
        msgs.append({"role": "user", "message": "Hello, yes tell me."})
        transcript += "\nUser: Hello, yes tell me."
    sd = {"outcome": outcome, "interest_level": interest, "next_step": "none"}
    sd.update(extra_sd or {})
    m = {
        "type": "end-of-call-report",
        "endedReason": ended,
        "startedAt": "2026-12-15T05:30:05.000Z",
        "endedAt": "2026-12-15T05:32:20.000Z",
        "cost": 0.21,
        "customer": {"number": number},
        "call": {"id": call_id},
        "artifact": {"transcript": transcript, "messages": msgs,
                     "recordingUrl": "https://storage.vapi.ai/rec.wav"},
        "analysis": {"summary": summary, "structuredData": sd},
    }
    m.update(kw)
    return {"message": m}


def toolcall(call_id, name, args, tc_id="tc_1", number="+919876543210", as_string=False):
    return {"message": {"type": "tool-calls", "call": {"id": call_id}, "customer": {"number": number},
                        "toolCallList": [{"id": tc_id, "type": "function",
                                          "function": {"name": name,
                                                       "arguments": json.dumps(args) if as_string else args}}]}}


def book_flow(post_fn, call_id, number="+919876543210", pick=0, email=None, tc="bk", notes="lead follow-up bot"):
    """Simulate the agent: check_availability, then book the chosen slot. Returns (slot_id, result text)."""
    import re
    r = post_fn(toolcall(call_id, "check_availability", {}, tc_id=tc + "-a", number=number))
    text = r.json["results"][0]["result"] if hasattr(r, "json") and not callable(r.json) else r.json()["results"][0]["result"]
    ids = re.findall(r"slot id ([0-9T:+\-]+)", text)
    assert ids, text
    args = {"slot_id": ids[pick], "notes": notes}
    if email is not None:
        args["email"] = email
    r = post_fn(toolcall(call_id, "book_meeting", args, tc_id=tc + "-b", number=number))
    res = r.json["results"][0]["result"] if hasattr(r, "json") and not callable(r.json) else r.json()["results"][0]["result"]
    return ids[pick], res
