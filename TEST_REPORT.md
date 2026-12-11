# KNOTiC AI Sales Call Agent v2: Test Report

Date: 8 Dec 2026 · Result: **362 of 362 tests passed** (v3: added the dashboard, live transcript and new openings). The randomised 4-week simulation also passed on 12 different random seeds.

Run the tests yourself with `python -m pytest tests/ -q`.

| Stage | Files | Tests |
|---|---|---|
| Regression (all v1 tests, updated where behaviour changed on purpose) | test_units, test_flow, test_e2e, test_uat | 129 |
| Dev testing, new features | test_v2_dev | 71 |
| Outside-service wiring, doctor, privacy | test_v2_thirdparty | 14 |
| End-to-end + UAT (CLI in a separate process, live HTTP server, fake Vapi, mail server and calendar feed; 4-week random simulation × 5 seeds) | test_v2_e2e_uat | 7 |
| Opening lines: every role × industry × mode × missing-data combination (short, AI disclosed within 30 words, no invented numbers) | test_openings | 135 |
| Dashboard: login, live transcript stream, summaries, prospects, call detail, pause/resume, injection safety, real Chrome render | test_dashboard | 7 |

## Bugs found and fixed during testing
1. **`.env` comments read as values (present since v1).** `VAPI_API_KEY=   # private key` made the key the text "# private key". Fixed and tested.
2. **`setup-vapi` partial failure.** If a later step failed, the webhook credential already created at Vapi lost its secret. Each id is now saved the moment it's created.
3. **The services file's "edit this list" note** would have been read out on calls and pasted into prospect emails. Removed.
4. **A meeting claimed but never booked.** The AI's summary saying "meeting booked" without a real booking is no longer trusted; the call goes to Needs review.
5. **Inbound and dashboard test calls counted as dial attempts**, which would have used up a lead's limits. They're now counted separately.
6. **Duplicate report deliveries racing each other**, and two prospects booking the same slot at the same instant: both now handled safely (10 parallel bookings, exactly one wins).

## What the 4-week random simulation checks on every call
120 leads (India and UAE). The dialler runs every 30 minutes, 08:00–22:00, for 28 days. Outcomes are random and realistic, about 15% of webhooks arrive twice, 3% of reports are lost, and leads also call in. After the run, every one of these rules must hold:
- Every call started 10:00–17:55 in the lead's own time zone, on their working day, and not on a holiday.
- No number was called after it opted out.
- No lead got more than 1 ordinary attempt a day, 2 in any 7 days, or 3 in total.
- No one was called without consent unless they asked for a callback.
- Every meeting is inside meeting hours and never overlaps another meeting or your calendar's busy time (with a 10-minute buffer).
- One report email per call, and no prospect email to anyone after they opted out.
- Every queued email sends.

## Feature tests (highlights)
- **Calendar feed:** time zones (including Windows names and floating times), all-day and free events, cancelled events, durations, repeating events with exclusions and an end date or count, moved single occurrences, folded lines, broken lines, the 5-minute cache, keeping the last good copy on failure, and rejecting a login page served instead of a calendar.
- **Booking:** no sooner than 3 hours ahead, 10-minute buffer, weekends, holidays, booking horizon, morning/afternoon preference, the lead's local time shown, reschedule (sends a cancel and a new invite), do-not-call cancels the meeting, invite format checked against the calendar standard with line folding, Cc to you, `method=REQUEST` attachment.
- **Callbacks:** past, too soon, weekend, before or after hours (a better time is suggested), more than 30 days ahead, UAE local time, never called early, missed callback moved to the next day, second miss → review.
- **Incoming calls:** known caller greeted by name, unknown caller added and name and company learned, missed incoming call emailed to you, a caller on do-not-call is helped but not pitched to, fallback if the setup fails, under 0.5 s per answer (Vapi's limit is 7.5 s).
- **Transfer:** only within your hours, report marked HOT LEAD, a transfer to someone who never spoke counts as a failed call.
- **Scoring:** grade boundaries, a cap for not interested, 0 for do-not-call, the score shown in the email and saved on the lead.
- **Safety:**
  - pause and resume, including a pause in the middle of a run;
  - auto-pause after 5 failures in a row, but not when failures are mixed with normal calls;
  - one alert per hour;
  - an alert when Vapi credit runs out.
- **Excel:** formula injection from what callers said is neutralised, control characters stripped, dates shown in IST.
- **Outside services:** `setup-vapi` works from scratch (including importing a Twilio number), running it again changes nothing, and a partial failure keeps what was created. `doctor` catches each misconfiguration: wrong API key, assistant or number not routed, a +91 number on Twilio, unsigned webhooks, a wrong Gmail password, an unreadable calendar feed, cold mode without a 140 number, non-India calling switched on, and dialling paused.
- **Privacy:** `forget` erases the person's leads, calls, tool data and emails, deletes the calls at Vapi, keeps the number blocked, and touches no one else. `purge` keeps outcomes and statistics.

## Can't be tested without real accounts
The tests use fakes that follow Vapi's documented API. Three things can only be confirmed with your live accounts. `doctor` and `LIVE_TEST_CHECKLIST.md` cover each one:
1. Vapi accepting every assistant field. `setup-vapi` prints Vapi's exact error if one is refused.
2. Real call audio quality and conversation flow.
3. Carrier delivery to Indian phones from your international number.
