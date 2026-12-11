"""Local end-to-end demo: one imaginary sales call driven through the REAL system.

Real: dialler rules, opening line, webhook server, live transcript, calendar slots, booking, invite email,
scoring, call report email, daily digest, dashboard.
Stand-ins (no internet here): Vapi (a local fake that accepts the call), the AI's words (scripted to follow the
call script), the voices (offline Flite text-to-speech, much more robotic than Vapi's real voices), the phone line.

Run:  python demo/run_demo_call.py  -> demo/output/*.mp4, *.mp3, transcript, emails, screenshots
"""
from __future__ import annotations

import email
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from email import policy
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import requests
from scipy.io import wavfile
from scipy.signal import butter, resample_poly, sosfilt

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from werkzeug.serving import make_server  # noqa: E402

from callagent.config import Config  # noqa: E402
from callagent.db import DB, iso  # noqa: E402
from callagent.dialer import run as dial  # noqa: E402
from callagent.emailer import flush_outbox, queue_digest  # noqa: E402
from callagent.server import create_app  # noqa: E402
from callagent.vapi_client import VapiClient  # noqa: E402
from conftest import SECRET, sign  # noqa: E402
from fakes import FakeVapi, SmtpSink  # noqa: E402
from test_v2_dev import FeedServer, ics  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
OUT = ROOT / "demo" / "output"
SR = 16000
BASE = datetime(2026, 12, 15, 11, 0, tzinfo=IST)          # the demo happens on Tue 15 Dec, 11:00 IST
PASSWORD = "demo-dashboard"
AI_VOICE, PROSPECT_VOICE = "slt", "rms"


# ------------------------------------------------------------------ audio helpers
def tts(text: str, voice: str, path: Path) -> np.ndarray:
    tf = path.with_suffix(".txt")
    tf.write_text(text.replace("’", "'"), encoding="utf-8")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"flite=textfile={tf}:voice={voice}", str(path)], check=True)
    rate, data = wavfile.read(path)
    data = data.astype(np.float32) / 32768.0
    if data.ndim > 1:
        data = data.mean(axis=1)
    if rate != SR:
        data = resample_poly(data, SR, rate).astype(np.float32)
    return data


def ringback(seconds: float) -> np.ndarray:
    """Indian-style ring-back tone (400 Hz modulated by 25 Hz, ring 0.4 on 0.2 off 0.4 on 2.0 off)."""
    t = np.arange(int(seconds * SR)) / SR
    tone = 0.18 * np.sin(2 * np.pi * 400 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 25 * t))
    cyc = t % 3.0
    gate = ((cyc < 0.4) | ((cyc >= 0.6) & (cyc < 1.0))).astype(np.float32)
    return (tone * gate).astype(np.float32)


def phone_line(x: np.ndarray) -> np.ndarray:
    sos = butter(4, [300, 3400], btype="band", fs=SR, output="sos")
    y = sosfilt(sos, x)
    y += np.random.default_rng(7).normal(0, 0.0025, len(y))
    peak = np.max(np.abs(y)) or 1
    return (y / peak * 0.85).astype(np.float32)


