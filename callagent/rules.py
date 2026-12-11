"""Compliance and pacing rules: who may be called, and when (in the lead's own time zone)."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import Config
from .db import DB, parse_iso

CALLABLE_STATUSES = {"new", "retry", "callback"}


def calling_window(cfg: Config, now: datetime, phone: str = "") -> tuple[bool, str]:
    """Is it OK to start a call to this number right now? Leaves room to finish before CALL_END.
    Uses the lead's local time zone and working week (e.g. Sun-Thu in Saudi Arabia)."""
    tz = cfg.tz_for(phone) if phone else cfg.tz
    days = cfg.days_for(phone) if phone else cfg.call_days
    local = now.astimezone(tz)
    label = tz.key
    if local.date() in cfg.holidays:
        return False, f"{local:%d %b %Y} is a holiday"
    if local.weekday() not in days:
        return False, f"{local:%A} is not a calling day ({label})"
    start = local.replace(hour=cfg.call_start.hour, minute=cfg.call_start.minute, second=0, microsecond=0)
    end = local.replace(hour=cfg.call_end.hour, minute=cfg.call_end.minute, second=0, microsecond=0)
    if local < start:
        return False, f"before {cfg.call_start:%H:%M} {label}"
    if local + timedelta(minutes=cfg.max_call_minutes) > end:
        return False, f"too close to or after {cfg.call_end:%H:%M} {label}"
    return True, "ok"


def next_open_time(cfg: Config, after: datetime, phone: str, same_clock: bool = True) -> datetime:
    """Next moment the number may be called (used to move a missed callback to the next working day)."""
    tz = cfg.tz_for(phone)
    t = after.astimezone(tz)
    for _ in range(30):
        t = t + timedelta(days=1)
        if same_clock:
            cand = t
        else:
            cand = t.replace(hour=cfg.call_start.hour, minute=cfg.call_start.minute)
        if calling_window(cfg, cand, phone)[0]:
            return cand
        cand = t.replace(hour=cfg.call_start.hour, minute=cfg.call_start.minute, second=0, microsecond=0)
        if calling_window(cfg, cand, phone)[0]:
            return cand
    return after + timedelta(days=1)


def check_callback_time(cfg: Config, when: datetime, now: datetime, phone: str) -> tuple[bool, str, datetime | None]:
    """Is this a time we may call back? Returns (ok, reason, suggested_alternative)."""
    if when < now + timedelta(minutes=10):
        alt = now + timedelta(minutes=30)
        ok, _ = calling_window(cfg, alt, phone)
        return False, "that time has passed or is too soon", alt if ok else next_open_time(cfg, now, phone, False)
    if when > now + timedelta(days=30):
        return False, "that is more than 30 days away", None
    ok, why = calling_window(cfg, when, phone)
    if not ok:
        local = when.astimezone(cfg.tz_for(phone))
        start = local.replace(hour=cfg.call_start.hour, minute=cfg.call_start.minute, second=0, microsecond=0)
        if local < start and calling_window(cfg, start, phone)[0]:
            return False, why, start
        return False, why, next_open_time(cfg, when, phone, False)
    return True, "ok", None


def resolve_stale(db: DB, cfg: Config, phone: str, now: datetime) -> None:
    """A placed call with no report after REPORT_WAIT_MINUTES: mark it lost so the lead can move on."""
    lead = db.get_lead(phone)
    if not lead or lead["status"] != "in_progress":
        return
    last = db.one("SELECT * FROM calls WHERE phone=? AND direction='outbound' ORDER BY placed_at DESC LIMIT 1",
                  (phone,))
    placed = parse_iso(last["placed_at"]) if last else None
    if placed is None or now - placed >= timedelta(minutes=cfg.report_wait_minutes):
        if last and not last["report_received_at"]:
            db.update_call(last["call_id"], state="report_missing")
        if last and last["purpose"] == "callback":
            db.set_status(phone, "callback", "no call report received; callback will be retried", now)
            db.x("UPDATE leads SET callback_at=? WHERE phone=?",
                 (next_open_time(cfg, now, phone).astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"), phone))
        elif db.attempts_total(phone) >= cfg.max_attempts_total:
            db.set_status(phone, "review", "no call report received; check the Vapi dashboard", now)
        else:
            db.set_status(phone, "retry", "no call report received", now)


def eligibility(db: DB, cfg: Config, phone: str, now: datetime) -> tuple[bool, str]:
    lead = db.get_lead(phone)
    if lead is None:
        return False, "not in lead list"
    if db.is_dnc(phone):
        return False, "on do-not-call list"
    if lead["status"] not in CALLABLE_STATUSES:
        return False, f"status is {lead['status']}"
    if not any(phone.startswith("+" + cc) for cc in cfg.allowed_country_codes):
        return False, "country not allowed"
    ok, why = calling_window(cfg, now, phone)
    if not ok:
        return False, f"outside calling hours ({why})"
    tz = cfg.tz_for(phone)
    day_start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)

    if lead["status"] == "callback":
        # they asked for this call: consent given; only the time, daily cap and tries matter
        due = parse_iso(lead["callback_at"])
        if due is None:
            return False, "callback time not set (Abdul to arrange)"
        if now < due:
            return False, f"callback due {due.astimezone(tz):%a %d %b %H:%M}"
        if (lead["callback_tries"] or 0) >= cfg.callback_max_tries:
            return False, "callback tries used up"
        if db.attempts_since(phone, day_start) >= cfg.max_attempts_per_day + 1:
            return False, "daily attempt limit reached"
        return True, "callback due"

    if cfg.mode == "warm":
        if lead["consent"] != "yes":
            return False, "no consent to call (warm mode only calls leads who agreed)"
    else:
        if not cfg.registered_140_number:
            return False, "cold mode needs a registered 140-series number"
        if phone.startswith("+91") and lead["ncpr_checked"] != "yes":
            return False, "not scrubbed against the DND/NCPR registry"
    if db.attempts_since(phone, day_start) >= cfg.max_attempts_per_day:
        return False, "daily attempt limit reached"
    if db.attempts_since(phone, now - timedelta(days=7), include_callbacks=False) >= cfg.max_attempts_per_week:
        return False, "weekly attempt limit reached"
    if db.attempts_total(phone) >= cfg.max_attempts_total:
        return False, "total attempt limit reached"
    return True, "ok"
