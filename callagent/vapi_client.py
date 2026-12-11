"""Small Vapi REST client."""
from __future__ import annotations

import requests


class VapiError(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(f"Vapi error {status}: {message}")
        self.status = status
        self.message = message

    @property
    def fatal(self) -> bool:
        """Errors that will fail for every lead (bad key, bad assistant, no credit)."""
        return self.status in (401, 402, 403)

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status == 429 or self.status >= 500


class VapiClient:
    def __init__(self, api_key: str, base_url: str = "https://api.vapi.ai", timeout: float = 20.0,
                 session: requests.Session | None = None):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    def _req(self, method: str, path: str, json_body: dict | None = None) -> dict:
        try:
            r = self.s.request(method, self.base + path, json=json_body, timeout=self.timeout)
        except requests.RequestException as e:
            raise VapiError(None, f"network error: {e.__class__.__name__}: {e}") from e
        if r.status_code >= 400:
            try:
                body = r.json()
                msg = body.get("message") or body.get("error") or str(body)
                if isinstance(msg, list):
                    msg = "; ".join(map(str, msg))
            except ValueError:
                msg = r.text[:300]
            raise VapiError(r.status_code, str(msg))
        try:
            return r.json()
        except ValueError as e:
            raise VapiError(r.status_code, "response was not JSON") from e

    def create_call(self, assistant_id: str, phone_number_id: str, number: str, name: str,
                    variables: dict) -> dict:
        body = {
            "assistantId": assistant_id,
            "phoneNumberId": phone_number_id,
            "customer": {"number": number},
            "assistantOverrides": {"variableValues": variables},
        }
        if name:
            body["customer"]["name"] = name[:40]
        data = self._req("POST", "/call", body)
        if not data.get("id"):
            raise VapiError(200, "call created but no id returned")
        return data

    def get_assistant(self, assistant_id: str) -> dict:
        return self._req("GET", f"/assistant/{assistant_id}")

    def get_phone_number(self, phone_number_id: str) -> dict:
        return self._req("GET", f"/phone-number/{phone_number_id}")

    def update_phone_number(self, phone_number_id: str, body: dict) -> dict:
        return self._req("PATCH", f"/phone-number/{phone_number_id}", body)

    def import_twilio_number(self, number: str, account_sid: str, auth_token: str, name: str = "KNOTiC outbound") -> dict:
        return self._req("POST", "/phone-number", {"provider": "twilio", "number": number,
                                                   "twilioAccountSid": account_sid, "twilioAuthToken": auth_token,
                                                   "name": name[:40]})

    def create_hmac_credential(self, secret: str, name: str = "knotic-call-agent webhook") -> dict:
        return self._req("POST", "/credential", {
            "provider": "custom-credential", "name": name[:40],
            "authenticationPlan": {"type": "hmac", "secretKey": secret, "algorithm": "sha256",
                                   "signatureHeader": "x-signature", "signatureEncoding": "hex",
                                   "includeTimestamp": False, "payloadFormat": "{body}"}})

    def delete_call(self, call_id: str) -> dict:
        return self._req("DELETE", f"/call/{call_id}")

    def create_assistant(self, body: dict) -> dict:
        return self._req("POST", "/assistant", body)

    def update_assistant(self, assistant_id: str, body: dict) -> dict:
        return self._req("PATCH", f"/assistant/{assistant_id}", body)
