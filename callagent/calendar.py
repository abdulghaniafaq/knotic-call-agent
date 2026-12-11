"""Meeting slots and calendar invites.

Free time = meeting hours (MEETING_DAYS / MEETING_START-END in TIMEZONE)
            minus busy events from the organiser's calendar feed (CALENDAR_ICS_URL, e.g. Google Calendar's
            "secret address in iCal format") minus meetings already booked here.
"""
from __future__ import annotations

import re
import threading
import time as _time
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from dateutil.rrule import rrulestr

from .config import Config
from .db import DB, iso, parse_iso

SLOT_STEP_MIN = 30
MAX_OCCURRENCES = 1000

# common Windows / Outlook time zone names seen in ICS feeds
WINDOWS_TZ = {"India Standard Time": "Asia/Kolkata", "Arabian Standard Time": "Asia/Dubai",
              "Arab Standard Time": "Asia/Riyadh", "GMT Standard Time": "Europe/London",
              "UTC": "UTC", "Coordinated Universal Time": "UTC"}


# ------------------------------------------------------------------ ICS parsing
def _unfold(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]", "", text).split("\n")


def _prop(line: str) -> tuple[str, dict, str]:
    # NAME;PARAM=VAL;PARAM2="x:y":VALUE  (colons can appear inside quoted params)
    i, inq = 0, False
    while i < len(line):
        c = line[i]
        if c == '"':
            inq = not inq
        elif c == ":" and not inq:
            break
        i += 1
    head, value = line[:i], line[i + 1:]
    parts = head.split(";")
    params = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            params[k.upper()] = v.strip('"')
    return parts[0].upper(), params, value


def _zone(name: str | None, default: ZoneInfo) -> ZoneInfo:
    if not name:
        return default
    name = WINDOWS_TZ.get(name, name)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return default


def _dt(value: str, params: dict, default: ZoneInfo) -> tuple[datetime, bool]:
    """Returns (aware datetime, is_all_day)."""
    v = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", v):
        d = datetime.strptime(v[:8], "%Y%m%d")
        return d.replace(tzinfo=default), True
    if v.endswith("Z"):
        return datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc), False
    return datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=_zone(params.get("TZID"), default)), False


