"""Settings, read from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

# Local time zone and working week by country calling code (longest code wins).
COUNTRY_TZ = {
    "91": "Asia/Kolkata", "971": "Asia/Dubai", "966": "Asia/Riyadh", "974": "Asia/Qatar",
    "965": "Asia/Kuwait", "973": "Asia/Bahrain", "968": "Asia/Muscat", "44": "Europe/London",
    "65": "Asia/Singapore",
}
SUN_THU = [6, 0, 1, 2, 3]
COUNTRY_WORKWEEK = {"966": SUN_THU, "974": SUN_THU, "965": SUN_THU, "973": SUN_THU, "968": SUN_THU}
COUNTRY_LABEL = {"91": "India", "971": "UAE", "966": "Saudi", "974": "Qatar", "965": "Kuwait",
                 "973": "Bahrain", "968": "Oman", "44": "UK", "65": "Singapore"}


def country_code(phone: str) -> str:
    digits = phone.lstrip("+")
    for n in (3, 2, 1):
        if digits[:n] in COUNTRY_TZ:
            return digits[:n]
    return ""


def load_dotenv(path: str | os.PathLike = ROOT / ".env", env: dict | None = None) -> None:
    """Minimal .env loader. Existing environment variables win."""
    env = os.environ if env is None else env
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if value.startswith("#"):
            value = ""                      # KEY=   # comment  -> empty value
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        env.setdefault(key, value)


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


def _int(v: str | None, default: int, name: str, errors: list) -> int:
    if v is None or v.strip() == "":
        return default
    try:
        return int(v.strip())
    except ValueError:
        errors.append(f"{name} must be a whole number, got {v!r}")
        return default


def _time(v: str | None, default: str, name: str, errors: list) -> time:
    s = (v or default).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        errors.append(f"{name} must look like 10:00, got {s!r}")
        s = default
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    return time(int(m.group(1)), int(m.group(2)))


def _list(v: str | None) -> list[str]:
    return [x.strip() for x in (v or "").replace(";", ",").split(",") if x.strip()]


@dataclass
class Config:
    # Vapi
    vapi_api_key: str = ""
    vapi_base_url: str = "https://api.vapi.ai"
    assistant_id: str = ""
    phone_number_id: str = ""
    credential_id: str = ""
    voice_provider: str = "vapi"
    voice_id: str = "Elliot"
    llm_model: str = "gpt-4o"
    transcriber_language: str = "en-IN"
    agent_name: str = "Aria"

    # Who may be called
    mode: str = "warm"                     # warm = consented leads only; cold = needs registered 140 number
    registered_140_number: bool = False
    allowed_country_codes: list[str] = field(default_factory=lambda: ["91"])

    # When
    timezone: str = "Asia/Kolkata"
    call_days: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    call_start: time = time(10, 0)
    call_end: time = time(18, 0)
    max_call_minutes: int = 5
    holidays: set[date] = field(default_factory=set)

    # How often
    max_attempts_per_day: int = 1
    max_attempts_per_week: int = 2
    max_attempts_total: int = 3
    max_calls_per_run: int = 20
    seconds_between_calls: int = 60
    report_wait_minutes: int = 120

    # Webhook
    public_base_url: str = ""
    webhook_auth: str = "hmac"             # hmac | secret | none
    webhook_secret: str = ""
    signature_tolerance_seconds: int = 900

    # Email
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = ""
    email_to: list[str] = field(default_factory=list)
    email_per_call: str = "connected"      # all | connected | none
    digest_when_empty: bool = True

    # Meetings (in the organiser's time zone = TIMEZONE)
    organizer_name: str = "Abdul Ghani"
    organizer_email: str = ""
    meeting_minutes: int = 20
    meeting_days: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    meeting_start: time = time(11, 0)
    meeting_end: time = time(18, 0)
    meeting_buffer_minutes: int = 10
    min_notice_hours: int = 3
    booking_horizon_days: int = 10
    meeting_link: str = ""
    calendar_ics_url: str = ""

    # Live transfer to a human
    transfer_number: str = ""
    transfer_days: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    transfer_start: time = time(11, 0)
    transfer_end: time = time(18, 0)

    # Prospect emails and callbacks
    prospect_emails: bool = True
    followup_on_voicemail: bool = True
    callback_max_tries: int = 2
    inbound_enabled: bool = True

    # Safety
    auto_pause_after_failures: int = 5
    dashboard_password: str = ""

    # Storage
    db_path: str = str(ROOT / "data" / "callagent.db")

    load_errors: list[str] = field(default_factory=list)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def tz_for(self, phone: str) -> ZoneInfo:
        cc = country_code(phone or "")
        if not cc or cc == "91":
            return self.tz        # India follows TIMEZONE; unknown countries too
        return ZoneInfo(COUNTRY_TZ[cc])

    def days_for(self, phone: str) -> list[int]:
        return COUNTRY_WORKWEEK.get(country_code(phone or ""), self.call_days)

    @property
    def webhook_url(self) -> str:
        return self.public_base_url.rstrip("/") + "/vapi/webhook" if self.public_base_url else ""

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Config":
        e = os.environ if env is None else env
        errors: list[str] = []
        g = lambda k, d="": (e.get(k) or d).strip()

        def days_of(name):
            out = []
            for d in _list(g(name, "Mon,Tue,Wed,Thu,Fri")):
                key = d[:3].lower()
                if key in DAY_NAMES:
                    out.append(DAY_NAMES.index(key))
                else:
                    errors.append(f"{name} has an unknown day {d!r}")
            return out or [0, 1, 2, 3, 4]
        days = days_of("CALL_DAYS")
        holidays = set()
        hol_items = _list(g("HOLIDAYS"))
        hol_file = g("HOLIDAYS_FILE")
        if hol_file:
            hp = Path(hol_file)
            if not hp.is_absolute():
                hp = ROOT / hp
            if hp.exists():
                for line in hp.read_text(encoding="utf-8").splitlines():
                    line = line.split("#", 1)[0].strip()
                    if line:
                        hol_items.append(line)
            else:
                errors.append(f"HOLIDAYS_FILE not found: {hp}")
        for h in hol_items:
            try:
                holidays.add(date.fromisoformat(h))
            except ValueError:
                errors.append(f"Holiday {h!r} is not a YYYY-MM-DD date")

        cfg = cls(
            vapi_api_key=g("VAPI_API_KEY"),
            vapi_base_url=g("VAPI_BASE_URL", "https://api.vapi.ai").rstrip("/"),
            assistant_id=g("VAPI_ASSISTANT_ID"),
            phone_number_id=g("VAPI_PHONE_NUMBER_ID"),
            credential_id=g("VAPI_WEBHOOK_CREDENTIAL_ID"),
            voice_provider=g("VAPI_VOICE_PROVIDER", "vapi"),
            voice_id=g("VAPI_VOICE_ID", "Elliot"),
            llm_model=g("LLM_MODEL", "gpt-4o"),
            transcriber_language=g("TRANSCRIBER_LANGUAGE", "en-IN"),
            agent_name=g("AGENT_NAME", "Aria"),
            mode=g("MODE", "warm").lower(),
            registered_140_number=_bool(e.get("REGISTERED_140_NUMBER"), False),
            allowed_country_codes=[c.lstrip("+") for c in _list(g("ALLOWED_COUNTRY_CODES", "91"))],
            timezone=g("TIMEZONE", "Asia/Kolkata"),
            call_days=days or [0, 1, 2, 3, 4],
            call_start=_time(e.get("CALL_START"), "10:00", "CALL_START", errors),
            call_end=_time(e.get("CALL_END"), "18:00", "CALL_END", errors),
            max_call_minutes=_int(e.get("MAX_CALL_MINUTES"), 5, "MAX_CALL_MINUTES", errors),
            holidays=holidays,
            max_attempts_per_day=_int(e.get("MAX_ATTEMPTS_PER_DAY"), 1, "MAX_ATTEMPTS_PER_DAY", errors),
            max_attempts_per_week=_int(e.get("MAX_ATTEMPTS_PER_WEEK"), 2, "MAX_ATTEMPTS_PER_WEEK", errors),
            max_attempts_total=_int(e.get("MAX_ATTEMPTS_TOTAL"), 3, "MAX_ATTEMPTS_TOTAL", errors),
            max_calls_per_run=_int(e.get("MAX_CALLS_PER_RUN"), 20, "MAX_CALLS_PER_RUN", errors),
            seconds_between_calls=_int(e.get("SECONDS_BETWEEN_CALLS"), 60, "SECONDS_BETWEEN_CALLS", errors),
            report_wait_minutes=_int(e.get("REPORT_WAIT_MINUTES"), 120, "REPORT_WAIT_MINUTES", errors),
            public_base_url=g("PUBLIC_BASE_URL"),
            webhook_auth=g("WEBHOOK_AUTH", "hmac").lower(),
            webhook_secret=g("WEBHOOK_SECRET"),
            signature_tolerance_seconds=_int(e.get("SIGNATURE_TOLERANCE_SECONDS"), 900, "SIGNATURE_TOLERANCE_SECONDS", errors),
            smtp_host=g("SMTP_HOST", "smtp.gmail.com"),
            smtp_port=_int(e.get("SMTP_PORT"), 587, "SMTP_PORT", errors),
            smtp_user=g("SMTP_USER"),
            smtp_password=g("SMTP_PASSWORD"),
            email_from=g("EMAIL_FROM") or g("SMTP_USER"),
            email_to=_list(g("EMAIL_TO")),
            email_per_call=g("EMAIL_PER_CALL", "connected").lower(),
            digest_when_empty=_bool(e.get("DIGEST_WHEN_EMPTY"), True),
            organizer_name=g("ORGANIZER_NAME", "Abdul Ghani"),
            organizer_email=g("ORGANIZER_EMAIL") or g("EMAIL_FROM") or g("SMTP_USER"),
            meeting_minutes=_int(e.get("MEETING_MINUTES"), 20, "MEETING_MINUTES", errors),
            meeting_days=days_of("MEETING_DAYS"),
            meeting_start=_time(e.get("MEETING_START"), "11:00", "MEETING_START", errors),
            meeting_end=_time(e.get("MEETING_END"), "18:00", "MEETING_END", errors),
            meeting_buffer_minutes=_int(e.get("MEETING_BUFFER_MINUTES"), 10, "MEETING_BUFFER_MINUTES", errors),
            min_notice_hours=_int(e.get("MIN_NOTICE_HOURS"), 3, "MIN_NOTICE_HOURS", errors),
            booking_horizon_days=_int(e.get("BOOKING_HORIZON_DAYS"), 10, "BOOKING_HORIZON_DAYS", errors),
            meeting_link=g("MEETING_LINK"),
            calendar_ics_url=g("CALENDAR_ICS_URL"),
            transfer_number=g("TRANSFER_NUMBER"),
            transfer_days=days_of("TRANSFER_DAYS"),
            transfer_start=_time(e.get("TRANSFER_START"), "11:00", "TRANSFER_START", errors),
            transfer_end=_time(e.get("TRANSFER_END"), "18:00", "TRANSFER_END", errors),
            prospect_emails=_bool(e.get("PROSPECT_EMAILS"), True),
            followup_on_voicemail=_bool(e.get("FOLLOWUP_ON_VOICEMAIL"), True),
            callback_max_tries=_int(e.get("CALLBACK_MAX_TRIES"), 2, "CALLBACK_MAX_TRIES", errors),
            inbound_enabled=_bool(e.get("INBOUND_ENABLED"), True),
            auto_pause_after_failures=_int(e.get("AUTO_PAUSE_AFTER_FAILURES"), 5, "AUTO_PAUSE_AFTER_FAILURES", errors),
            dashboard_password=g("DASHBOARD_PASSWORD"),
            db_path=g("DB_PATH") or str(ROOT / "data" / "callagent.db"),
        )
        if cfg.transfer_number:
            from .phone import PhoneError, normalise
            try:
                cfg.transfer_number = normalise(cfg.transfer_number, list(COUNTRY_TZ) + ["1"])
            except PhoneError as ex:
                errors.append(f"TRANSFER_NUMBER is not a valid phone number: {ex}")
                cfg.transfer_number = ""
        try:
            ZoneInfo(cfg.timezone)
        except Exception:
            errors.append(f"TIMEZONE {cfg.timezone!r} is not valid")
            cfg.timezone = "Asia/Kolkata"
        cfg.load_errors = errors
        return cfg

    def problems(self, purpose: str) -> list[str]:
        """Settings problems that block a given command: dial | server | email | setup."""
        p = list(self.load_errors)
        if self.mode not in {"warm", "cold"}:
            p.append("MODE must be warm or cold")
        if self.call_start >= self.call_end:
            p.append("CALL_START must be earlier than CALL_END")
        if self.max_attempts_per_day < 1 or self.max_attempts_per_week < 1 or self.max_attempts_total < 1:
            p.append("Attempt limits must be at least 1")
        if self.max_attempts_per_day > self.max_attempts_per_week:
            p.append("MAX_ATTEMPTS_PER_DAY cannot exceed MAX_ATTEMPTS_PER_WEEK")
        if self.meeting_start >= self.meeting_end:
            p.append("MEETING_START must be earlier than MEETING_END")
        if self.transfer_number and self.transfer_start >= self.transfer_end:
            p.append("TRANSFER_START must be earlier than TRANSFER_END")
        if not 5 <= self.meeting_minutes <= 180:
            p.append("MEETING_MINUTES must be between 5 and 180")
        if self.calendar_ics_url and not (self.calendar_ics_url.startswith("https://") or
                                          self.calendar_ics_url.startswith(("http://127.0.0.1", "http://localhost"))):
            p.append("CALENDAR_ICS_URL must start with https://")
        if purpose == "dial":
            for k, v in [("VAPI_API_KEY", self.vapi_api_key), ("VAPI_ASSISTANT_ID", self.assistant_id),
                         ("VAPI_PHONE_NUMBER_ID", self.phone_number_id)]:
                if not v:
                    p.append(f"{k} is not set")
            if self.mode == "cold" and not self.registered_140_number:
                p.append("MODE=cold needs REGISTERED_140_NUMBER=true. Cold promotional calls in India "
                         "must come from a registered 140-series number.")
        if purpose == "server":
            if self.webhook_auth not in {"hmac", "secret", "none"}:
                p.append("WEBHOOK_AUTH must be hmac, secret or none")
            if self.webhook_auth in {"hmac", "secret"} and not self.webhook_secret:
                p.append("WEBHOOK_SECRET is not set")
        if purpose == "setup":
            if not self.vapi_api_key:
                p.append("VAPI_API_KEY is not set")
            if not self.public_base_url.startswith("https://"):
                p.append("PUBLIC_BASE_URL must be the https:// address of your webhook server")
        if purpose in {"server", "email"}:
            if self.email_per_call not in {"all", "connected", "none"}:
                p.append("EMAIL_PER_CALL must be all, connected or none")
            if not self.email_to:
                p.append("EMAIL_TO is not set")
            if not self.smtp_host:
                p.append("SMTP_HOST is not set")
        return p
