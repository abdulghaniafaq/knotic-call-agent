"""End-to-end QA: CLI in a separate process + live webhook server over HTTP + fake Vapi + fake SMTP."""
import csv
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
from werkzeug.serving import make_server

from callagent.config import Config
from callagent.db import DB
from callagent.server import create_app
from conftest import SECRET, book_flow, eocr, sign, toolcall
from fakes import FakeVapi, SmtpSink

ROOT = Path(__file__).resolve().parent.parent

LEADS = """First Name,Last Name,Title,Company,Email,Mobile Phone,consent,consent_source
Ravi,Kumar,COO,Acme Realty Pvt Ltd,ravi@acme.in,+91 98765 43210,yes,replied to email 9 Dec
Asha,Rao,Head of Sales,Rao Estates,asha@rao.in,09123456789,yes,booked via website form
Vikram,Shah,CEO,Shah Builders,vikram@shah.in,8123456789,yes,replied to email
Neha,Iyer,MD,Iyer Homes,neha@iyer.in,7012345678,yes,LinkedIn reply
Karan,Mehta,Founder,Mehta Group,karan@mehta.in,9988776655,no,
Bad,Row,CEO,Nowhere,bad@x.in,12345,yes,
"""


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.vapi = FakeVapi()
        self.smtp = SmtpSink()
        self.env = {
            **os.environ,
            "VAPI_API_KEY": "vk_e2e", "VAPI_BASE_URL": self.vapi.url, "VAPI_ASSISTANT_ID": "asst_e2e",
            "VAPI_PHONE_NUMBER_ID": "pn_e2e", "WEBHOOK_SECRET": SECRET, "PUBLIC_BASE_URL": "https://calls.knotic.test",
            "EMAIL_TO": "abdul@knotic.co", "EMAIL_FROM": "agent@knotic.co", "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": str(self.smtp.port), "DB_PATH": str(tmp / "e2e.db"), "SECONDS_BETWEEN_CALLS": "0",
            "PYTHONPATH": str(ROOT),
        }
        cfg = Config.from_env(self.env)
        self.db = DB(cfg.db_path)
        self.clock = {"now": datetime(2026, 12, 15, 5, 30, tzinfo=timezone.utc)}   # Tue 11:00 IST
        app = create_app(cfg, self.db, start_worker=True, now_fn=lambda: self.clock["now"])
        self.worker = app.extensions["callagent"]["worker"]
        self.worker.interval = 0.2
        self.http = make_server("127.0.0.1", 0, app, threaded=True)
        self.base = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def cli(self, *args, now=None, expect=0):
        env = dict(self.env)
        if now:
            env["CALLAGENT_TEST_NOW"] = now
        p = subprocess.run([sys.executable, "-m", "callagent", *args], cwd=self.tmp, env=env,
                           capture_output=True, text=True, timeout=60)
        assert p.returncode == expect, f"{args} -> {p.returncode}\n{p.stdout}\n{p.stderr}"
        return p.stdout + p.stderr

    def vapi_posts(self, payload):
        body = json.dumps(payload).encode()
        return requests.post(self.base + "/vapi/webhook", data=body, headers=sign(body), timeout=10)

    def call_id(self, phone):
        return self.db.one("SELECT call_id FROM calls WHERE phone=? ORDER BY placed_at DESC LIMIT 1", (phone,))["call_id"]

    def wait_mail(self, n, timeout=10):
        end = time.time() + timeout
        while time.time() < end and len(self.smtp.messages) < n:
            time.sleep(0.1)
        return self.smtp.messages

    def close(self):
        self.worker.stop()
        self.http.shutdown()
        self.vapi.close()
        self.smtp.close()