# ------------------------------------------------------------------ the conversation
# Prospect lines are imaginary. AI lines follow agent/system_prompt.md: acknowledge, ask one question,
# use their words back, handle the objection, offer the meeting, only offer times returned by the calendar.
def conversation(opening: str):
    yield ("ai", opening)
    yield ("prospect", "Ha. Okay, you've got my attention. Go ahead, thirty seconds.")
    yield ("ai", "Thanks, Ravi. Quick question first. When a buyer enquires on a portal after office hours, "
                 "what happens to that lead at Skyline today?")
    yield ("prospect", "Honestly? It sits till morning. My team calls back around ten, eleven. Weekends are worse.")
    yield ("ai", "Got it. So weekends are the real gap. That's exactly what we fix. An AI agent, a bit like me, "
                 "picks up every enquiry within a minute, day or night, asks the two or three questions your "
                 "team would ask, and books the site visit straight into your team's calendar. Your people "
                 "only talk to buyers who are ready.")
    yield ("prospect", "Hmm. We tried a WhatsApp chatbot last year. People just ignored it.")
    yield ("ai", "Fair point. Most chatbots feel like filling a form. This works more like this call. It actually "
                 "talks, on the phone or on WhatsApp, and hands over to a person the moment the buyer wants one. "
                 "Which CRM is your team on, by the way?")
    yield ("prospect", "LeadSquared.")
    yield ("ai", "Makes sense. It would plug into that, so nothing changes for your team. The simplest next step "
                 "is a twenty minute call with Abdul. He'll map exactly where this fits at Skyline. "
                 "Shall I check his calendar?")
    yield ("prospect", "Sure. Something on Wednesday afternoon?")
    slots = yield ("tool", "check_availability", {"day": "2026-12-16", "part_of_day": "afternoon"})
    a, b = slots[0], slots[1]
    yield ("ai", f"Wednesday afternoon, I have {a} or {b}. Which works better?")
    yield ("prospect", f"{b} works.")
    yield ("ai", "Perfect. Should I send the invite to ravi at skyline realty dot in?")
    yield ("prospect", "Yes, that's right.")
    booked = yield ("tool", "book_meeting", {"slot_id": "<second>", "email": "",
                                             "notes": "After-hours and weekend portal leads; LeadSquared"})
    yield ("ai", f"Done. You're booked with Abdul for {booked}. The calendar invite is on its way. Thanks for the "
                 "thirty seconds that turned into two minutes, Ravi. Have a great day.")
    yield ("prospect", "Ha, thanks. Bye.")


def short_time(desc: str) -> str:
    # 'Wednesday 16 December at 3:30 PM' -> '3:30 PM'
    m = re.search(r"at (\d{1,2}(?::\d{2})? [AP]M)", desc)
    return m.group(1) if m else desc


# ------------------------------------------------------------------ history so the dashboard looks lived-in
HISTORY = [
    # (first, last, title, company, phone, days_ago, hh, mm, outcome, ended, extra)
    ("Asha", "Rao", "Head of Sales", "Rao Estates", "+919123456701", 0, 10, 2, "callback_requested", "customer-ended-call",
     {"interest_level": "warm", "callback_time": "Thu 17 Dec, 4 PM", "summary": "Busy at a site visit; asked for Thursday 4 PM."}),
    ("Vikram", "Shah", "CEO", "Shah Builders", "+919123456702", 0, 10, 9, "not_interested", "customer-ended-call",
     {"interest_level": "cold", "summary": "Has an in-house call centre; not looking now."}),
    ("Neha", "Iyer", "MD", "Iyer Homes", "+919123456703", 0, 10, 15, "no_answer", "customer-did-not-answer", {}),
    ("Karan", "Mehta", "Founder", "Mehta Group", "+919123456704", 0, 10, 22, "interested_send_info", "customer-ended-call",
     {"interest_level": "warm", "decision_maker": "yes", "timeline": "3-6 months",
      "summary": "Wants a one-pager on AI voice agents before a call."}),
    ("Priya", "Nair", "COO", "Coastline Properties", "+919123456705", 0, 10, 31, "voicemail", "voicemail", {}),
    ("Arjun", "Kapoor", "Sales Manager", "Kapoor Realtors", "+919123456706", 0, 10, 40, "meeting_booked", "assistant-ended-call",
     {"interest_level": "hot", "decision_maker": "yes", "timeline": "now", "budget": "exploring",
      "pain_points": "Misses weekend site-visit requests", "summary": "Booked a call for Thursday 11 AM."}),
    ("Meera", "Joshi", "Marketing Head", "Joshi Infra", "+919123456707", 0, 10, 48, "not_right_person", "customer-ended-call",
     {"referral": "Rahul Joshi, Director of Sales", "summary": "Referred us to Rahul Joshi (Director of Sales)."}),
]
QUEUE = [("Sanjay", "Gupta", "VP Sales", "Gupta Developers", "+919123456711"),
         ("Divya", "Menon", "Head of CRM", "Menon Estates", "+919123456712"),
         ("Rohit", "Bansal", "Owner", "Bansal Properties", "+919123456713"),
         ("Farah", "Khan", "Director", "Skyview Homes", "+919123456714")]


