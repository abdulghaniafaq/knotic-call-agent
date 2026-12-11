"""The first ten seconds of a call.

People hang up on calls that sound like a script. So the opening:
1. starts with THEIR world: one sentence about a problem their role and industry recognises (no invented numbers),
2. then says who is calling, that it's an AI, and that the call is recorded (required, and said within seconds),
3. turns "AI" into the hook: this call is itself an example of what KNOTiC builds,
4. asks for thirty seconds, not for a meeting.

Edit the lines below freely; keep each hook under ~20 words (the whole opening ~15 seconds) and never put a statistic in one unless it is true.
"""
from __future__ import annotations

import re

REAL_ESTATE_WORDS = re.compile(
    r"real ?estate|realt|propert|builder|developer|homes|housing|infra|constructions?|estates?|brokerage|realtor",
    re.IGNORECASE)

ROLE_PATTERNS = [
    ("sales", re.compile(r"sales|business development|\bbd\b|revenue|marketing|growth|leasing|pre-?sales|crm", re.I)),
    ("ops", re.compile(r"\bcoo\b|operat|process|admin|customer (service|experience)|\bcx\b|back ?office|finance", re.I)),
    ("ceo", re.compile(r"\bceo\b|founder|owner|\bmd\b|managing director|director|president|partner|chairman|principal", re.I)),
]

HOOKS = {
    ("real_estate", "ceo"): "late-night portal enquiries usually go to whoever calls back first. "
                            "I had an idea for {company}.",
    ("real_estate", "sales"): "portal leads that wait till morning are already talking to someone else. "
                              "I had an idea for {company}.",
    ("real_estate", "ops"): "most of the follow-ups and site-visit scheduling at {company} could run on their own. "
                            "I had an idea.",
    ("real_estate", "other"): "I had a quick idea for answering every property enquiry at {company} within a minute, "
                              "even after hours.",
    ("general", "ceo"): "good leads usually slip away simply because nobody followed up in time. "
                        "I had an idea for {company}.",
    ("general", "sales"): "an enquiry that waits a few hours usually goes cold. I had an idea for {company}.",
    ("general", "ops"): "a lot of the reports and data entry at {company} could run on their own. I had an idea.",
    ("general", "other"): "I had a quick idea for following up with every lead at {company} automatically.",
}


LEGAL_SUFFIX = re.compile(
    r"[\s,]+(pvt\.?|private|ltd\.?|limited|llp|llc|l\.l\.c\.?|inc\.?|corp\.?|co\.?|fz-?llc|fze|fzco|dmcc|plc|"
    r"gmbh|w\.?l\.?l\.?|est\.?|establishment)\b\.?", re.IGNORECASE)


def spoken_company(name: str) -> str:
    """'Acme Realty Pvt. Ltd.' -> 'Acme Realty' (how a person would say it on the phone)."""
    n = (name or "").strip()
    prev = None
    while prev != n:
        prev = n
        n = LEGAL_SUFFIX.sub("", n).strip(" ,.-")
    return n or (name or "").strip()


def industry_of(lead) -> str:
    text = " ".join(str(lead[k] or "") for k in ("industry", "company", "notes") if k in lead.keys())
    return "real_estate" if REAL_ESTATE_WORDS.search(text) else "general"


def role_of(title: str) -> str:
    for name, pat in ROLE_PATTERNS:
        if pat.search(title or ""):
            return name
    return "other"


def _first(lead) -> str:
    return (lead["first_name"] or "").strip()


def opening_line(lead, mode: str, agent_name: str = "Aria", organizer: str = "Abdul Ghani") -> str:
    first = _first(lead)
    company = spoken_company(lead["company"] or "") or "your team"
    hi = f"Hi {first}, " if first else "Hi there, "
    if mode == "callback":
        return (f"{hi}it's {agent_name} from KNOTiC Labs, calling back as you asked. Quick reminder that I'm an AI "
                f"assistant and this call is recorded. Is now still a good time?")
    hook = HOOKS[(industry_of(lead), role_of(lead["title"] or ""))].format(company=company)
    org_first = organizer.split()[0] if organizer.strip() else "the founder"
    # "which is kind of the point": the hook is about automation, so being an AI becomes the proof, not the problem
    rec = "You'd said a quick call was okay, and it's recorded." if mode == "warm" else "This call's recorded."
    return (f"{hi}{hook} I'm {agent_name}, {org_first}'s AI assistant at KNOTiC Labs, which is kind of the point. "
            f"{rec} Can I have thirty seconds?")
