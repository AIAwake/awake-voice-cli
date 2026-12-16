"""Loopback client for desktop dictation and CLI selftest."""

from dataclasses import dataclass
from http import client as http
import hmac
import json
import re
import secrets
from urllib.parse import urlsplit

from ..gateway.tls import CHALLENGE_HEADER, PROOF_PATH, certificate_proof, client_context

LIVE = "/v1/awake/live"
MAX_RESPONSE = 1024 * 1024
BACKUP_TIMEOUT = 6.0
BACKUP_AUDIO_BYTES = 16_000  # Gateway limit, or 0.5 s of PCM16 at 16 kHz.
STATES = {"starting", "recording", "finishing", "final", "cancelled", "error"}
_CODES = {
    "setup", "setup_required", "setup_blocked", "consent_required", "not_ready",
    "no_speech", "busy", "engine_failure", "engine_error", "limits", "limit",
    "audio_limit", "take_limit", "cancelled", "unauthorized", "forbidden",
    "not_found", "unknown_take", "take_closed", "expired", "invalid_request",
    "backpressure", "request_timeout", "invalid_host", "origin_forbidden",
    "invalid_route", "invalid_body",
}


class GatewayError(Exception):
    def __init__(self, code, *, retry_on_backup=False):
        super().__init__(code)
        self.code = code
        self.retry_on_backup = retry_on_backup


def _failure(payload, status=200):
    code = payload.get("error") or payload.get("code") or payload.get("error_code")
    if isinstance(code, dict):
        code = code.get("code")
    if status == 409 and code is None:
        code = "busy"
    if not isinstance(code, str) or code not in _CODES:
        code = "gateway_error"
    eligible = code in {"engine_failure", "engine_error"}
    return GatewayError(code, retry_on_backup=eligible)


@dataclass(frozen=True)
class TakeState:
    state: str
    revision: int
    text: str


class GatewayClient:
    def __init__(self, url, token, *, timeout=3.5, host_port=None):
        try:
            dest = urlsplit(url)
            port = dest.port
        except ValueError:
            raise ValueError("gateway URL must be an explicit HTTP loopback URL") from None
        if (dest.scheme != "http" or dest.netloc != f"127.0.0.1:{port}"
                or not port or dest.path not in ("", "/") or dest.query or dest.fragment):
            raise ValueError("gateway URL must be an explicit HTTP loopback URL")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError("gateway token is missing or invalid")
        if host_port is None:
            host_port = port
        if type(host_port) is not int or not 1 <= host_port <= 65535:
            raise ValueError("gateway Host port must be between 1 and 65535")
        self.port = port
        self.timeout = timeout
        self._host = f"127.0.0.1:{host_port}"
        self._token = token
        self._context = client_context()

    def _request(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self._token}", "Host": self._host}
        if body is not None:
            headers["Content-Type"] = "application/octet-stream"
        conn = http.HTTPSConnection("127.0.0.1", self.port, timeout=self.timeout, context=self._context)
        try:
            conn.connect()
            channel = conn.sock
            challenge = secrets.token_hex(32)
            expected = certificate_proof(self._token, channel.getpeercert(binary_form=True), challenge, self._host)
            conn.request("GET", PROOF_PATH, headers={"Host": self._host, CHALLENGE_HEADER: challenge})
            proof_response = conn.getresponse()
            raw_proof = proof_response.read(128)
            try:
                proof = json.loads(raw_proof).get("proof")
            except (ValueError, AttributeError, UnicodeError):
                proof = None
            if (proof_response.status != 200 or proof_response.length != 0 or conn.sock is not channel
                    or not isinstance(proof, str) or not re.fullmatch(r"[a-f0-9]{64}", proof)
                    or not hmac.compare_digest(proof, expected)):
                raise GatewayError("unverified_gateway", retry_on_backup=True)
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            raw = response.read(MAX_RESPONSE + 1)
            if response.length and len(raw) <= MAX_RESPONSE:
                raise http.IncompleteRead(raw, response.length)
        except TimeoutError:
            # A timed-out POST may already have been accepted. The caller must not retry it.
            raise GatewayError("transport_timeout", retry_on_backup=True) from None
        except (OSError, http.HTTPException):
            raise GatewayError("transport", retry_on_backup=True) from None
        finally:
            conn.close()
        if len(raw) > MAX_RESPONSE:
            raise GatewayError("invalid_response")
        try:
            payload = json.loads(raw) if raw else {}
        except (ValueError, UnicodeError):
            payload = None
        if not 200 <= status < 300:
            raise _failure(payload if isinstance(payload, dict) else {}, status)
        if not isinstance(payload, dict):
            raise GatewayError("invalid_response")
        return payload

    @staticmethod
    def _take_path(take_id, action):
        if not isinstance(take_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", take_id):
            raise GatewayError("invalid_take_id")
        return f"{LIVE}/{take_id}/{action}"

    def health(self):
        return self._request("GET", "/health")

    def start(self):
        take_id = self._request("POST", f"{LIVE}/start").get("id")
        self._take_path(take_id, "state")
        return take_id

    def audio(self, take_id, pcm):
        self._request("POST", self._take_path(take_id, "audio"), pcm)

    def state(self, take_id):
        payload = self._request("GET", self._take_path(take_id, "state"))
        state = payload.get("state")
        revision = payload.get("revision")
        text = payload.get("text")
        if not isinstance(state, str) or state not in STATES:
            raise GatewayError("invalid_response")
        if state == "error":
            raise _failure(payload)
        if type(revision) is not int or revision < 0 or not isinstance(text, str):
            raise GatewayError("invalid_response")
        return TakeState(state, revision, text)

    def stop(self, take_id):
        self._request("POST", self._take_path(take_id, "stop"))

    def cancel(self, take_id):
        self._request("POST", self._take_path(take_id, "cancel"))