def seed(db: DB, post, now):
    from conftest import eocr, toolcall
    for i, (f, l, t, c, p, ago, hh, mm, outcome, ended, ex) in enumerate(HISTORY):
        db.upsert_lead({"phone": p, "first_name": f, "last_name": l, "title": t, "company": c,
                        "email": f"{f.lower()}@{re.sub('[^a-z]', '', c.lower())}.in", "consent": "yes",
                        "consent_source": "replied to email"}, now - timedelta(days=3))
        cid = f"hist_{i}"
        db.add_call(cid, p, (BASE - timedelta(days=ago)).replace(hour=hh, minute=mm))
        if outcome == "meeting_booked":
            post(toolcall(cid, "book_meeting", {"slot_id": "2026-12-17T11:00:00+05:30"}, tc_id=f"h{i}", number=p))
        if outcome == "interested_send_info":
            post(toolcall(cid, "send_info", {"topic": "AI voice agents"}, tc_id=f"hs{i}", number=p))
        if outcome == "callback_requested":
            post(toolcall(cid, "schedule_callback", {"local_time": "2026-12-17T16:00"}, tc_id=f"hc{i}", number=p))
        sd = {k: v for k, v in ex.items() if k != "summary"}
        sd.setdefault("next_step", {"callback_requested": "Agent calls back Thu 4 PM",
                                    "interested_send_info": "Follow up on the one-pager on Friday",
                                    "not_right_person": "Email Rahul Joshi, Director of Sales",
                                    "meeting_booked": "Prepare a site-visit booking demo"}.get(outcome, ""))
        conv = outcome not in ("no_answer", "voicemail")
        post(eocr(cid, p, ended=ended, conversation=conv, outcome=outcome, interest=sd.pop("interest_level", "cold"),
                  summary=ex.get("summary", ""), extra_sd=sd))
    # earlier days, for the 7-day chart
    rng = np.random.default_rng(3)
    n = 0
    for ago in range(1, 7):
        day = BASE - timedelta(days=ago)
        if day.weekday() >= 5:
            continue
        for k in range(int(rng.integers(6, 12))):
            n += 1
            p = f"+9191000{n:05d}"
            fn = ["Amit", "Sneha", "Rahul", "Pooja", "Nikhil", "Kavya", "Manish", "Ritu", "Varun", "Ishita"][n % 10]
            ln = ["Sharma", "Verma", "Reddy", "Pillai", "Das", "Bhat", "Kulkarni", "Sethi", "Ghosh", "Patil"][(n * 3) % 10]
            co = ["Greenfield Realty", "Urban Nest Homes", "Lotus Developers", "Prime Acres", "Harbour Estates",
                  "Crescent Builders", "Maple Properties", "Sunrise Infra"][n % 8]
            db.upsert_lead({"phone": p, "first_name": fn, "last_name": ln, "company": co, "consent": "yes",
                            "title": ["Head of Sales", "CEO", "COO", "Sales Manager"][n % 4]}, day - timedelta(days=2))
            cid = f"old_{n}"
            db.add_call(cid, p, day.replace(hour=10 + k % 7, minute=5))
            roll = rng.random()
            if roll < .45:
                post(eocr(cid, p, ended="customer-did-not-answer", conversation=False))
            elif roll < .8:
                post(eocr(cid, p, outcome="not_interested", summary="Not looking right now.",
                          extra_sd={"next_step": ""}))
            elif roll < .92:
                post(eocr(cid, p, outcome="interested_send_info", interest="warm", summary="Wants details by email.",
                          extra_sd={"next_step": "Follow up next week"}))
            else:
                start = (BASE - timedelta(days=ago - 2)).replace(hour=12 + k % 4, minute=0)
                while start.weekday() >= 5:
                    start += timedelta(days=1)
                db.x("INSERT INTO meetings (uid, phone, call_id, start_at, end_at, email, status, created_at) "
                     "VALUES (?,?,?,?,?,?, 'booked', ?)", (f"m{n}", p, cid, iso(start), iso(start + timedelta(minutes=20)),
                                                          f"lead{n}@example.in", iso(day)))
                post(eocr(cid, p, outcome="meeting_booked", interest="hot", summary="Booked an intro call.",
                          extra_sd={"decision_maker": "yes", "timeline": "now", "next_step": "Intro call"}))
    for f, l, t, c, p in QUEUE:
        db.upsert_lead({"phone": p, "first_name": f, "last_name": l, "title": t, "company": c, "consent": "yes",
                        "email": f"{f.lower()}@example.in", "consent_source": "replied to email"}, now)