def _duration(v: str) -> timedelta | None:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", v.strip())
    if not m:
        return None
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(x) if x else 0 for x in m.groups()[1:])
    return sign * timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def parse_busy(text: str, default_tz: ZoneInfo, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Busy intervals overlapping [start, end) from an ICS feed. Skips cancelled and 'free' events,
    expands repeating events, honours EXDATE and moved single occurrences (RECURRENCE-ID)."""
    events, cur = [], None
    for line in _unfold(text):
        if line.upper() == "BEGIN:VEVENT":
            cur = {"EXDATE": [], "RDATE": []}
        elif line.upper() == "END:VEVENT":
            if cur is not None:
                events.append(cur)
            cur = None
        elif cur is not None and line:
            name, params, value = _prop(line)
            if name in ("EXDATE", "RDATE"):
                cur[name].append((params, value))
            else:
                cur[name] = (params, value)

    overridden: dict[str, set] = {}
    for ev in events:
        if "RECURRENCE-ID" in ev and "UID" in ev:
            try:
                rid, _ = _dt(ev["RECURRENCE-ID"][1], ev["RECURRENCE-ID"][0], default_tz)
                overridden.setdefault(ev["UID"][1], set()).add(rid.astimezone(timezone.utc))
            except ValueError:
                pass

    busy = []
    for ev in events:
        if "DTSTART" not in ev:
            continue
        if ev.get("STATUS", ({}, ""))[1].upper() == "CANCELLED":
            continue
        if ev.get("TRANSP", ({}, ""))[1].upper() == "TRANSPARENT":
            continue
        try:
            s, all_day = _dt(ev["DTSTART"][1], ev["DTSTART"][0], default_tz)
            if "DTEND" in ev:
                e, _ = _dt(ev["DTEND"][1], ev["DTEND"][0], default_tz)
            elif "DURATION" in ev and _duration(ev["DURATION"][1]) is not None:
                e = s + _duration(ev["DURATION"][1])
            else:
                e = s + (timedelta(days=1) if all_day else timedelta(0))
        except ValueError:
            continue
        length = e - s
        if length <= timedelta(0):
            continue

        if "RRULE" in ev and "RECURRENCE-ID" not in ev:
            rule = ev["RRULE"][1]
            m = re.search(r"UNTIL=(\d{8})(T(\d{6})Z?)?", rule)
            if m:   # dateutil needs UNTIL in UTC when DTSTART has a time zone
                if m.group(3):
                    u = datetime.strptime(m.group(1) + m.group(3), "%Y%m%d%H%M%S")
                    u = u.replace(tzinfo=timezone.utc) if m.group(0).endswith("Z") else u.replace(tzinfo=s.tzinfo)
                else:
                    u = datetime.strptime(m.group(1), "%Y%m%d").replace(tzinfo=s.tzinfo) + timedelta(days=1, seconds=-1)
                rule = rule.replace(m.group(0), "UNTIL=" + u.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
            try:
                rr = rrulestr(rule, dtstart=s, forceset=True)
            except (ValueError, TypeError):
                continue
            for params, value in ev["RDATE"]:
                for v in value.split(","):
                    try:
                        rr.rdate(_dt(v, params, default_tz)[0])
                    except ValueError:
                        pass
            for params, value in ev["EXDATE"]:
                for v in value.split(","):
                    try:
                        rr.exdate(_dt(v, params, default_tz)[0])
                    except ValueError:
                        pass
            skip = overridden.get(ev.get("UID", ({}, ""))[1], set())
            n = 0
            for occ in rr.xafter(start - length, inc=True):
                if occ >= end or n >= MAX_OCCURRENCES:
                    break
                n += 1
                if occ.astimezone(timezone.utc) in skip:
                    continue
                if occ + length > start:
                    busy.append((occ, occ + length))
        else:
            if s < end and e > start:
                busy.append((s, e))
    return sorted(busy)


class BusyFeed:
    """Fetches the calendar feed, caches it for 5 minutes, keeps the last good copy if a fetch fails."""

    def __init__(self, url: str, ttl: int = 300, timeout: float = 4.0):
        self.url, self.ttl, self.timeout = url, ttl, timeout
        self._text, self._at, self.last_error = None, 0.0, ""
        self._lock = threading.Lock()

    def text(self) -> str | None:
        if not self.url:
            return None
        with self._lock:
            if self._text is not None and _time.time() - self._at < self.ttl:
                return self._text
            try:
                r = requests.get(self.url, timeout=self.timeout)
                r.raise_for_status()
                if "BEGIN:VCALENDAR" not in r.text[:2000]:
                    raise ValueError("not an iCal feed")
                self._text, self._at, self.last_error = r.text, _time.time(), ""
            except Exception as e:  # network, HTTP or content problems
                self.last_error = f"{e.__class__.__name__}: {e}"[:200]
                self._at = _time.time() - self.ttl + 30      # retry in 30 s, not on every request
            return self._text


_feeds: dict[str, BusyFeed] = {}


def feed_for(cfg: Config) -> BusyFeed:
    if cfg.calendar_ics_url not in _feeds:
        _feeds[cfg.calendar_ics_url] = BusyFeed(cfg.calendar_ics_url)
    return _feeds[cfg.calendar_ics_url]


# ------------------------------------------------------------------ slots
def busy_between(db: DB, cfg: Config, start: datetime, end: datetime, feed: BusyFeed | None = None):
    busy = [(parse_iso(m["start_at"]), parse_iso(m["end_at"])) for m in db.active_meetings(start, end)]
    feed = feed or feed_for(cfg)
    txt = feed.text()
    if txt:
        busy += parse_busy(txt, cfg.tz, start, end)
    return busy


def _candidate_starts(cfg: Config, day: date):
    tz = cfg.tz
    if day.weekday() not in cfg.meeting_days or day in cfg.holidays:
        return
    t = datetime.combine(day, cfg.meeting_start, tz)
    last = datetime.combine(day, cfg.meeting_end, tz) - timedelta(minutes=cfg.meeting_minutes)
    while t <= last:
        yield t
        t += timedelta(minutes=SLOT_STEP_MIN)


def _free(slot: datetime, cfg: Config, busy) -> bool:
    buf = timedelta(minutes=cfg.meeting_buffer_minutes)
    s, e = slot - buf, slot + timedelta(minutes=cfg.meeting_minutes) + buf
    return all(not (bs < e and be > s) for bs, be in busy)


def free_slots(db: DB, cfg: Config, now: datetime, day: date | None = None, part: str = "",
               limit: int = 3, feed: BusyFeed | None = None) -> list[datetime]:
    """Earliest free slot on each of the next days (or several on one requested day)."""
    tz = cfg.tz
    earliest = now + timedelta(hours=cfg.min_notice_hours)
    first_day = now.astimezone(tz).date()
    horizon = first_day + timedelta(days=cfg.booking_horizon_days)
    busy = busy_between(db, cfg, now, datetime.combine(horizon + timedelta(days=1), time(0), tz), feed)
    days = [day] if day else [first_day + timedelta(days=i) for i in range(cfg.booking_horizon_days + 1)]
    out = []
    for d in days:
        if d < first_day or d > horizon:
            continue
        for st in _candidate_starts(cfg, d):
            if st < earliest:
                continue
            if part == "morning" and st.hour >= 12:
                continue
            if part == "afternoon" and st.hour < 14:          # after lunch
                continue
            if _free(st, cfg, busy):
                out.append(st)
                if not day:
                    break            # one per day when no day was asked for
                if len(out) >= limit:
                    return out
        if len(out) >= limit:
            break
    return out


def validate_slot(db: DB, cfg: Config, start: datetime, now: datetime, feed: BusyFeed | None = None) -> str:
    """'' if the slot can be booked, otherwise the reason."""
    tz = cfg.tz
    local = start.astimezone(tz)
    if local < now.astimezone(tz) + timedelta(hours=cfg.min_notice_hours):
        return "too soon"
    if local.date() > now.astimezone(tz).date() + timedelta(days=cfg.booking_horizon_days):
        return "too far ahead"
    if local not in list(_candidate_starts(cfg, local.date())):
        return "outside meeting hours"
    busy = busy_between(db, cfg, local - timedelta(hours=3), local + timedelta(hours=3), feed)
    if not _free(local, cfg, busy):
        return "already taken"
    return ""


def parse_slot(value: str, cfg: Config) -> datetime | None:
    v = (value or "").strip().replace(" ", "T", 1) if value else ""
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=cfg.tz)


def describe(slot: datetime, cfg: Config, lead_tz: ZoneInfo | None = None) -> str:
    """'Thu 17 Dec, 4:00 PM IST (2:30 PM UAE time)'"""
    org = slot.astimezone(cfg.tz)
    txt = org.strftime("%a %d %b, %I:%M %p").replace(" 0", " ") + f" {_abbr(cfg.tz, org)}"
    if lead_tz and str(lead_tz) != str(cfg.tz):
        loc = slot.astimezone(lead_tz)
        txt += f" ({loc.strftime('%I:%M %p').lstrip('0')} {_abbr(lead_tz, loc)} their time)"
    return txt


def spoken(slot: datetime, cfg: Config, lead_tz: ZoneInfo | None = None) -> str:
    """How the agent should SAY a time: 'Wednesday 16 December at 4 PM India time (2:30 PM your time)'."""
    def clock(d):
        return d.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")
    org = slot.astimezone(cfg.tz)
    txt = f"{org:%A} {org.day} {org:%B} at {clock(org)}"
    if lead_tz and str(lead_tz) != str(cfg.tz):
        txt += f" India time ({clock(slot.astimezone(lead_tz))} your time)"
    return txt


def _abbr(tz: ZoneInfo, dt: datetime) -> str:
    name = str(tz)
    return {"Asia/Kolkata": "IST", "Asia/Dubai": "UAE", "Asia/Riyadh": "KSA", "Asia/Qatar": "Qatar",
            "Europe/London": "UK"}.get(name, dt.strftime("%Z") or name)


# ------------------------------------------------------------------ invites
def _esc(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


def build_ics(uid: str, start: datetime, end: datetime, summary: str, description: str, location: str,
              organizer_name: str, organizer_email: str, attendee_name: str, attendee_email: str,
              method: str = "REQUEST", sequence: int = 0, now: datetime | None = None) -> str:
    z = lambda d: d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    now = now or datetime.now(timezone.utc)
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//KNOTiC Labs//AI Call Agent//EN", "VERSION:2.0", "CALSCALE:GREGORIAN",
        f"METHOD:{method}", "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{z(now)}", f"DTSTART:{z(start)}",
        f"DTEND:{z(end)}", f"SEQUENCE:{sequence}", f"SUMMARY:{_esc(summary)}", f"DESCRIPTION:{_esc(description)}",
        f"LOCATION:{_esc(location)}",
        f"ORGANIZER;CN={_esc(organizer_name)}:mailto:{organizer_email}",
        f"ATTENDEE;CN={_esc(attendee_name or attendee_email)};ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee_email}",
        f"STATUS:{'CANCELLED' if method == 'CANCEL' else 'CONFIRMED'}", "TRANSP:OPAQUE",
        "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder", "TRIGGER:-PT15M", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def new_uid() -> str:
    return f"{uuid.uuid4()}@knotic-call-agent"