@pytest.fixture
def e2e(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


TUE = "2026-12-15T11:00:00+05:30"
WED = "2026-12-16T11:00:00+05:30"
SAT = "2026-12-19T11:00:00+05:30"


def test_full_journey(e2e, tmp_path):
    ravi, asha, vikram, neha, karan = "+919876543210", "+919123456789", "+918123456789", "+917012345678", "+919988776655"
    (tmp_path / "leads.csv").write_text(LEADS, encoding="utf-8")

    # 1. import
    out = e2e.cli("import", "leads.csv")
    assert "Imported 5 new lead(s)" in out and "Rejected 1 row(s)" in out and "row 7 Bad Row" in out
    assert "1 lead(s) have no consent=yes" in out

    # 2. weekend: nothing is dialled
    out = e2e.cli("dial", now=SAT)
    assert "outside calling hours" in out and e2e.vapi.calls() == []

    # 3. dry run on Tuesday shows who would be called, dials nobody
    out = e2e.cli("dial", "--dry-run", now=TUE)
    assert out.count("(dry run)") == 4 and "no consent" in out and e2e.vapi.calls() == []

    # 4. real run on Tuesday
    out = e2e.cli("dial", now=TUE)
    assert "Placed 4 call(s)" in out
    dialled = [c["customer"]["number"] for c in e2e.vapi.calls()]
    assert dialled == [ravi, asha, vikram, neha] and karan not in dialled
    vars_ = e2e.vapi.calls()[1]["assistantOverrides"]["variableValues"]
    assert vars_["greeting_name"] == "Asha" and "booked via website form" in vars_["call_context"]

    # 5. Vapi talks to the live webhook during and after the calls
    _, res = book_flow(e2e.vapi_posts, e2e.call_id(ravi), ravi, notes="WhatsApp lead bot")
    assert "ravi@acme.in" in res
    assert e2e.vapi_posts(eocr(e2e.call_id(ravi), ravi, ended="assistant-ended-call", outcome="meeting_booked",
                               interest="hot", summary="Ravi wants a WhatsApp lead bot. Meeting Thu 4 PM.",
                               extra_sd={"pain_points": "Leads from portals answered late",
                                         "next_step": "Send invite"})).status_code == 200

    assert e2e.vapi_posts(eocr(e2e.call_id(asha), asha, outcome="not_interested", interest="cold",
                               summary="Asha has an in-house team.")).status_code == 200

    r = e2e.vapi_posts(toolcall(e2e.call_id(vikram), "mark_do_not_call", {"reason": "please don't call"}, tc_id="t2",
                                number=vikram))
    assert "will not be called" in r.json()["results"][0]["result"]
    e2e.vapi_posts(eocr(e2e.call_id(vikram), vikram, outcome="do_not_call", interest="none"))

    e2e.vapi_posts(eocr(e2e.call_id(neha), neha, ended="customer-did-not-answer", conversation=False))
    # Vapi retry delivers the same report again
    e2e.vapi_posts(eocr(e2e.call_id(neha), neha, ended="customer-did-not-answer", conversation=False))

    # unsigned request from someone else is refused
    assert requests.post(e2e.base + "/vapi/webhook", json=eocr("x", ravi), timeout=5).status_code == 401

    # 6. emails: invite to Ravi, 3 call reports (no-answer not emailed by default), voicemail-free so no follow-up
    mails = e2e.wait_mail(4)
    assert len(mails) == 4
    joined = "\n".join(m.replace("=\r\n", "") for m in mails)
    assert "Meeting booked: Ravi Kumar" in joined and "Wed 16 Dec, 2:00 PM IST" not in joined
    assert "Tue 15 Dec, 2:00 PM IST" in joined and "BEGIN:VCALENDAR" in joined
    assert "Not interested: Asha Rao" in joined and "Asked not to be called: Vikram Shah" in joined

    # 7. statuses
    st = {r["phone"]: r["status"] for r in e2e.db.q("SELECT phone, status FROM leads")}
    assert st == {ravi: "done", asha: "done", vikram: "dnc", neha: "retry", karan: "new"}

    # 8. daily digest
    out = e2e.cli("digest", "--date", "2026-12-15")
    assert "queued" in out and "sent 1" in out
    digest = e2e.smtp.messages[-1]
    assert "Daily report Tue 15 Dec 2026: 4 call(s), 1 meeting(s) booked" in digest.replace("\r\n ", " ").replace("=\r\n", "")
    out = e2e.cli("digest", "--date", "2026-12-15")
    assert "already sent" in out

    # 9. same day again: nobody (Neha hit today's limit, Vikram DNC, others done, Karan no consent)
    out = e2e.cli("dial", now="2026-12-15T15:00:00+05:30")
    assert "Placed 0 call(s)" in out and "daily attempt limit" in out

    # 10. CSV re-import with Vikram marked consent=yes again must NOT revive him
    e2e.cli("import", "leads.csv")
    out = e2e.cli("dial", now=WED)
    assert "Placed 1 call(s)" in out and neha in out and vikram not in out
    assert [c["customer"]["number"] for c in e2e.vapi.calls()][-1] == neha
    assert [c["customer"]["number"] for c in e2e.vapi.calls()].count(vikram) == 1   # only the first call

    # 11. manual DNC + requeue protection
    out = e2e.cli("requeue", vikram, expect=1)
    assert "do-not-call" in out
    out = e2e.cli("dnc", "add", "+91 91234 56789", "--reason", "asked by email")
    assert "+919123456789 added" in out
    assert "+918123456789" in e2e.cli("dnc", "list")

    # 12. export
    e2e.cli("export", "out.csv")
    rows = list(csv.DictReader(open(tmp_path / "out.csv", encoding="utf-8-sig")))
    by = {r["phone"]: r for r in rows}
    assert by[ravi]["outcome"] == "meeting_booked" and by[ravi]["meeting_time"] == "Tue 15 Dec, 2:00 PM IST"
    assert by[vikram]["status"] == "dnc"

    out = e2e.cli("status")
    assert "dnc" in out and "done" in out


def test_setup_assistant_create_and_update(e2e):
    out = e2e.cli("setup-assistant", "--print")
    a = json.loads(out)
    assert a["server"]["url"] == "https://calls.knotic.test/vapi/webhook"
    e2e.env["VAPI_ASSISTANT_ID"] = ""
    out = e2e.cli("setup-assistant")
    assert "Created assistant asst_new" in out
    e2e.env["VAPI_ASSISTANT_ID"] = "asst_e2e"
    out = e2e.cli("setup-assistant")
    assert "Updated assistant asst_e2e" in out
    reqs = e2e.vapi.requests
    assert reqs[-2]["method"] == "POST" and reqs[-1]["method"] == "PATCH"
    assert reqs[-1]["path"] == "/assistant/asst_e2e"
    assert reqs[-1]["body"]["model"]["messages"][0]["content"].startswith("# Role")


def test_cli_refuses_bad_settings(e2e):
    e2e.env["VAPI_API_KEY"] = ""
    out = e2e.cli("dial", now=TUE, expect=2)
    assert "VAPI_API_KEY is not set" in out
    e2e.env["MODE"] = "cold"
    e2e.env["VAPI_API_KEY"] = "k"
    out = e2e.cli("dial", now=TUE, expect=2)
    assert "140-series" in out
    e2e.env["WEBHOOK_SECRET"] = ""
    out = e2e.cli("serve", expect=2)
    assert "WEBHOOK_SECRET" in out
    out = e2e.cli("import", "missing.csv", expect=1)
    assert "File not found" in out
    out = e2e.cli("dnc", "add", "abc", expect=1)
    assert "Bad number" in out


def test_import_excel_style_file(e2e, tmp_path):
    # Excel on Windows often saves CSV as cp1252 with semicolons
    (tmp_path / "x.csv").write_bytes("Name;Phone;Consent\nJosé Núñez;9876543210;Yes\n".encode("cp1252"))
    out = e2e.cli("import", "x.csv")
    assert "Imported 1 new lead(s)" in out
    assert e2e.db.get_lead("+919876543210")["first_name"] == "José"


def test_concurrent_webhooks_while_dialling(e2e, tmp_path):
    """40 reports + 40 tool calls hit the live server in parallel while the dialler runs in another process."""
    from concurrent.futures import ThreadPoolExecutor
    rows = ["first_name,phone,consent"] + [f"P{i},+9180000{i:05d},yes" for i in range(80)]
    (tmp_path / "many.csv").write_text("\n".join(rows))
    e2e.cli("import", "many.csv")
    e2e.cli("dial", "--max", "40", now=TUE)
    placed = e2e.db.q("SELECT call_id, phone FROM calls")
    assert len(placed) == 40
    payloads = []
    for i, r in enumerate(placed):
        payloads.append(toolcall(r["call_id"], "send_info", {"email": f"p{i}@x.in"}, tc_id=f"tc{i}", number=r["phone"]))
        payloads.append(eocr(r["call_id"], r["phone"], outcome="interested_send_info", interest="warm"))
        payloads.append(eocr(r["call_id"], r["phone"], outcome="interested_send_info", interest="warm"))  # duplicate
    with ThreadPoolExecutor(16) as pool:
        dial = pool.submit(e2e.cli, "dial", "--max", "40", now="2026-12-15T12:00:00+05:30")
        codes = list(pool.map(lambda p: e2e.vapi_posts(p).status_code, payloads))
        dial.result()
    assert set(codes) == {200}
    done = e2e.db.one("SELECT COUNT(*) c FROM calls WHERE report_received_at IS NOT NULL")["c"]
    assert done == 40
    assert e2e.db.one("SELECT COUNT(*) c FROM outbox WHERE kind='call'")["c"] == 40      # one report per call
    assert e2e.db.one("SELECT COUNT(*) c FROM outbox WHERE kind='prospect:info'")["c"] == 40  # one info email each
    assert e2e.db.one("SELECT COUNT(*) c FROM calls")["c"] == 80
    assert len(e2e.wait_mail(80, timeout=30)) == 80
