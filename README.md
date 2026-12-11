# KNOTiC Labs AI Sales Call Agent (v2)

An AI voice agent (Vapi) that phones prospects on your behalf. It qualifies them, books meetings into your real calendar, schedules exact callbacks, puts hot prospects through to you live, answers when prospects call back, and emails you a scored report after every call, plus a daily digest and an Excel report.

**Start with `OWNER_CHECKLIST.md`.** It covers the outside accounts you need and the steps only you can do. Everything else is automated and checked by `doctor`.

## What a call looks like
1. `dial` picks eligible leads. Due callbacks go first, then new leads, then retries. It checks consent, the do-not-call list, the lead's local hours and weekend, holidays, attempt limits and the pause switch.
2. The agent says it's an AI calling for Abdul Ghani and that the call is recorded. It asks one or two questions and pitches to the person's role (CEO, COO or Head of Sales).
3. During the call it can:
   - check your calendar and book a meeting, sending the invite to the prospect with you in Cc;
   - schedule a callback at an exact local time;
   - email information about KNOTiC;
   - transfer the call live to your phone during your transfer hours;
   - block the number immediately if asked.
4. After the call you get an email with the outcome, a **lead score (0–100, grade A–D)**, decision maker, timeline, budget, pain points, any mistakes the AI made, the recording and the transcript. Grade A leads and live transfers are marked **HOT LEAD**.
5. If someone calls the number back, the agent answers, greets them by name and knows the context. New callers are added as leads.

## Live dashboard
Open `https://<your server>/dashboard` (set `DASHBOARD_PASSWORD`; any user name). You'll see:
- calls happening right now, with the transcript streaming as people speak;
- today's KPIs, every call with its outcome, grade, length and summary;
- hot leads, upcoming meetings, scheduled callbacks and your action items;
- the 7-day funnel and the full prospect list, with search and filters;
- click any call for its recording, summary, qualification and full transcript;
- a pause/resume button.

## See a demo first
`python demo/run_demo_call.py` runs one imaginary sales call through the real system on your laptop. It produces a screen recording of the live dashboard with the call audio, the transcript, the emails it sent, and screenshots, all in `demo/output/`. The voices in the demo are an offline speech engine; Vapi's real voices sound far more natural.

## Safety built in
- **Warm mode (default):** only consented leads are called. Cold mode stays locked until you have a TRAI 140-series number.
- **Hours:** 10:00–18:00 in the **lead's own time zone** (Gulf weekends are handled), with holidays skipped. Limits: 1 attempt a day, 2 a week, 3 in total.
- **Do-not-call is permanent:** re-imports, retries and AI summaries can't undo it. Every prospect email has an opt-out line.
- **`pause` / `resume`.** Auto-pause triggers after 5 failed calls in a row (for example, if the number gets flagged), with an alert email. You also get alerts if Vapi credit runs out or the calendar feed breaks.
- **Webhooks are HMAC-signed.** Duplicate deliveries are ignored, the same slot can't be booked twice, and emails are queued and retried, never lost or sent twice.
- **Privacy (DPDP Act):** `forget <number>` erases a person (the number stays blocked), and `purge` clears old transcripts.

## Setup
```bash
pip install -r requirements.txt
cp .env.example .env              # fill in the accounts from OWNER_CHECKLIST.md
python -m callagent setup-vapi    # creates the signing credential and assistant, routes the number, saves ids to .env
gunicorn -w 1 --threads 8 -b 0.0.0.0:8080 wsgi:app     # behind https at PUBLIC_BASE_URL; keep 1 worker
python -m callagent doctor --send-test-email          # repeat until no FAIL
```
Then do the role-play calls in `LIVE_TEST_CHECKLIST.md`. Edit `agent/services.md` so it lists what you sell. The prospect email wording lives in `agent/emails/`.

Schedule on the server (`crontab -e`, server clock in IST):
```
0 9-20 * * *     cd /path/knotic-call-agent && python3 -m callagent dial
30 18 * * 1-5    cd /path/knotic-call-agent && python3 -m callagent digest
0 19 * * 1-5     cd /path/knotic-call-agent && python3 -m callagent report reports/$(date +\%F).xlsx
0 3 1 * *        cd /path/knotic-call-agent && python3 -m callagent purge --days 180
```
Running `dial` every hour is safe: it calls only who is due, only within each lead's hours, and does nothing outside them. Callbacks booked for :30 are picked up at the next hourly run. Use `*/15` instead of `0` if you want them on the minute.

## Commands
| Command | What it does |
|---|---|
| `import leads.csv` | Add or refresh leads (our template or an Apollo export) |
| `dial [--dry-run] [--max N]` | Call eligible leads now |
| `status` · `stats [--days 7]` | Lead counts · funnel: answer rate, meetings, cost per meeting |
| `report file.xlsx [--days 7] [--date YYYY-MM-DD]` | Excel report (Summary, Calls, Meetings, Pipeline) for team updates |
| `digest [--date] [--force]` | Email the daily report |
| `meetings list` · `meetings cancel <number>` | Upcoming meetings · cancel, with notices sent |
| `requeue <number>` | Call a lead again (e.g. a callback with no agreed time) |
| `dnc add/remove/list` | Manage the do-not-call list |
| `pause [--reason]` · `resume` | Stop or restart all dialling |
| `forget <number>` · `purge [--days 180]` | Privacy erasure · clear old transcripts |
| `setup-vapi` · `setup-assistant [--print]` | Wire up Vapi · push prompt changes only |
| `doctor [--send-test-email]` | Check every setting and outside service |
| `export results.csv` · `flush-outbox` | CSV of leads and results · resend unsent emails |

## Lead statuses
`new` → `in_progress` → `done` (meeting, transfer, info, not interested, wrong person) · `retry` (no answer/busy/voicemail) · `callback` (called at the agreed time; 2 tries) · `review` (unclear, or a missed callback) · `dnc` · `exhausted` (3 tries, no conversation) · `error` (Vapi refused the number) · `inbound` (unknown caller who rang us)

## Files
`agent/system_prompt.md` call script · `agent/services.md` **edit: what you sell** · `agent/emails/*.txt` prospect emails · `agent/assistant.template.json` voice, tools and analysis · `callagent/` code · `tests/` automated tests · `demo/` local demo call · `TEST_REPORT.md` results · `OWNER_CHECKLIST.md` outside services · `LIVE_TEST_CHECKLIST.md` first live calls
