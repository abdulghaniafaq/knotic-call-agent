"""Dashboard + live transcript: auth, live stream, summaries, prospects, detail, controls, safety."""
import base64
import json
from datetime import timedelta

import pytest

from callagent.db import DB
from callagent.server import create_app
from conftest import TUE_11, book_flow, eocr, lead, make_cfg, sign, toolcall


def auth(pw="s3cret-dash"):
    return {"Authorization": "Basic " + base64.b64encode(f"abdul:{pw}".encode()).decode()}


@pytest.fixture
def env(tmp_path):
    cfg = make_cfg(tmp_path, DASHBOARD_PASSWORD="s3cret-dash")
    db = DB(cfg.db_path)
    clock = {"now": TUE_11}
    app = create_app(cfg, db, start_worker=False, now_fn=lambda: clock["now"]).test_client()

    def post(p):
        b = json.dumps(p).encode()
        r = app.post("/vapi/webhook", data=b, headers=sign(b))
        assert r.status_code == 200, r.data
        return r
    return cfg, db, app, post, clock


def live_msg(call_id, role, text, final=True):
    return {"message": {"type": "transcript", "role": role, "transcriptType": "final" if final else "partial",
                        "transcript": text, "call": {"id": call_id}}}


def test_auth(env, tmp_path):
    cfg, db, app, post, clock = env
    assert app.get("/dashboard").status_code == 401
    assert app.get("/dashboard", headers=auth("wrong")).status_code == 401
    r = app.get("/dashboard", headers=auth())
    assert r.status_code == 200 and b"KNOTiC Labs" in r.data and r.headers["X-Frame-Options"] == "DENY"
    assert app.get("/api/dashboard/leads").status_code == 401
    c2 = make_cfg(tmp_path / "b", DB_PATH=str(tmp_path / "b.db"))
    off = create_app(c2, DB(c2.db_path), start_worker=False).test_client()
    r = off.get("/dashboard", headers=auth())
    assert r.status_code == 503 and b"DASHBOARD_PASSWORD" in r.data
    assert app.get("/health").status_code == 200                     # health stays open for monitoring


def test_live_call_stream(env):
    cfg, db, app, post, clock = env
    db.upsert_lead(lead(), TUE_11)
    db.add_call("c1", "+919876543210", TUE_11)
    d = app.get("/api/dashboard/live", headers=auth()).json
    assert d["calls"][0]["status"] == "dialling" and d["calls"][0]["name"] == "Ravi Kumar"
    post({"message": {"type": "status-update", "status": "ringing", "call": {"id": "c1"}}})
    assert app.get("/api/dashboard/live", headers=auth()).json["calls"][0]["status"] == "ringing"
    post(live_msg("c1", "assistant", "Hi Ravi, portal leads that wait till morning..."))
    post(live_msg("c1", "user", "Yes, go on", final=False))
    clock["now"] = TUE_11 + timedelta(seconds=14)
    c = app.get("/api/dashboard/live", headers=auth()).json["calls"][0]
    assert c["status"] == "in-progress" and c["seconds"] == 14
    assert [l["role"] for l in c["lines"]] == ["ai"] and c["partial"] == {"role": "prospect", "text": "Yes, go on"}
    post(live_msg("c1", "user", "Yes, go on, I have a minute."))
    post(toolcall("c1", "check_availability", {}))
    c = app.get("/api/dashboard/live", headers=auth()).json["calls"][0]
    assert c["partial"] is None and c["lines"][-1] == {"role": "prospect", "text": "Yes, go on, I have a minute.",
                                                       "at": c["lines"][-1]["at"]}
    assert c["tools"] == ["check_availability"]
    post(eocr("c1", outcome="not_interested"))
    assert app.get("/api/dashboard/live", headers=auth()).json["calls"] == []
    detail = app.get("/api/dashboard/call/c1", headers=auth()).json
    assert len(detail["lines"]) == 2 and detail["outcome"] == "not_interested"


def test_live_ignores_junk_and_old_calls(env):
    cfg, db, app, post, clock = env
    post({"message": {"type": "transcript", "role": "user", "transcript": "x"}})            # no call id
    post({"message": {"type": "transcript", "call": {"id": "zz"}, "transcript": ""}})
    post({"message": {"type": "status-update", "call": {"id": "unknown"}, "status": "ended"}})
    db.upsert_lead(lead(), TUE_11)
    db.add_call("old", "+919876543210", TUE_11 - timedelta(hours=2))                        # stale, no report
    assert app.get("/api/dashboard/live", headers=auth()).json["calls"] == []


