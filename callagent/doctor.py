"""`doctor`: checks every outside service the agent depends on and says exactly what to fix."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import smtplib
import ssl
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from . import calendar as cal
from .config import COUNTRY_TZ, Config, country_code
from .db import DB
from .vapi_client import VapiClient, VapiError

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"


class Report:
    def __init__(self):
        self.items: list[tuple[str, str, str]] = []

    def add(self, status: str, area: str, msg: str):
        self.items.append((status, area, msg))

    @property
    def failed(self) -> bool:
        return any(s == FAIL for s, _, _ in self.items)

    def lines(self) -> list[str]:
        out = [f"[{s}] {a}: {m}" for s, a, m in self.items]
        n = {k: sum(1 for s, _, _ in self.items if s == k) for k in (PASS, WARN, FAIL)}
        out.append(f"\n{n[PASS]} passed, {n[WARN]} warnings, {n[FAIL]} failures.")
        return out


def _server_url(obj: dict) -> tuple[str, str]:
    srv = obj.get("server") if isinstance(obj.get("server"), dict) else {}
    return srv.get("url") or obj.get("serverUrl") or "", srv.get("credentialId") or ""


def check(cfg: Config, db: DB, client: VapiClient | None = None, smtp_send_test: bool = False,
          http=requests, now: datetime | None = None) -> Report:
    r = Report()
    now = now or datetime.now(timezone.utc)

    # ---------------------------------------------------------- settings
    for purpose in ("dial", "server", "email"):
        for p in cfg.problems(purpose):
            r.add(FAIL, "Settings", p)
    if not any(s == FAIL and a == "Settings" for s, a, _ in r.items):
        r.add(PASS, "Settings", "all required settings present")
    if cfg.mode == "cold":
        r.add(WARN, "Compliance", "MODE=cold: only use with a TRAI-registered 140-series number and DND-scrubbed leads")
    else:
        n = db.one("SELECT COUNT(*) c FROM leads WHERE consent='yes' AND status IN ('new','retry')")["c"]
        r.add(PASS, "Compliance", f"warm mode: only consented leads are called ({n} ready)")
    other = [c for c in cfg.allowed_country_codes if c != "91"]
    if other:
        r.add(WARN, "Compliance", "calling outside India is enabled (" + ", ".join("+" + c for c in other) +
              "). UAE rules require a UAE-licensed company number; keep these off until you have one.")

    # ---------------------------------------------------------- Vapi
    if client and cfg.vapi_api_key:
        try:
            a = client.get_assistant(cfg.assistant_id) if cfg.assistant_id else None
            if a is None:
                r.add(FAIL, "Vapi", "no assistant yet: run `python -m callagent setup-vapi`")
            else:
                url, cred = _server_url(a)
                if url != cfg.webhook_url:
                    r.add(FAIL, "Vapi", f"assistant sends webhooks to {url or 'nowhere'}, expected {cfg.webhook_url}. "
                                        "Run setup-vapi again")
                elif cfg.webhook_auth == "hmac" and cred != cfg.credential_id:
                    r.add(FAIL, "Vapi", "assistant webhooks are not signed with your credential. Run setup-vapi again")
                else:
                    r.add(PASS, "Vapi", "API key works; assistant points at your server and signs its webhooks")
        except VapiError as e:
            r.add(FAIL, "Vapi", f"assistant check failed: {e}" + (" (API key wrong?)" if e.status in (401, 403) else ""))
        if cfg.phone_number_id:
            try:
                num = client.get_phone_number(cfg.phone_number_id)
                url, cred = _server_url(num)
                number = num.get("number") or ""
                if cfg.inbound_enabled and num.get("assistantId"):
                    r.add(FAIL, "Vapi", "phone number has an assistant fixed on it, so callers won't be recognised. "
                                        "Run setup-vapi again")
                elif url != cfg.webhook_url:
                    r.add(FAIL, "Vapi", "phone number's server URL is not your webhook. Run setup-vapi again")
                else:
                    r.add(PASS, "Vapi", f"phone number {number or cfg.phone_number_id} routes to your server")
                if number.startswith("+91") and (num.get("provider") or "") == "twilio":
                    r.add(FAIL, "Phone", "Twilio cannot place calls to India from an Indian number. Use an "
                                         "international number (e.g. +1) until KNOTiC is registered for Indian routes")
                elif number and not number.startswith("+91"):
                    r.add(WARN, "Phone", f"calls to India will show {number[:3]}… as caller ID; some people ignore "
                                         "foreign numbers. Mention the number in your emails so leads expect it")
                if (num.get("provider") or "") == "vapi" and any(c != "1" for c in cfg.allowed_country_codes):
                    r.add(FAIL, "Phone", "free Vapi numbers cannot make international calls; import a Twilio or "
                                         "Telnyx number instead")
            except VapiError as e:
                r.add(FAIL, "Vapi", f"phone number check failed: {e}")
    elif not cfg.vapi_api_key:
        r.add(FAIL, "Vapi", "VAPI_API_KEY is not set")

    # ---------------------------------------------------------- public webhook
    if cfg.public_base_url:
        try:
            h = http.get(cfg.public_base_url.rstrip("/") + "/health", timeout=8)
            if h.status_code == 200:
                r.add(PASS, "Server", "webhook server is reachable from the internet")
            else:
                r.add(FAIL, "Server", f"/health returned HTTP {h.status_code}")
            body = json.dumps({"message": {"type": "doctor-ping"}}).encode()
            sig = hmac.new(cfg.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
            ok = http.post(cfg.webhook_url, data=body, timeout=8,
                           headers={"Content-Type": "application/json", "x-signature": sig})
            bad = http.post(cfg.webhook_url, data=body, timeout=8, headers={"Content-Type": "application/json"})
            if ok.status_code == 200 and bad.status_code == 401:
                r.add(PASS, "Server", "signed requests accepted, unsigned requests refused")
            elif bad.status_code != 401:
                r.add(FAIL, "Server", "the webhook accepts unsigned requests; set WEBHOOK_AUTH=hmac")
            else:
                r.add(FAIL, "Server", f"signed test request refused (HTTP {ok.status_code}): server and .env use "
                                      "different WEBHOOK_SECRET values")
        except requests.RequestException as e:
            r.add(FAIL, "Server", f"cannot reach {cfg.public_base_url}: {e.__class__.__name__}")
        if not cfg.public_base_url.startswith("https://"):
            r.add(FAIL, "Server", "PUBLIC_BASE_URL must use https:// (Vapi requires it)")

    # ---------------------------------------------------------- email
    try:
        if cfg.smtp_port == 465:
            s = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=15, context=ssl.create_default_context())
        else:
            s = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15)
            s.ehlo()
            if s.has_extn("starttls"):
                s.starttls(context=ssl.create_default_context())
                s.ehlo()
        if cfg.smtp_user:
            s.login(cfg.smtp_user, cfg.smtp_password)
        if smtp_send_test and cfg.email_to:
            from email.message import EmailMessage
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = "[AI Call] doctor test email", cfg.email_from or cfg.smtp_user, ", ".join(cfg.email_to)
            m.set_content("If you can read this, report emails will reach you.")
            s.send_message(m)
        s.quit()
        r.add(PASS, "Email", "SMTP login works" + (" and a test email was sent" if smtp_send_test else ""))
    except smtplib.SMTPAuthenticationError:
        r.add(FAIL, "Email", "Gmail refused the login. Use an App Password (Google Account > Security > 2-Step "
                             "Verification > App passwords), not your normal password")
    except Exception as e:
        r.add(FAIL, "Email", f"cannot connect to {cfg.smtp_host}:{cfg.smtp_port} ({e.__class__.__name__})")
    sent_today = db.one("SELECT COUNT(*) c FROM outbox WHERE sent_at>=?",
                        ((now - timedelta(days=1)).isoformat(timespec="seconds"),))["c"]
    if sent_today > 400 and "gmail" in cfg.smtp_host:
        r.add(WARN, "Email", f"{sent_today} emails in 24h: personal Gmail stops at about 500 a day")
    stuck = db.one("SELECT COUNT(*) c FROM outbox WHERE sent_at IS NULL AND attempts>=6")["c"]
    if stuck:
        r.add(WARN, "Email", f"{stuck} email(s) gave up after 6 tries; see `status` and fix SMTP, then requeue")

    # ---------------------------------------------------------- calendar
    if cfg.calendar_ics_url:
        f = cal.BusyFeed(cfg.calendar_ics_url, timeout=8)
        txt = f.text()
        if txt is None:
            r.add(FAIL, "Calendar", f"cannot read the calendar feed ({f.last_error}). In Google Calendar: Settings > "
                                    "your calendar > Integrate calendar > Secret address in iCal format")
        else:
            busy = cal.parse_busy(txt, cfg.tz, now, now + timedelta(days=cfg.booking_horizon_days))
            r.add(PASS, "Calendar", f"calendar feed read: {len(busy)} busy period(s) in the booking window")
    else:
        r.add(WARN, "Calendar", "no CALENDAR_ICS_URL: the agent only avoids meetings it booked itself, so it could "
                                "book over your other appointments")
    if not cfg.meeting_link:
        r.add(WARN, "Calendar", "no MEETING_LINK: invites will say the link follows separately")

    # ---------------------------------------------------------- transfer, storage, misc
    if cfg.transfer_number:
        r.add(PASS, "Transfer", f"live transfer to {cfg.transfer_number} during {cfg.transfer_start:%H:%M}-"
                                f"{cfg.transfer_end:%H:%M}")
    else:
        r.add(WARN, "Transfer", "no TRANSFER_NUMBER: hot prospects can book a meeting but can't be put through live")
    try:
        d = Path(cfg.db_path).parent
        with tempfile.NamedTemporaryFile(dir=d):
            pass
        r.add(PASS, "Storage", f"database folder is writable ({d})")
    except OSError as e:
        r.add(FAIL, "Storage", f"cannot write to {cfg.db_path}: {e}")
    if db.paused():
        r.add(WARN, "Dialling", f"paused: {db.paused()} (run `resume`)")
    if not cfg.holidays:
        r.add(WARN, "Calendar", "no holidays configured: add HOLIDAYS_FILE so no calls go out on public holidays")
    return r
