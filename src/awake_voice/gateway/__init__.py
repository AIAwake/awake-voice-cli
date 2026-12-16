"""Foreground, authenticated loopback gateway for Awake Voice."""

import hmac
import json
import re
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from .engine import Config, Engine, Rejected
from .feed import MAX_BLOCK
from .tls import CHALLENGE_HEADER, PROOF_PATH, certificate_proof, server_credentials

__all__ = ["Config", "serve"]

PREFIX = "/v1/awake/live"
TAKE_ROUTE = re.compile(PREFIX + r"/([A-Za-z0-9_-]{24})/(audio|state|stop|cancel)")
REQUEST_TIMEOUT = 3


class GatewayServer(socketserver.ThreadingMixIn, HTTPServer):
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def __init__(self, config, spawn, screen_factory):
        if not config.token or any(not 33 <= ord(char) <= 126 for char in config.token):
            raise ValueError("a nonempty printable ASCII installation token is required")
        self.token = config.token
        self.authorization = ("Bearer " + config.token).encode("ascii")
        self.engine = None
        self.workers = threading.BoundedSemaphore(16)
        super().__init__(("127.0.0.1", config.port), Handler)
        self.expected_host = f"127.0.0.1:{self.server_port}"
        self.timeout = 0.1
        try:
            self.tls_context, self.certificate = server_credentials()
            self.engine = Engine(config, spawn, screen_factory)
        except BaseException:
            super().server_close()
            raise

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.settimeout(REQUEST_TIMEOUT)
        super().server_bind()

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(REQUEST_TIMEOUT)
        return request, address

    def process_request(self, request, client_address):
        if not self.workers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.workers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.workers.release()

    def handle_error(self, request, client_address):
        pass

    def server_close(self):
        super().server_close()
        if self.engine is not None:
            self.engine.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self._header_deadline = time.monotonic() + REQUEST_TIMEOUT
        self.request = self.server.tls_context.wrap_socket(
            self.request, server_side=True, do_handshake_on_connect=False,
        )
        try:
            remaining = self._header_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.request.settimeout(remaining)
            self.request.do_handshake()
            self.request.settimeout(REQUEST_TIMEOUT)
            super().setup()
        except BaseException:
            self.request.close()
            raise
        self._proof_sent = False

    def finish(self):
        try:
            super().finish()
        finally:
            self.connection.close()

    def handle_one_request(self):
        def expire():
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        # The socket idle timeout alone permits an indefinitely slow header.
        self._header_timer = threading.Timer(max(0, self._header_deadline - time.monotonic()), expire)
        self._header_timer.daemon = True
        self._header_timer.start()
        try:
            super().handle_one_request()
        finally:
            self._header_timer.cancel()

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self._header_timer.cancel()

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._reply(code, {"error": "invalid_request"})

    def _reply(self, status, result):
        data = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        # Send small errors in the same TLS write as their headers, including
        # when rejecting a request with an unread body.
        self._headers_buffer.append(b"\r\n" + data)
        self.flush_headers()

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _validate_origin(self):
        if self.headers.get_all("Origin") is not None:
            raise Rejected(403, "origin_forbidden")
        if self.headers.get_all("Host") != [self.server.expected_host]:
            raise Rejected(403, "invalid_host")

    def _authorize(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not hmac.compare_digest(
            headers[0].encode("latin-1"), self.server.authorization
        ):
            raise Rejected(401, "unauthorized")

    def _dispatch(self, method):
        self.close_connection = True
        self._body_remaining = 0
        try:
            self._validate_origin()
            # BaseHTTPRequestHandler normalizes leading double slashes in self.path.
            target = self.requestline.split()[1]
            if not target.startswith("/") or target.startswith("//"):
                raise Rejected(400, "invalid_route")
            if method == "GET" and target == PROOF_PATH:
                challenges = self.headers.get_all(CHALLENGE_HEADER, [])
                if (self._proof_sent or len(challenges) != 1 or not re.fullmatch(r"[a-f0-9]{64}", challenges[0])
                        or self._length() or self.headers.get_all("Authorization") is not None):
                    raise Rejected(400, "invalid_challenge")
                proof = certificate_proof(self.server.token, self.server.certificate,
                                          challenges[0], self.server.expected_host)
                self._proof_sent = True
                self.close_connection = False
                self._reply(200, {"proof": proof})
                return
            self._authorize()
            self._reply(200, self._route(method, target))
        except Rejected as exc:
            self._drain_rejected_body()
            self._reply(exc.status, {"error": exc.code})
        except TimeoutError:
            self._reply(408, {"error": "request_timeout"})

    def _length(self):
        if self.headers.get_all("Transfer-Encoding") is not None:
            raise Rejected(400, "invalid_body")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return 0
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise Rejected(400, "invalid_body")
        return int(lengths[0])

    def _route(self, method, target):
        engine = self.server.engine
        length = self._length()
        self._body_remaining = length
        match = TAKE_ROUTE.fullmatch(target)
        if match and method == "POST" and match[2] == "audio":
            if length > MAX_BLOCK:
                raise Rejected(413, "limit")
            if not length or length % 2:
                raise Rejected(400, "invalid_audio")
            take = engine.begin_audio(match[1])
            try:
                return engine.audio(take, self._read_block(length))
            finally:
                engine.end_audio(take)
        if length:
            raise Rejected(400, "invalid_body")
        if method == "GET" and target == "/health":
            return engine.health()
        if method == "POST" and target == PREFIX + "/start":
            return engine.start()
        if match:
            take_id, action = match.groups()
            if method == "GET" and action == "state":
                return engine.state(take_id)
            if method == "POST" and action in ("stop", "cancel"):
                return engine.control(take_id, action)
        raise Rejected(404, "invalid_route")

    def _drain_rejected_body(self):
        # An immediate TCP close with an unread TLS record can reset the peer
        # before it receives a busy or invalid-audio response.
        remaining = self._body_remaining
        if not 0 < remaining <= MAX_BLOCK:
            return
        deadline = time.monotonic() + 0.15
        try:
            while remaining:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    break
                self.connection.settimeout(budget)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(REQUEST_TIMEOUT)

    def _read_block(self, length):
        deadline = time.monotonic() + REQUEST_TIMEOUT
        data = bytearray()
        while len(data) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.connection.settimeout(remaining)
            chunk = self.rfile.read1(length - len(data))
            if not chunk:
                raise Rejected(400, "invalid_body")
            data.extend(chunk)
            self._body_remaining -= len(chunk)
        self.connection.settimeout(REQUEST_TIMEOUT)
        return bytes(data)


def serve(config: Config):
    """Run in the foreground until interrupted or config.stop_event is set."""
    from .. import agy
    from ..agy.screen import Screen

    with GatewayServer(config, agy.spawn, Screen) as server:
        stop = config.stop_event or threading.Event()
        while not stop.is_set():
            server.handle_request()
