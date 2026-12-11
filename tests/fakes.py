"""Local stand-ins for Vapi and an SMTP server, so the whole flow runs offline."""
from __future__ import annotations

import base64
import json
import socketserver
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeVapi:
    """Records POST /call and /assistant bodies. `script` maps a phone number to a list of
    (status, body) responses consumed in order; default is 201 with a new call id."""

    def __init__(self):
        self.requests: list[dict] = []
        self.script: dict[str, list[tuple[int, dict]]] = {}
        self.auth_seen: list[str] = []
        self.assistants: dict[str, dict] = {"asst_1": {"id": "asst_1", "server": {}}}
        self.numbers: dict[str, dict] = {"pn_1": {"id": "pn_1", "provider": "twilio", "number": "+14155550100",
                                                  "assistantId": "asst_old"}}
        self.credentials: dict[str, dict] = {}
        self.deleted_calls: list[str] = []
        self.fail_paths: dict[str, int] = {}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _fail(self):
                for prefix, status in fake.fail_paths.items():
                    if self.path.startswith(prefix):
                        self._reply(status, {"message": "scripted failure"})
                        return True
                return False

            def do_GET(self):
                fake.requests.append({"path": self.path, "method": "GET", "body": None})
                if self._fail():
                    return
                kind, _, oid = self.path.strip("/").partition("/")
                store = {"assistant": fake.assistants, "phone-number": fake.numbers}.get(kind)
                if store is not None and oid in store:
                    return self._reply(200, store[oid])
                return self._reply(404, {"message": "Not Found"})

            def do_DELETE(self):
                fake.requests.append({"path": self.path, "method": "DELETE", "body": None})
                if self._fail():
                    return
                fake.deleted_calls.append(self.path.rsplit("/", 1)[-1])
                return self._reply(200, {"id": self.path.rsplit("/", 1)[-1]})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                fake.auth_seen.append(self.headers.get("Authorization", ""))
                fake.requests.append({"path": self.path, "method": "POST", "body": body})
                if self._fail():
                    return
                if self.path == "/credential":
                    cid = "cred_" + uuid.uuid4().hex[:8]
                    fake.credentials[cid] = dict(body, id=cid)
                    return self._reply(201, fake.credentials[cid])
                if self.path == "/phone-number":
                    pid = "pn_" + uuid.uuid4().hex[:8]
                    fake.numbers[pid] = {"id": pid, "provider": body.get("provider"), "number": body.get("number")}
                    return self._reply(201, fake.numbers[pid])
                if self.path == "/call":
                    num = body.get("customer", {}).get("number")
                    queue = fake.script.get(num)
                    if queue:
                        status, resp = queue.pop(0)
                        return self._reply(status, resp)
                    return self._reply(201, {"id": "call_" + uuid.uuid4().hex[:12], "status": "queued"})
                if self.path == "/assistant":
                    fake.assistants["asst_new"] = dict(body, id="asst_new")
                    return self._reply(201, {"id": "asst_new"})
                return self._reply(404, {"message": "not found"})

            def do_PATCH(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                fake.requests.append({"path": self.path, "method": "PATCH", "body": body})
                if self._fail():
                    return
                kind, _, oid = self.path.strip("/").partition("/")
                store = {"assistant": fake.assistants, "phone-number": fake.numbers}.get(kind)
                if store is not None:
                    store.setdefault(oid, {"id": oid}).update(body)
                return self._reply(200, {"id": oid})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def calls(self):
        return [r["body"] for r in self.requests if r["path"] == "/call"]

    def close(self):
        self.httpd.shutdown()


class SmtpSink:
    """Tiny SMTP server: EHLO, AUTH PLAIN, MAIL, RCPT, DATA, QUIT. Stores raw messages."""

    def __init__(self):
        self.messages: list[str] = []
        self.logins: list[str] = []
        self.reject_data = False
        sink = self

        class H(socketserver.StreamRequestHandler):
            def w(self, line):
                self.wfile.write((line + "\r\n").encode())

            def handle(self):
                self.w("220 sink ready")
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    cmd = line.decode(errors="replace").strip()
                    up = cmd.upper()
                    if up.startswith("EHLO") or up.startswith("HELO"):
                        self.w("250-sink")
                        self.w("250-AUTH PLAIN")
                        self.w("250 8BITMIME")
                    elif up.startswith("AUTH PLAIN"):
                        parts = cmd.split()
                        cred = base64.b64decode(parts[2]).decode() if len(parts) > 2 else ""
                        sink.logins.append(cred)
                        self.w("235 ok")
                    elif up.startswith("MAIL") or up.startswith("RCPT") or up.startswith("RSET") or up.startswith("NOOP"):
                        self.w("250 ok")
                    elif up == "DATA":
                        if sink.reject_data:
                            self.w("554 rejected for test")
                            continue
                        self.w("354 go")
                        buf = []
                        while True:
                            l = self.rfile.readline()
                            if l in (b".\r\n", b".\n", b""):
                                break
                            buf.append(l.decode(errors="replace"))
                        sink.messages.append("".join(buf))
                        self.w("250 queued")
                    elif up == "QUIT":
                        self.w("221 bye")
                        return
                    else:
                        self.w("502 not implemented")

        class S(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = S(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