# ------------------------------------------------------------------ main
def main():
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    work = Path(tempfile.mkdtemp(prefix="knotic-demo-"))
    vapi, smtp, feed = FakeVapi(), SmtpSink(), FeedServer()
    # Abdul is busy Wednesday 14:00-15:00, so the agent must offer times after that
    feed.body = ics("UID:1\nDTSTART;TZID=Asia/Kolkata:20261216T140000\nDTEND;TZID=Asia/Kolkata:20261216T150000")
    env = {"VAPI_API_KEY": "demo", "VAPI_BASE_URL": vapi.url, "VAPI_ASSISTANT_ID": "asst_demo",
           "VAPI_PHONE_NUMBER_ID": "pn_demo", "WEBHOOK_SECRET": SECRET, "PUBLIC_BASE_URL": "https://calls.knotic.co",
           "EMAIL_TO": "abdul@knotic.co", "EMAIL_FROM": "abdul@knotic.co", "SMTP_HOST": "127.0.0.1",
           "SMTP_PORT": str(smtp.port), "DB_PATH": str(work / "demo.db"), "SECONDS_BETWEEN_CALLS": "0",
           "CALENDAR_ICS_URL": feed.url, "MEETING_LINK": "https://meet.google.com/kno-tic-lab",
           "DASHBOARD_PASSWORD": PASSWORD, "TRANSFER_NUMBER": "+919999988888", "EMAIL_PER_CALL": "connected"}
    cfg = Config.from_env(env)
    assert not cfg.load_errors, cfg.load_errors
    db = DB(cfg.db_path)
    t0 = time.time()
    clock = lambda: BASE.astimezone(timezone.utc) + timedelta(seconds=time.time() - t0)   # real seconds, demo day
    app = create_app(cfg, db, start_worker=False, now_fn=clock)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    # tiny file server so the dashboard's audio player can play the finished recording
    os.chdir(OUT)
    fsrv = ThreadingHTTPServer(("127.0.0.1", 0), type("Q", (SimpleHTTPRequestHandler,), {"log_message": lambda *a: None}))
    threading.Thread(target=fsrv.serve_forever, daemon=True).start()

    def post(payload):
        body = json.dumps(payload).encode()
        r = requests.post(base + "/vapi/webhook", data=body, headers=sign(body), timeout=10)
        r.raise_for_status()
        return r.json()

    class R:   # shape the test helpers expect (r.json()["results"])
        pass
    seed(db, post, clock())

    # the lead for the demo call
    ravi = "+919820012345"
    db.upsert_lead({"phone": ravi, "first_name": "Ravi", "last_name": "Mehta", "title": "Head of Sales",
                    "company": "Skyline Realty Pvt Ltd", "email": "ravi@skylinerealty.in", "consent": "yes",
                    "consent_source": "replied 'happy to talk' to our email on 11 Dec", "industry": "Real Estate",
                    "notes": "Sells residential projects in Pune; leads come from property portals"}, clock())
    # put Ravi first in the queue for this run
    db.x("UPDATE leads SET created_at='2000-01-01' WHERE phone=?", (ravi,))

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1,
                                  http_credentials={"username": "abdul", "password": PASSWORD},
                                  record_video_dir=str(work / "video"), record_video_size={"width": 1440, "height": 900})
        video_t0 = time.time()
        page = ctx.new_page()
        page.goto(base + "/dashboard")
        page.wait_for_selector("#leads table")
        page.wait_for_timeout(2500)
        page.screenshot(path=str(OUT / "1_dashboard_before_call.png"))

        # ---- dial (real dialler, real rules) ----
        call_t0 = time.time()
        res = dial(cfg, db, VapiClient("demo", vapi.url), max_calls=1, now_fn=clock, sleep_fn=lambda s: None)
        assert res.placed and res.placed[0][0] == ravi, res.lines()
        cid = res.placed[0][1]
        opening = vapi.calls()[-1]["assistantOverrides"]["variableValues"]["opening_line"]

        segments, transcript, cursor = [], [], 0.0
        post({"message": {"type": "status-update", "status": "ringing", "call": {"id": cid}}})
        ring = 6.0
        segments.append((0.0, ringback(ring)))
        cursor = ring + 0.4

        def wait_until(t):
            d = call_t0 + t - time.time()
            if d > 0:
                time.sleep(d)

        wait_until(cursor)
        post({"message": {"type": "status-update", "status": "in-progress", "call": {"id": cid}}})
        conv = conversation(opening)
        step = next(conv)
        slot_ids, n = [], 0
        while True:
            try:
                if step[0] == "tool":
                    _, name, args = step
                    if name == "book_meeting":
                        args = dict(args, slot_id=slot_ids[1])
                    wait_until(cursor)
                    r = post({"message": {"type": "tool-calls", "call": {"id": cid}, "customer": {"number": ravi},
                                          "toolCallList": [{"id": f"demo_{name}", "type": "function",
                                                            "function": {"name": name, "arguments": args}}]}})
                    result = r["results"][0]["result"]
                    transcript.append(("tool", f"[{name}] {result}"))
                    cursor += 1.3                              # the agent "thinks" while the tool runs
                    if name == "check_availability":
                        found = re.findall(r"\) (.*?) \[slot id ([^\]]+)\]", result)
                        slot_ids = [s for _, s in found]
                        step = conv.send([short_time(d) for d, _ in found])
                    else:
                        m = re.search(r"Booked for (.*?)\. ", result)
                        step = conv.send(m.group(1) if m else "Wednesday")
                    continue
                role, text = step
                n += 1
                audio = tts(text, AI_VOICE if role == "ai" else PROSPECT_VOICE, work / f"line{n}.wav")
                d = len(audio) / SR
                segments.append((cursor, audio))
                wait_until(cursor)
                words = text.split()
                vrole = "assistant" if role == "ai" else "user"
                for frac in (0.35, 0.7):                       # streaming words, like Vapi's partial transcripts
                    post({"message": {"type": "transcript", "role": vrole, "transcriptType": "partial",
                                      "transcript": " ".join(words[: max(1, int(len(words) * frac))]), "call": {"id": cid}}})
                    wait_until(cursor + d * frac)
                wait_until(cursor + d)
                post({"message": {"type": "transcript", "role": vrole, "transcriptType": "final", "transcript": text,
                                  "call": {"id": cid}}})
                transcript.append((role, text))
                if n == 7:
                    page.screenshot(path=str(OUT / "2_dashboard_live_transcript.png"))
                cursor += d + (0.55 if role == "ai" else 0.75)
                step = next(conv)
            except StopIteration:
                break
        wait_until(cursor)
        post({"message": {"type": "status-update", "status": "ended", "call": {"id": cid}}})

        # ---- build the recording ----
        total = cursor + 0.5
        mix = np.zeros(int(total * SR) + SR, dtype=np.float32)
        for start, a in segments:
            i = int(start * SR)
            mix[i:i + len(a)] += a[: len(mix) - i]
        call_audio = phone_line(mix)
        wavfile.write(work / "call.wav", SR, (call_audio * 32767).astype(np.int16))
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(work / "call.wav"),
                        "-codec:a", "libmp3lame", "-b:a", "96k", str(OUT / "demo_call_recording.mp3")], check=True)

        # ---- end-of-call report (what Vapi sends after the call) ----
        lines_txt = "\n".join(f"{'AI' if r == 'ai' else 'User'}: {t}" for r, t in transcript if r != "tool")
        msgs = [{"role": "bot" if r == "ai" else "user", "message": t} for r, t in transcript if r != "tool"]
        started = clock() - timedelta(seconds=total)
        post({"message": {
            "type": "end-of-call-report", "endedReason": "assistant-ended-call", "call": {"id": cid},
            "customer": {"number": ravi}, "startedAt": iso(started), "endedAt": iso(clock()), "cost": 0.19,
            "artifact": {"transcript": lines_txt, "messages": msgs,
                         "recordingUrl": f"http://127.0.0.1:{fsrv.server_address[1]}/demo_call_recording.mp3"},
            "analysis": {"summary": "Ravi (Head of Sales, Skyline Realty) says portal enquiries after hours and at "
                                    "weekends wait until the next morning. A WhatsApp chatbot they tried was ignored by "
                                    "buyers. Team uses LeadSquared. Interested in an AI agent that replies within a "
                                    "minute and books site visits; booked a 20-minute call with Abdul.",
                         "structuredData": {"outcome": "meeting_booked", "interest_level": "hot", "decision_maker": "yes",
                                            "timeline": "1-3 months", "budget": "exploring",
                                            "pain_points": "After-hours and weekend portal leads wait until morning",
                                            "current_tools": "LeadSquared CRM, WhatsApp",
                                            "objections": "Tried a WhatsApp chatbot; buyers ignored it",
                                            "next_step": "Prepare a LeadSquared + portal lead flow walkthrough for the call",
                                            "agent_issues": ""}}}})
        page.wait_for_timeout(3500)
        page.screenshot(path=str(OUT / "3_dashboard_after_call.png"))
        page.click("#feed tbody tr")                           # open the call we just made
        page.wait_for_selector(".drawer.open")
        page.wait_for_timeout(2500)
        page.screenshot(path=str(OUT / "4_call_detail.png"))
        page.evaluate("document.querySelector('#dbody').scrollTo(0, 1e6)")
        page.wait_for_timeout(2500)
        page.click("#dclose")
        page.evaluate("window.scrollTo({top: document.querySelector('#leads').offsetTop - 120, behavior: 'smooth'})")
        page.wait_for_timeout(3000)
        page.screenshot(path=str(OUT / "5_prospects.png"))
        video_path = page.video.path()
        ctx.close()
        browser.close()

    # ---- screen recording + call audio -> one video ----
    offset = call_t0 - video_t0
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video_path),
                    "-itsoffset", f"{offset:.3f}", "-i", str(OUT / "demo_call_recording.mp3"),
                    "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(OUT / "demo_call_with_live_dashboard.mp4")],
                   check=True)

    # ---- emails produced by the call ----
    queue_digest(db, cfg, BASE.date(), clock(), force=True)
    flush_outbox(db, cfg)
    want = {"Meeting booked: Ravi Mehta": "email_to_you_call_report.txt",
            "Confirmed: Abdul x Skyline": "email_to_ravi_invite.txt", "Daily report": "email_to_you_daily_digest.txt"}
    for raw in smtp.messages:
        msg = email.message_from_string(raw, policy=policy.default)
        subj = str(msg["Subject"])
        for key, fname in want.items():
            if key in subj:
                body = msg.get_body(preferencelist=("plain",)).get_content()
                att = [p.get_filename() for p in msg.iter_attachments()]
                (OUT / fname).write_text(f"From: {msg['From']}\nTo: {msg['To']}\n" + (f"Cc: {msg['Cc']}\n" if msg["Cc"] else "")
                                         + f"Subject: {subj}\n" + (f"Attachment: {', '.join(att)}\n" if att else "")
                                         + "\n" + body, encoding="utf-8")
    (OUT / "transcript.txt").write_text(
        "\n\n".join(("AI agent: " if r == "ai" else "Ravi: " if r == "prospect" else "    (tool) ") + t
                    for r, t in transcript), encoding="utf-8")
    c = db.get_call(cid)
    print(json.dumps({"call": cid, "outcome": c["outcome"], "score": c["score"], "grade": c["grade"],
                      "meeting": c["meeting_time"], "seconds": round(total, 1), "video_offset": round(offset, 2),
                      "files": sorted(p.name for p in OUT.iterdir())}, indent=2))
    srv.shutdown(); fsrv.shutdown(); vapi.close(); smtp.close(); feed.httpd.shutdown()


if __name__ == "__main__":
    main()
