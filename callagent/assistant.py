"""Build the Vapi assistant definition and the per-call variables."""
from __future__ import annotations

import json
import re
from datetime import datetime, time
from pathlib import Path

from .config import COUNTRY_LABEL, ROOT, Config, country_code

AGENT_DIR = ROOT / "agent"
PER_CALL_VARS = ["greeting_name", "contact_name", "title_phrase", "company", "call_context", "now_local",
                 "lead_timezone", "transfer_available", "opening_line"]


def _build_vars(cfg: Config) -> dict:
    return {
        "agent_name": cfg.agent_name,
        "organizer_name": cfg.organizer_name,
        "organizer_first": cfg.organizer_name.split()[0] if cfg.organizer_name.strip() else "the founder",
        "meeting_minutes": str(cfg.meeting_minutes),
        "llm_model": cfg.llm_model,
        "voice_provider": cfg.voice_provider,
        "voice_id": cfg.voice_id,
        "transcriber_language": cfg.transcriber_language,
        "webhook_url": cfg.webhook_url,
        "transfer_number": cfg.transfer_number,
    }


def build_assistant(cfg: Config, agent_dir: Path = AGENT_DIR, first_message: str | None = None) -> dict:
    """first_message: 'warm' | 'cold' | 'inbound_known' | 'inbound_unknown' (default: the dialling MODE)."""
    template = json.loads((agent_dir / "assistant.template.json").read_text(encoding="utf-8"))
    prompt = (agent_dir / "system_prompt.md").read_text(encoding="utf-8")
    services = (agent_dir / "services.md").read_text(encoding="utf-8").strip()
    prompt = prompt.replace("[[services]]", services)
    build_vars = _build_vars(cfg)
    template["firstMessage"] = template["firstMessage"][first_message or cfg.mode]
    transfer_tool = template["model"].pop("tools_transfer", None)
    if cfg.transfer_number and transfer_tool:
        template["model"]["tools"].insert(-1, transfer_tool)

    def fill(obj):
        if isinstance(obj, dict):
            return {k: fill(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [fill(v) for v in obj]
        if isinstance(obj, str):
            if obj == "[[system_prompt]]":
                return fill(prompt)
            for k, v in build_vars.items():
                obj = obj.replace(f"[[{k}]]", v)
            return obj
        return obj

    assistant = fill(template)
    if cfg.credential_id:
        assistant["server"]["credentialId"] = cfg.credential_id
    leftover = re.findall(r"\[\[[a-z_]+\]\]", json.dumps(assistant))
    if leftover:
        raise ValueError(f"Unfilled placeholders in assistant: {sorted(set(leftover))}")
    return assistant


def substitute(obj, variables: dict):
    """Replace {{name}} placeholders ourselves (used for transient assistants on inbound calls)."""
    if isinstance(obj, dict):
        return {k: substitute(v, variables) for k, v in obj.items()}
    if isinstance(obj, list):
        return [substitute(v, variables) for v in obj]
    if isinstance(obj, str):
        return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: str(variables.get(m.group(1), m.group(0))), obj)
    return obj


def transfer_open(cfg: Config, now: datetime) -> bool:
    if not cfg.transfer_number:
        return False
    local = now.astimezone(cfg.tz)
    if local.weekday() not in cfg.transfer_days or local.date() in cfg.holidays:
        return False
    return cfg.transfer_start <= local.time().replace(second=0, microsecond=0) < cfg.transfer_end


def call_variables(lead, mode: str, cfg: Config | None = None, now: datetime | None = None) -> dict:
    first = (lead["first_name"] or "").strip()
    last = (lead["last_name"] or "").strip()
    full = f"{first} {last}".strip()
    from .openings import spoken_company
    company = spoken_company(lead["company"] or "") or "your company"
    title = (lead["title"] or "").strip()
    notes = (lead["notes"] or "").strip()
    if mode == "warm":
        context = "They agreed to receive a call from KNOTiC Labs"
        if lead["consent_source"]:
            context += f" ({lead['consent_source']})"
        context += "."
    elif mode == "callback":
        context = "They asked us to call them back at this time. Thank them for making time and pick up from there."
    elif mode == "inbound":
        context = "They are calling us back, probably after a missed call or email from KNOTiC Labs."
    else:
        context = "This is a first introduction; they have not spoken with KNOTiC before."
    if notes:
        context += f" Notes: {notes}"
    v = {
        "greeting_name": first or "there",
        "contact_name": full or "the person who answers",
        "title_phrase": title if title else "role not known",
        "company": company,
        "call_context": context,
        "now_local": "",
        "lead_timezone": "",
        "transfer_available": "no",
        "opening_line": "",
    }
    if mode in ("warm", "cold", "callback"):
        from .openings import opening_line
        agent = cfg.agent_name if cfg is not None else "Aria"
        org = cfg.organizer_name if cfg is not None else "Abdul Ghani"
        v["opening_line"] = opening_line(lead, mode, agent, org)
    if cfg is not None and now is not None:
        tz = cfg.tz_for(lead["phone"])
        loc = now.astimezone(tz)
        v["now_local"] = loc.strftime("%A, %d %B %Y, %I:%M %p")
        cc = country_code(lead["phone"])
        v["lead_timezone"] = f"{tz.key} ({COUNTRY_LABEL.get(cc, 'local')} time)"
        v["transfer_available"] = "yes" if transfer_open(cfg, now) else "no"
    return v
