"""Alert emails to the owner (separate from per-call reports)."""
from __future__ import annotations

import html
from datetime import datetime

from .config import Config
from .db import DB, iso


def queue_alert(db: DB, cfg: Config, title: str, body: str, now: datetime, key: str | None = None) -> bool:
    """One alert per key per hour, so a repeating problem doesn't flood the inbox."""
    hour = now.strftime("%Y%m%d%H")
    k = f"alert:{key or title}:{hour}"
    subject = f"[AI Call] ALERT: {title}"
    return db.queue_email("alert", k, subject, body,
                          f"<div style='font-family:Arial,sans-serif'><h2 style='color:#b00020'>{html.escape(title)}</h2>"
                          f"<p style='white-space:pre-wrap'>{html.escape(body)}</p></div>", now)
