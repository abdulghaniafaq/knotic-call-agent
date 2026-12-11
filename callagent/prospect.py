"""Emails to prospects, sent in the organiser's name. Templates live in agent/emails/*.txt."""
from __future__ import annotations

import html
import re
from datetime import datetime

from .config import ROOT, Config
from .db import DB, iso

EMAIL_DIR = ROOT / "agent" / "emails"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
OPTOUT = "Prefer not to hear from us? Reply STOP and we won't contact you again."


class _Safe(dict):
    def __missing__(self, key):
        return ""


def signature(cfg: Config) -> str:
    return f"{cfg.organizer_name}\nKNOTiC Labs | labs.knotic.co"


def render(name: str, cfg: Config, values: dict) -> tuple[str, str, str]:
    raw = (EMAIL_DIR / f"{name}.txt").read_text(encoding="utf-8")
    first, _, body = raw.partition("\n")
    subject_t = first.removeprefix("Subject:").strip()
    vals = _Safe(organizer_name=cfg.organizer_name, organizer_first=cfg.organizer_name.split()[0],
                 meeting_minutes=cfg.meeting_minutes, signature=signature(cfg), optout=OPTOUT,
                 meeting_link=cfg.meeting_link or "(the link will follow in a separate email)")
    vals.update({k: v for k, v in values.items() if v not in (None, "")})
    vals.setdefault("topic", f"where automation could help {vals.get('company') or 'your team'}")
    if not vals.get("first_name"):
        vals["first_name"] = "there"
    if not vals.get("company"):
        vals["company"] = "your team"
    subject = subject_t.format_map(vals).replace("\r", " ").replace("\n", " ").strip()[:200]
    text = body.strip("\n").format_map(vals)
    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
    html_body = "<div style='font-family:Arial,sans-serif;font-size:14px;color:#111;line-height:1.5'>" + "".join(
        f"<p>{_linkify(html.escape(p)).replace(chr(10), '<br>')}</p>" for p in text.split("\n\n")) + "</div>"
    return subject, text, html_body


def _linkify(s: str) -> str:
    return re.sub(r"(https://[^\s<]+)", r"<a href='\1'>\1</a>", s)


def can_email(db: DB, cfg: Config, phone: str, email: str) -> bool:
    return bool(cfg.prospect_emails and email and EMAIL_RE.match(email) and not (phone and db.is_dnc(phone)))


def queue_prospect(db: DB, cfg: Config, kind: str, key: str, to: list[str], cc: list[str], values: dict,
                   now: datetime, ics: str = "", ics_method: str = "") -> bool:
    subject, text, body = render(kind, cfg, values)
    import json
    recipients = {"to": to, "cc": cc}
    with db.lock:
        return db.conn.execute(
            "INSERT OR IGNORE INTO outbox (kind, dedupe_key, subject, body_text, body_html, created_at, to_json, ics,"
            " ics_method) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"prospect:{kind}", key, subject, text, body, iso(now), json.dumps(recipients), ics,
             ics_method)).rowcount == 1
