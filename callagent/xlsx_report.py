"""Excel activity report (Summary, Calls, Meetings, Pipeline) for team updates."""
from __future__ import annotations

from datetime import datetime, timedelta

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .config import Config
from .db import DB, iso, parse_iso
from .reports import OUTCOME_LABEL
from .stats import LABELS, funnel

HEAD = PatternFill("solid", fgColor="1F3A5F")


def _local(cfg, s):
    dt = parse_iso(s)
    return dt.astimezone(cfg.tz).replace(tzinfo=None) if dt else None


def _sheet(ws, headers, rows, widths):
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = HEAD
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r in rows:
        ws.append([_safe(v) for v in r])
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if isinstance(c.value, datetime):
                c.number_format = "dd mmm yyyy hh:mm"


def _safe(v):
    # stop spreadsheet formula injection from text the caller said
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") and not v[1:2].isdigit():
        return "'" + v
    if isinstance(v, str):
        return "".join(ch for ch in v if ch in "\t\n\r" or ord(ch) >= 32)[:32000]
    return v


def build(db: DB, cfg: Config, start_day, end_day, path: str) -> dict:
    tz = cfg.tz
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=tz)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=tz) + timedelta(days=1)
    f = funnel(db, start, end)
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    period = f"{start_day:%d %b %Y}" + ("" if start_day == end_day else f" to {end_day:%d %b %Y}")
    ws.append(["KNOTiC Labs AI call agent report", period])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    ws.append(["Metric", "Value"])
    for c in ws[3]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = HEAD
    for k, label in LABELS:
        ws.append([label, f[k] if f[k] is not None else "-"])
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 22

    calls = db.q("SELECT c.*, l.first_name, l.last_name, l.company, l.title, l.email FROM calls c LEFT JOIN leads l "
                 "ON l.phone=c.phone WHERE c.placed_at>=? AND c.placed_at<? ORDER BY c.placed_at", (iso(start), iso(end)))
    _sheet(wb.create_sheet("Calls"),
           ["Time (IST)", "Direction", "Name", "Company", "Title", "Phone", "Email", "Outcome", "Score", "Grade",
            "Interest", "Decision maker", "Timeline", "Budget", "Meeting", "Callback", "Next step", "Pain points",
            "AI issues", "Duration (s)", "Cost (USD)", "Summary", "Recording"],
           [[_local(cfg, c["placed_at"]), c["direction"], f"{c['first_name'] or ''} {c['last_name'] or ''}".strip(),
             c["company"], c["title"], c["phone"], c["email"],
             OUTCOME_LABEL.get(c["outcome"], c["outcome"] or "awaiting report"), c["score"], c["grade"], c["interest"],
             c["decision_maker"], c["timeline"], c["budget"], c["meeting_time"], c["callback_time"], c["next_step"],
             c["pain_points"], c["agent_issues"], c["duration_s"], c["cost"], c["summary"], c["recording_url"]]
            for c in calls],
           [17, 10, 20, 24, 18, 16, 24, 22, 7, 7, 9, 10, 11, 11, 24, 24, 30, 30, 24, 9, 9, 50, 30])

    meetings = db.q("SELECT m.*, l.first_name, l.last_name, l.company, l.title FROM meetings m LEFT JOIN leads l ON "
                    "l.phone=m.phone WHERE m.created_at>=? AND m.created_at<? ORDER BY m.start_at", (iso(start), iso(end)))
    _sheet(wb.create_sheet("Meetings"), ["Meeting time (IST)", "Status", "Name", "Company", "Title", "Email", "Notes"],
           [[_local(cfg, m["start_at"]), m["status"], f"{m['first_name'] or ''} {m['last_name'] or ''}".strip(),
             m["company"], m["title"], m["email"], m["notes"]] for m in meetings],
           [20, 11, 22, 26, 20, 28, 40])

    pipe = db.q("SELECT status, COUNT(*) c FROM leads GROUP BY status ORDER BY c DESC")
    _sheet(wb.create_sheet("Pipeline"), ["Lead status", "Leads"], [[p["status"], p["c"]] for p in pipe], [20, 10])
    wb.save(path)
    return f
