"""Place calls to eligible leads, one at a time, within the rules."""
from __future__ import annotations

import fcntl
import time as _time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .assistant import call_variables
from .config import Config
from .db import DB, utcnow
from .rules import eligibility, resolve_stale
from .vapi_client import VapiClient, VapiError
from .alerts import queue_alert


@dataclass
class RunResult:
    placed: list[tuple[str, str]] = field(default_factory=list)      # (phone, call_id)
    skipped: list[tuple[str, str]] = field(default_factory=list)     # (phone, reason)
    errors: list[tuple[str, str]] = field(default_factory=list)      # (phone, error)
    stopped: str = ""

    def lines(self) -> list[str]:
        out = [f"Placed {len(self.placed)} call(s), skipped {len(self.skipped)}, errors {len(self.errors)}."]
        if self.stopped:
            out.append(f"Stopped: {self.stopped}")
        out += [f"  CALLED  {p}  call {c}" for p, c in self.placed]
        out += [f"  SKIP    {p}  {r}" for p, r in self.skipped]
        out += [f"  ERROR   {p}  {e}" for p, e in self.errors]
        return out


class RunLock:
    def __init__(self, db_path: str):
        self.path = Path(db_path + ".dial.lock") if db_path != ":memory:" else None
        self.fh = None

    def __enter__(self):
        if self.path:
            self.fh = open(self.path, "w")
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.fh.close()
                raise RuntimeError("Another dial run is already in progress")
        return self

    def __exit__(self, *exc):
        if self.fh:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()


def run(cfg: Config, db: DB, client: VapiClient | None, *, dry_run: bool = False,
        max_calls: int | None = None, now_fn: Callable[[], datetime] = utcnow,
        sleep_fn: Callable[[float], None] = _time.sleep) -> RunResult:
    res = RunResult()
    limit = cfg.max_calls_per_run if max_calls is None else max_calls
    with RunLock(cfg.db_path):
        paused = db.paused()
        if paused:
            res.stopped = f"dialling is paused ({paused}). Run `resume` to continue"
            return res
        now = now_fn()
        for row in db.q("SELECT phone FROM leads WHERE status='in_progress'"):
            resolve_stale(db, cfg, row["phone"], now)

        # due callbacks first (they asked for them), then new leads, then retries
        candidates = db.q(
            "SELECT * FROM leads WHERE status IN ('new','retry','callback') "
            "ORDER BY CASE status WHEN 'callback' THEN 0 WHEN 'new' THEN 1 ELSE 2 END, "
            "COALESCE(callback_at, ''), created_at, rowid")
        first = True
        hours_skips = 0
        for lead in candidates:
            if len(res.placed) >= limit:
                res.stopped = f"reached the limit of {limit} calls for this run"
                break
            phone = lead["phone"]
            now = now_fn()
            ok, why = eligibility(db, cfg, phone, now)
            if not ok:
                res.skipped.append((phone, why))
                hours_skips += why.startswith("outside calling hours")
                continue
            if dry_run:
                res.placed.append((phone, "(dry run)"))
                continue
            if not first and cfg.seconds_between_calls > 0:
                sleep_fn(cfg.seconds_between_calls)
                now = now_fn()
                if db.paused():
                    res.stopped = f"dialling was paused during the run ({db.paused()})"
                    break
                ok, why = eligibility(db, cfg, phone, now)   # hours may have ended, a DNC may have arrived
                if not ok:
                    res.skipped.append((phone, why))
                    hours_skips += why.startswith("outside calling hours")
                    continue
            first = False

            lead = db.get_lead(phone)
            is_callback = lead["status"] == "callback"
            mode = "callback" if is_callback else cfg.mode
            variables = call_variables(lead, mode, cfg, now)
            name = f"{lead['first_name']} {lead['last_name']}".strip()
            call = None
            for attempt in range(2):
                try:
                    call = client.create_call(cfg.assistant_id, cfg.phone_number_id, phone, name, variables)
                    break
                except VapiError as e:
                    if e.fatal:
                        res.errors.append((phone, str(e)))
                        res.stopped = "Vapi rejected the API key, account or credit; fix it before the next run"
                        queue_alert(db, cfg, "Vapi refused calls: dialling stopped",
                                    f"The dialler stopped because Vapi returned: {e}\n\nFix the Vapi key, "
                                    "assistant, phone number or credit, then run dial again.", now)
                        return res
                    if e.retryable and attempt == 0:
                        sleep_fn(15)
                        continue
                    res.errors.append((phone, str(e)))
                    if not e.retryable:
                        db.set_status(phone, "error", f"Vapi refused this call: {e.message}"[:300], now)
                    break
            if call:
                db.add_call(call["id"], phone, now_fn(), "outbound", "callback" if is_callback else
                            ("retry" if lead["status"] == "retry" else "first"))
                if is_callback:
                    db.x("UPDATE leads SET callback_tries=COALESCE(callback_tries,0)+1 WHERE phone=?", (phone,))
                db.set_status(phone, "in_progress", "", now)
                res.placed.append((phone, call["id"]))
        else:
            if not res.placed and candidates and hours_skips == len(res.skipped) and hours_skips:
                res.stopped = "outside calling hours for every lead (" + res.skipped[0][1].split("(", 1)[-1]
    return res
