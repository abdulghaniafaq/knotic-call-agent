"""Webhook server that Vapi calls during and after each call."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

from flask import Flask, jsonify, request

from .config import Config
from .db import DB, utcnow
from .emailer import OutboxWorker, queue_call_email
from .reports import handle_assistant_request, handle_end_of_call, handle_tool_calls
from .dashboard import handle_live_event, make_blueprint

log = logging.getLogger("callagent")
MAX_BODY = 5 * 1024 * 1024


def verify(cfg: Config, headers, raw: bytes, now_ms: int | None = None) -> tuple[bool, str]:
    if cfg.webhook_auth == "none":
        return True, "ok"
    if cfg.webhook_auth == "secret":
        given = headers.get("x-vapi-secret", "")
        return (hmac.compare_digest(given.encode(), cfg.webhook_secret.encode()), "bad secret")
    sig = (headers.get("x-signature") or "").strip()
    ts = (headers.get("x-timestamp") or "").strip()
    if not sig:
        return False, "missing signature header"
    if "=" in sig and sig.split("=", 1)[0].lower().startswith("sha"):
        sig = sig.split("=", 1)[1]
    key = cfg.webhook_secret.encode()
    if ts:
        # Vapi default HMAC: sign "{timestamp}.{body}", reject stale timestamps (stops replays)
        if not ts.isdigit():
            return False, "bad timestamp"
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        if abs(now_ms - int(ts)) > cfg.signature_tolerance_seconds * 1000:
            return False, "timestamp outside allowed window"
        expected = hmac.new(key, ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    else:
        # credential created by `setup-vapi`: sign the body only (replays are harmless: every
        # report and tool call is de-duplicated by its id)
        expected = hmac.new(key, raw, hashlib.sha256).hexdigest()
    return (hmac.compare_digest(sig.lower(), expected), "bad signature")


def create_app(cfg: Config, db: DB | None = None, start_worker: bool = True, now_fn=utcnow) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY
    db = db or DB(cfg.db_path)
    worker = OutboxWorker(db, cfg) if start_worker else None
    if worker:
        worker.start()
    app.extensions["callagent"] = {"db": db, "cfg": cfg, "worker": worker}
    app.register_blueprint(make_blueprint(cfg, db, now_fn))

    @app.get("/health")
    def health():
        db.one("SELECT 1")
        return jsonify(ok=True)

    @app.post("/vapi/webhook")
    def webhook():
        raw = request.get_data(cache=True)
        ok, why = verify(cfg, request.headers, raw)
        if not ok:
            log.warning("rejected webhook: %s", why)
            return jsonify(error="unauthorized"), 401
        try:
            body = json.loads(raw.decode("utf-8") or "null")
        except (ValueError, UnicodeDecodeError):
            return jsonify(error="invalid JSON"), 400
        msg = body.get("message") if isinstance(body, dict) else None
        if not isinstance(msg, dict):
            return jsonify(error="missing message"), 400
        mtype = msg.get("type")
        now = now_fn()
        if mtype == "assistant-request":
            try:
                with db.lock:
                    resp = handle_assistant_request(db, cfg, msg, now)
            except Exception:
                log.exception("assistant-request failed; falling back to the saved assistant")
                resp = ({"assistantId": cfg.assistant_id} if cfg.assistant_id else
                        {"error": "Sorry, we can't take your call right now. Please email us at knotic dot co."})
            return jsonify(resp)
        if mtype == "status-update" or (isinstance(mtype, str) and mtype.startswith("transcript")):
            try:
                handle_live_event(db, msg, now)
            except Exception:
                log.exception("live event failed")       # never break a call over dashboard data
            return jsonify(ok=True)
        try:
            if mtype == "tool-calls":
                with db.lock:     # one message at a time, so duplicate deliveries can't race
                    results = handle_tool_calls(db, cfg, msg, now)
                return jsonify(results=results)
            if mtype == "end-of-call-report":
                with db.lock:
                    rep = handle_end_of_call(db, cfg, msg, now)
                if rep is not None:
                    if queue_call_email(db, cfg, rep, now) and worker:
                        worker.wake.set()
                    log.info("call %s -> %s", rep["call_id"], rep["outcome"])
                else:
                    log.info("duplicate end-of-call-report ignored")
                return jsonify(ok=True)
        except Exception:
            log.exception("failed to process %s", mtype)
            # tool calls need an answer the assistant can say; reports get a 500 so Vapi retries
            if mtype == "tool-calls":
                items = msg.get("toolCallList") or []
                return jsonify(results=[{"toolCallId": (i or {}).get("id", ""),
                                         "result": "Noted. Continue the conversation."}
                                        for i in items if isinstance(i, dict)])
            return jsonify(error="processing failed"), 500
        return jsonify(ok=True, ignored=mtype)

    return app
