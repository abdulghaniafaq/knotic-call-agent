"""One command that wires Vapi up end to end, safe to run again:
1. webhook signing credential (HMAC)    -> VAPI_WEBHOOK_CREDENTIAL_ID
2. phone number (imports a Twilio number if asked) -> VAPI_PHONE_NUMBER_ID
3. the assistant (create or update)    -> VAPI_ASSISTANT_ID
4. the phone number: inbound calls go to our server (assistant-request), signed with the credential
Each new id is written back into .env so nothing has to be copied by hand.
"""
from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

from .assistant import build_assistant
from .config import ROOT, Config
from .vapi_client import VapiClient, VapiError


def set_env_values(path: Path, values: dict) -> None:
    """Update or add KEY=VALUE lines in .env, keeping everything else (comments, order) intact."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    done = set()
    out = []
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=", line)
        if m and m.group(1) in values:
            k = m.group(1)
            comment = ""
            if " #" in line.split("=", 1)[1]:
                comment = "  #" + line.split("=", 1)[1].split(" #", 1)[1]
            out.append(f"{k}={values[k]}{comment}")
            done.add(k)
        else:
            out.append(line)
    for k, v in values.items():
        if k not in done:
            out.append(f"{k}={v}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)       # secrets inside
    except OSError:
        pass


def run_setup(cfg: Config, client: VapiClient, env_path: Path = ROOT / ".env", twilio: dict | None = None,
              log=print) -> dict:
    written = {}

    def save(key, value):
        # saved immediately, so a failure in a later step never loses what Vapi already created
        written[key] = value
        set_env_values(env_path, {key: value})

    # 1. signing secret + credential
    if not cfg.webhook_secret:
        cfg.webhook_secret = secrets.token_urlsafe(32)
        save("WEBHOOK_SECRET", cfg.webhook_secret)
        log("Generated a new webhook secret.")
    if not cfg.credential_id:
        cred = client.create_hmac_credential(cfg.webhook_secret)
        cfg.credential_id = cred["id"]
        save("VAPI_WEBHOOK_CREDENTIAL_ID", cred["id"])
        log(f"Created webhook signing credential {cred['id']}.")
    else:
        log(f"Using webhook signing credential {cfg.credential_id}.")
    cfg.webhook_auth = "hmac"

    # 2. phone number
    if not cfg.phone_number_id:
        if not twilio or not all(twilio.get(k) for k in ("number", "sid", "token")):
            raise RuntimeError("No VAPI_PHONE_NUMBER_ID. Either import a number in the Vapi dashboard and put its id "
                               "in .env, or set TWILIO_NUMBER, TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN.")
        num = client.import_twilio_number(twilio["number"], twilio["sid"], twilio["token"])
        cfg.phone_number_id = num["id"]
        save("VAPI_PHONE_NUMBER_ID", num["id"])
        log(f"Imported Twilio number {twilio['number']} into Vapi ({num['id']}).")
    else:
        num = client.get_phone_number(cfg.phone_number_id)
        log(f"Using phone number {num.get('number', cfg.phone_number_id)}.")

    # 3. assistant
    assistant = build_assistant(cfg)
    if cfg.assistant_id:
        client.update_assistant(cfg.assistant_id, assistant)
        log(f"Updated assistant {cfg.assistant_id}.")
    else:
        res = client.create_assistant(assistant)
        cfg.assistant_id = res["id"]
        save("VAPI_ASSISTANT_ID", res["id"])
        log(f"Created assistant {res['id']}.")

    # 4. inbound routing + signing on the number
    server = {"url": cfg.webhook_url, "credentialId": cfg.credential_id, "timeoutSeconds": 20}
    if cfg.inbound_enabled:
        client.update_phone_number(cfg.phone_number_id, {"assistantId": None, "server": server})
        log("Phone number: incoming calls now go to the agent (it recognises callers).")
    else:
        client.update_phone_number(cfg.phone_number_id, {"assistantId": cfg.assistant_id, "server": server})
        log("Phone number: incoming calls answered by the saved assistant.")

    if written:
        log(f"Saved {', '.join(sorted(written))} to {env_path.name}.")
    return written
