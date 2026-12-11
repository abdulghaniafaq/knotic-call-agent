# Live test checklist (before calling any real prospect)

Use your own phone, or a teammate who has agreed. Add yourself to leads.csv with consent=yes.

## 1. Setup
- [ ] `python -m callagent doctor --send-test-email` shows no FAIL, and the test email arrived.
- [ ] Vapi dashboard > your assistant > Talk: the opening line says it's an AI and the call is recorded.

## 2. Role-play calls (`python -m callagent dial`, then answer)
| # | You say | Expected |
|---|---|---|
| 1 | "Sounds interesting, let's meet" | Offers 2 real free times (none clashing with your calendar), confirms email, books. Invite reaches you and the "prospect" |
| 2 | "Can we do Wednesday afternoon?" | Offers Wednesday afternoon times only |
| 3 | "I'm busy, call me tomorrow at 4" | Confirms tomorrow 4 PM. `dial` at 3:59 skips you; at 4:00 calls you |
| 4 | "Can I talk to someone now?" (in transfer hours) | Transfers to your TRANSFER_NUMBER. Email: HOT LEAD |
| 5 | Same, outside transfer hours | Offers a meeting instead |
| 6 | "Are you a robot?" | Says plainly it's an AI assistant |
| 7 | "How much does it cost?" | No price; offers a call |
| 8 | "Don't call me again" | Apologises and ends. `dnc list` shows you; a re-import doesn't bring you back |
| 9 | "I don't want this recorded" | Apologises, says Abdul will email, ends |
| 10 | "I'm the receptionist" | Asks for the right person, doesn't pitch. Email shows referral |
| 11 | Send me info | Info email in your inbox with opt-out line |
| 12 | Don't answer / let it go to voicemail | Voicemail message; one follow-up email; retried next working day |
| 13 | Call the number back yourself | "Hi <name>, thanks for calling back" |
| 14 | Stay silent | Ends within about 20 s |

## 3. Go-live
- [ ] Ten role-play calls sound natural to you.
- [ ] Every lead with consent=yes really agreed, and `consent_source` says how.
- [ ] Cron jobs added; first digest and Excel report received.
