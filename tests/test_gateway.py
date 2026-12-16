import contextlib
import http.client
import json
import os
import queue
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from awake_voice.gateway import Config, GatewayServer
from awake_voice.gateway.engine import CANCEL, CLEAR, DICTATE
from awake_voice.gateway.feed import MAX_BLOCK
from awake_voice.gateway.tls import client_context

TOKEN = "test-installation-token"
PREFIX = "/v1/awake/live"


class FakeScreen:
    def __init__(self):
        self.feed(b"idle")

    def feed(self, data):
        self.state = SimpleNamespace(
            setup_blocked=data == b"setup",
            ready=data not in (b"idle", b"setup"),
            recording=data in (b"recording", b"partial"),
            finishing=data == b"finishing",
            connecting=False,
            mic_failed=False,
            dictation_unavailable=False,
            no_speech=data == b"silent",
            draft={
                b"partial": "live words",
                b"finishing": "live words",
                b"final": "live words complete",
            }.get(data, ""),
        )


class FakePty:
    def __init__(self, mic, mode):
        self.pid = os.getpid()
        self.chunks = queue.Queue()
        self.chunks.put({"stuck": b"idle", "setup": b"setup"}.get(mode, b"ready"))
        self.mic_addr = mic
        self.mic = None
        self.closed = False
        self.controls = []
        self.mode = mode

    def read_chunk(self):
        return self.chunks.get()

    def poll(self):
        return 0 if self.closed else None

    def write(self, data):
        self.controls.append(data)
        if data == CANCEL:
            return
        if data == CLEAR:
            self.mic.close()
            self.mic = None
            self.chunks.put(b"ready")
            return
        assert data == DICTATE
        if self.mic is None:
            self.mic = socket.create_connection(self.mic_addr, timeout=1)
            self.chunks.put(b"recording")
            if self.mode != "silent":
                self.chunks.put(b"partial")
        else:
            self.chunks.put(b"finishing")
            self.chunks.put(b"silent" if self.mode == "silent" else b"final")

    def close(self):
        if self.mic is not None:
            self.mic.close()
        self.closed = True
        self.chunks.put(b"")