def test_summary_feed_leads_and_detail(env):
    cfg, db, app, post, clock = env
    db.upsert_lead(lead(title="Head of Sales"), TUE_11)
    db.upsert_lead(lead("+919000000001", first_name="Asha", company="Rao Estates", email="a@r.in"), TUE_11)
    db.upsert_lead(lead("+919000000002", first_name="Neha", consent="no", email="n@x.in"), TUE_11)
    db.add_call("c1", "+919876543210", TUE_11)
    book_flow(post, "c1")
    post(eocr("c1", outcome="meeting_booked", interest="hot", extra_sd={"decision_maker": "yes", "timeline": "now"}))
    db.add_call("c2", "+919000000001", TUE_11)
    post(toolcall("c2", "schedule_callback", {"local_time": "2026-12-17T16:00"}, tc_id="cb", number="+919000000001"))
    post(eocr("c2", "+919000000001", outcome="callback_requested", interest="warm",
              extra_sd={"agent_issues": "Talked over the prospect once"}))
    s = app.get("/api/dashboard/summary", headers=auth()).json
    assert s["today"]["dials"] == 2 and s["today"]["meetings"] == 1
    assert s["meetings"][0]["name"] == "Ravi Kumar" and s["callbacks"][0]["name"] == "Asha Kumar"
    assert s["hot"][0]["name"] == "Ravi Kumar" and s["pipeline"] == {"done": 1, "callback": 1, "new": 1}
    assert any("AI got wrong" in a["action"] or a["action"] == "Callback to arrange" for a in s["actions"])
    assert len(s["days"]) == 7 and s["days"][-1]["dials"] == 2
    feed = app.get("/api/dashboard/calls", headers=auth()).json["calls"]
    assert {c["outcome"] for c in feed} == {"meeting_booked", "callback_requested"}
    leads = app.get("/api/dashboard/leads", headers=auth()).json["leads"]
    assert leads[0]["name"] == "Ravi Kumar" and leads[0]["grade"] == "A" and leads[0]["next"].startswith("Meeting")
    neha = [l for l in leads if l["name"].startswith("Neha")][0]
    assert neha["next"] == "Waiting for consent"
    assert [l["name"] for l in app.get("/api/dashboard/leads?q=rao", headers=auth()).json["leads"]] == ["Asha Kumar"]
    assert len(app.get("/api/dashboard/leads?status=callback", headers=auth()).json["leads"]) == 1
    assert len(app.get("/api/dashboard/leads?grade=A", headers=auth()).json["leads"]) == 1
    assert app.get("/api/dashboard/leads?q=%27%3B%20DROP%20TABLE%20leads%3B--", headers=auth()).json["leads"] == []
    assert db.one("SELECT COUNT(*) c FROM leads")["c"] == 3                                  # still there
    d = app.get("/api/dashboard/call/c1", headers=auth()).json
    assert d["recording_url"].startswith("https://") and d["decision_maker"] == "yes" and "book_meeting" in d["tools"]
    assert app.get("/api/dashboard/call/nope", headers=auth()).status_code == 404


def test_pause_resume_controls(env):
    cfg, db, app, post, clock = env
    h = dict(auth(), **{"Content-Type": "application/json"})
    assert app.post("/api/dashboard/pause", headers=h, data="{}").status_code == 403       # no same-site header
    h["X-Requested-With"] = "dashboard"
    assert app.post("/api/dashboard/pause", headers=h, data=json.dumps({"reason": "lunch"})).json == {"paused": "lunch"}
    assert db.paused() == "lunch"
    assert app.get("/api/dashboard/live", headers=auth()).json["paused"] == "lunch"
    app.post("/api/dashboard/resume", headers=h, data="{}")
    assert db.paused() == ""
    assert app.post("/api/dashboard/pause", headers={"X-Requested-With": "dashboard"}).status_code == 401


def test_page_never_injects_html():
    from pathlib import Path
    page = (Path(__file__).resolve().parent.parent / "callagent" / "static" / "dashboard.html").read_text()
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page and "document.write" not in page
    assert "createTextNode" in page


def test_dashboard_page_renders_in_browser(env, tmp_path):
    """Load the real page in Chrome with data and a live call; no JS errors, key panels filled."""
    import threading
    from werkzeug.serving import make_server
    import shutil
    try:
        from playwright import sync_api as pw
    except Exception:
        pytest.skip("playwright not installed")
    if not shutil.which("google-chrome") and not __import__("os").path.exists("/usr/bin/google-chrome"):
        pytest.skip("Chrome not installed")
    cfg, db, app, post, clock = env
    db.upsert_lead(lead(first_name="<img src=x onerror=alert(1)>"), TUE_11)
    db.add_call("c1", "+919876543210", TUE_11)
    post(live_msg("c1", "assistant", "Hi there <b>bold?</b>"))
    flask_app = app.application
    srv = make_server("127.0.0.1", 0, flask_app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/dashboard"
    errors = []
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--no-sandbox"])
            ctx = b.new_context(http_credentials={"username": "abdul", "password": "s3cret-dash"})
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("dialog", lambda d: (errors.append("dialog: " + d.message), d.dismiss()))
            page.goto(url)
            page.wait_for_selector(".live .b.ai", timeout=8000)
            assert page.inner_text(".live .b.ai").endswith("Hi there <b>bold?</b>")   # shown as text, not HTML
            assert "<img" in page.inner_text(".live .who")
            page.wait_for_selector("#leads table", timeout=8000)
            assert page.inner_text("#livecount") == "1"
            b.close()
    finally:
        srv.shutdown()
    assert errors == []
