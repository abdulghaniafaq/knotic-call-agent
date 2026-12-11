"""Lead score (0-100) and grade (A-D) from what was learned on the call. Simple and explainable."""
from __future__ import annotations


def score_call(outcome: str, interest: str, decision_maker: str, timeline: str, budget: str,
               pain_points: str) -> tuple[int, str, list[str]]:
    if outcome == "do_not_call":
        return 0, "D", ["asked not to be called"]
    pts, why = 0, []
    add = lambda n, reason: (why.append(f"+{n} {reason}"), n)[1]
    interest_pts = {"hot": 35, "warm": 20, "cold": 5}.get(interest)
    if interest_pts:
        pts += add(interest_pts, f"{interest} interest")
    if decision_maker == "yes":
        pts += add(20, "decision maker")
    elif decision_maker == "unknown" or not decision_maker:
        pts += 5
    tl = (timeline or "").lower()
    if tl in ("now", "1-3 months"):
        pts += add(20, f"timeline {tl}")
    elif tl == "3-6 months":
        pts += add(10, "timeline 3-6 months")
    elif tl == "later":
        pts += 3
    b = (budget or "").lower()
    if b == "has budget":
        pts += add(10, "has budget")
    elif b == "exploring":
        pts += 4
    if (pain_points or "").strip():
        pts += add(10, "clear pain points")
    bonus = {"meeting_booked": 15, "transferred": 15, "interested_send_info": 5, "callback_requested": 5}.get(outcome, 0)
    if bonus:
        pts += add(bonus, outcome.replace("_", " "))
    if outcome in ("not_interested", "not_right_person"):
        pts = min(pts, 20)
    pts = max(0, min(100, pts))
    grade = "A" if pts >= 70 else "B" if pts >= 45 else "C" if pts >= 20 else "D"
    return pts, grade, why