def eventually(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition did not become true")


@pytest.fixture
def launch(tmp_path):
    @contextlib.contextmanager
    def context(*modes):
        children = []

        def spawn(argv, *, cwd, env, cols, rows):
            assert argv == ("fake-agy",)
            assert cwd == tmp_path
            host, port = env["ANTIGRAVITY_MIC"].split(":")
            assert host == "127.0.0.1"
            mode = modes[min(len(children), len(modes) - 1)] if modes else "ready"
            child = FakePty((host, int(port)), mode)
            children.append(child)
            return child

        config = Config(("fake-agy",), tmp_path, TOKEN, port=0, ready_timeout=0.35,
                        finish_timeout=1, settle_time=0.08)
        with GatewayServer(config, spawn, FakeScreen) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()

            def request(method, path, body=None, **headers):
                connection = http.client.HTTPSConnection("127.0.0.1", server.server_port, timeout=3, context=client_context())
                headers.setdefault("Authorization", f"Bearer {TOKEN}")
                try:
                    connection.request(method, path, body, headers)
                    response = connection.getresponse()
                    return response.status, json.load(response)
                finally:
                    connection.close()

            try:
                yield request, children, server
            finally:
                server.shutdown()
                thread.join()
        assert all(child.closed for child in children)
    return context


def reserve(request):
    status, body = request("POST", PREFIX + "/start")
    assert status == 200
    return f"{PREFIX}/{body['id']}"


def state(request, take, wanted):
    status, body = request("GET", take + "/state")
    assert status == 200
    return body if body["state"] == wanted else None


def test_complete_live_take_busy_and_second_take(launch):
    with launch() as (request, children, server):
        assert request("GET", "/health")[1].keys() == {"service", "protocol", "agy"}
        first = reserve(request)
        assert request("POST", PREFIX + "/start") == (409, {"error": "busy"})
        assert request("POST", first + "/audio", b"\x10\x01") == (200, {})
        partial = eventually(lambda: state(request, first, "recording"))
        assert partial["text"] == "live words"
        assert request("POST", first + "/audio", b"\x20\x02") == (200, {})
        assert request("POST", first + "/stop") == (200, {})
        assert request("POST", first + "/stop") == (200, {})
        final = eventually(lambda: state(request, first, "final"))
        assert final["text"] == "live words complete"
        assert final["revision"] > partial["revision"]
        eventually(lambda: not server.engine.cleaning)
        assert len(children) == 1
        second = reserve(request)
        assert second != first
        assert request("GET", first + "/state")[0] == 404
        assert request("POST", first + "/cancel") == (200, {})
        eventually(lambda: state(request, second, "recording"))
        assert request("POST", second + "/audio", b"\x10\x01") == (200, {})
        assert request("POST", second + "/stop") == (200, {})
        assert eventually(lambda: state(request, second, "final"))["text"] == "live words complete"


@pytest.mark.parametrize("stage", ["starting", "recording", "finishing"])
def test_cancel_at_each_stage(launch, stage):
    with launch("stuck" if stage == "starting" else "ready") as (request, _, _):
        take = reserve(request)
        if stage != "starting":
            eventually(lambda: state(request, take, "recording"))
        if stage == "finishing":
            request("POST", take + "/audio", b"\x12\x34")
            assert request("POST", take + "/stop") == (200, {})
            assert state(request, take, "finishing")
        assert request("POST", take + "/cancel") == (200, {})
        assert request("POST", take + "/cancel") == (200, {})
        assert state(request, take, "cancelled")["text"] == ""


def test_auth_host_browser_and_route_rejection(launch):
    with launch() as (request, _, server):
        assert request("GET", "/health", Authorization="") == (401, {"error": "unauthorized"})
        assert request("POST", PREFIX + "/start", Host="invalid.example")[0] == 403
        assert request("POST", PREFIX + "/start", Origin="null")[0] == 403
        assert request("GET", "http://127.0.0.1/health", Host=server.expected_host)[0] == 400
        assert request("GET", "//health")[0] == 400
        assert request("POST", PREFIX + "/start")[0] == 200


def test_readiness_failure_recovers_and_setup_stays_blocked(launch):
    with launch("stuck", "ready") as (request, _, _):
        take = reserve(request)
        result = eventually(lambda: state(request, take, "error"))
        assert result["error"] == "engine_failure"
        eventually(lambda: request("GET", "/health")[1]["agy"] == "ready")
        assert reserve(request) != take
    with launch("setup") as (request, children, _):
        eventually(lambda: request("GET", "/health")[1]["agy"] == "setup_required")
        assert request("POST", PREFIX + "/start") == (503, {"error": "setup_required"})
        assert children[0].controls == []


def test_limits_and_one_in_flight_upload(launch):
    with launch("stuck") as (request, _, server):
        take = reserve(request)
        audio = take + "/audio"
        assert request("POST", audio, b"x")[0] == 400
        oversized = bytes(MAX_BLOCK + 2)
        headers = (
            f"POST {audio} HTTP/1.1\r\nHost: {server.expected_host}\r\n"
            f"Authorization: Bearer {TOKEN}\r\nContent-Length: {len(oversized)}\r\n\r\n"
        ).encode()
        # A separate in-flight TLS record can reset the connection during early
        # rejection on Windows. Send the entire oversized request together.
        with client_context().wrap_socket(socket.create_connection(server.server_address, timeout=1)) as peer:
            peer.sendall(headers + oversized)
            with peer.makefile("rb") as response:
                assert response.readline().split()[1] == b"413"
                content_length = int(http.client.parse_headers(response)["Content-Length"])
                assert json.loads(response.read(content_length)) == {"error": "limit"}
        assert server.engine.take.audio_bytes == 0
        with client_context().wrap_socket(socket.create_connection(server.server_address, timeout=1)) as peer:
            peer.sendall(
                f"POST {audio} HTTP/1.1\r\nHost: {server.expected_host}\r\n"
                f"Authorization: Bearer {TOKEN}\r\nContent-Length: 2\r\n\r\n".encode()
            )
            eventually(lambda: server.engine.take.audio_in_flight)
            assert request("POST", audio, b"xx") == (409, {"error": "busy"})
            peer.sendall(b"xx")
            assert b"200" in peer.recv(1024)


def test_no_speech_and_terminal_text_expiry(launch, monkeypatch):
    monkeypatch.setattr("awake_voice.gateway.engine.TEXT_TTL", 0.2)
    with launch("silent") as (request, _, _):
        take = reserve(request)
        assert request("POST", take + "/audio", b"\0\0") == (200, {})
        assert request("POST", take + "/stop") == (200, {})
        result = eventually(lambda: state(request, take, "error"))
        assert result["error"] == "no_speech"
        assert result["text"] == ""
        eventually(lambda: request("GET", take + "/state")[0] == 404)
        assert request("POST", take + "/stop") == (200, {})


def test_child_exit_during_take_rewarms_without_leaking_partial(launch):
    with launch() as (request, children, _):
        take = reserve(request)
        assert eventually(lambda: state(request, take, "recording"))["text"] == "live words"
        children[0].chunks.put(b"")
        failed = eventually(lambda: state(request, take, "error"))
        assert (failed["error"], failed["text"]) == ("engine_failure", "")
        eventually(lambda: request("GET", "/health")[1]["agy"] == "ready")
        assert reserve(request) != take


def test_bind_conflict_preserves_os_error_and_existing_listener(launch):
    with launch() as (request, _, server):
        config = Config(("fake-agy",), None, TOKEN, port=server.server_port)
        with pytest.raises(OSError):
            GatewayServer(config, None, None)
        assert request("GET", "/health")[0] == 200


@pytest.mark.parametrize("response", ["delay", "forbidden"])
def test_backup_selftest_reports_and_survives_slow_audio(
    response, launch, monkeypatch, tmp_path, capsys
):
    from awake_voice import cli, settings
    from awake_voice.gateway import Handler

    send_reply = Handler._reply
    first_audio = True

    def reply(handler, status, result):
        nonlocal first_audio
        if handler.path.endswith("/audio") and first_audio:
            first_audio = False
            if response == "delay":
                time.sleep(2.2)
            else:
                status, result = 403, {"error": "forbidden", "details": "redacted-sample"}
        return send_reply(handler, status, result)

    monkeypatch.setattr(Handler, "_reply", reply)
    monkeypatch.setattr(cli, "EXPECTED_WORDS", ("live", "words", "complete"))
    monkeypatch.setenv("AWAKE_VOICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AWAKE_VOICE_PORT", "18765")
    monkeypatch.delenv("AWAKE_VOICE_BACKUP_HOST_PORT", raising=False)
    settings.load().initialize()
    token = tmp_path / "backup-token"
    if os.name == "nt":
        from awake_voice._windows_acl import open_new_private_file
        with os.fdopen(open_new_private_file(token), "w", encoding="ascii") as stream:
            stream.write(TOKEN)
    else:
        token.write_text(TOKEN)
        token.chmod(0o600)
    with launch() as (request, _, server):
        eventually(lambda: request("GET", "/health")[1]["agy"] == "ready")
        monkeypatch.setenv("AWAKE_VOICE_BACKUP_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("AWAKE_VOICE_BACKUP_TOKEN_FILE", str(token))
        result = cli.main(["selftest", "--backup"])
        if response == "delay":
            from importlib.resources import files
            import wave

            with files("awake_voice").joinpath("fixtures", "selftest.wav").open("rb") as fixture:
                with wave.open(fixture, "rb") as speech:
                    assert server.engine.take.audio_bytes == speech.getnframes() * speech.getsampwidth()
    output = capsys.readouterr().out

    assert "redacted-sample" not in output
    assert "live words" not in output
    if response == "delay":
        assert result == 0
        assert "stage=complete chunks=10" in output
    else:
        assert result == 1
        assert "request=audio reason=forbidden" in output



@pytest.mark.parametrize("backup", [False, True])
@pytest.mark.parametrize("relayed_proof", [False, True])
def test_rogue_tls_listener_gets_no_token_or_audio(backup, relayed_proof):
    from awake_voice.gateway.tls import certificate_proof, server_credentials
    from awake_voice.typer.client import GatewayClient, GatewayError

    captured = bytearray()
    context, _ = server_credentials()
    _, genuine_certificate = server_credentials()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def rogue():
            connection, _ = listener.accept()
            with context.wrap_socket(connection, server_side=True) as peer:
                peer.settimeout(3)
                while b"\r\n\r\n" not in captured:
                    captured.extend(peer.recv(4096))
                proof = "0" * 64
                if relayed_proof:
                    headers = dict(line.decode().split(": ", 1) for line in captured.split(b"\r\n")[1:] if line)
                    proof = certificate_proof(TOKEN, genuine_certificate, headers["Awake-Challenge"], headers["Host"])
                payload = json.dumps({"proof": proof}).encode()
                peer.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                             + payload)
                while data := peer.recv(4096):
                    captured.extend(data)

        worker = threading.Thread(target=rogue)
        worker.start()
        try:
            client = GatewayClient(f"http://127.0.0.1:{port}", TOKEN,
                                   host_port=18784 if backup else None)
            with pytest.raises(GatewayError, match="unverified_gateway"):
                client.audio("synthetic", b"synthetic PCM")
        finally:
            worker.join(timeout=5)
        assert not worker.is_alive()
    assert captured.startswith(b"GET /v1/awake/proof HTTP/1.1")
    assert b"Authorization:" not in captured
    assert TOKEN.encode() not in captured
    assert b"synthetic PCM" not in captured


def test_header_budget_closes_incomplete_request(launch, monkeypatch):
    monkeypatch.setattr("awake_voice.gateway.REQUEST_TIMEOUT", .3)
    with launch() as (_, _, server):
        with client_context().wrap_socket(socket.create_connection(server.server_address, timeout=1)) as peer:
            peer.sendall(b"GET /health HTTP/1.1\r\nHost:")
            time.sleep(.15)
            peer.sendall(b" 127.")
            assert peer.recv(1024) == b""


def test_tls_handshake_and_http_headers_share_deadline(launch, monkeypatch):
    monkeypatch.setattr("awake_voice.gateway.REQUEST_TIMEOUT", 1.2)
    with launch() as (_, _, server):
        with socket.create_connection(server.server_address, timeout=2) as peer:
            started = time.monotonic()
            assert peer.recv(1) == b""
            assert time.monotonic() - started < 1.9
        with socket.create_connection(server.server_address, timeout=2) as peer:
            started = time.monotonic()
            time.sleep(.7)
            with client_context().wrap_socket(peer) as secure:
                secure.sendall(b"GET /health HTTP/1.1\r\nHost:")
                assert secure.recv(1) == b""
            assert time.monotonic() - started < 1.75
