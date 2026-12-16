from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time
import wave

import pytest

from awake_voice.gateway.tls import CHALLENGE_HEADER, PROOF_PATH, certificate_proof, server_credentials
from awake_voice.typer.audio import WavSource
from awake_voice.typer.client import GatewayClient
from awake_voice.typer import core


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.005)


class Gateway:
    def __init__(self, token, label, *, audio_failure=0, start_error=None,
                 final_gate=None):
        self.token = token
        self.label = label
        self.audio_failure = audio_failure
        self.start_error = start_error
        self.final_gate = final_gate
        self.failed = False
        self.force_final = False
        self.starts = 0
        self.audio = []
        self.stopped = threading.Event()
        self.cancelled = threading.Event()
        self.final_requested = threading.Event()
        self.late_primary_reads = 0

    def request(self, method, path, body):
        if path == "/health":
            return 200, {"service": "awake-voice-phase1", "protocol": 1, "agy": "ready"}
        if path == "/v1/awake/live/start" and method == "POST":
            self.starts += 1
            if self.start_error:
                return self.start_error
            return 200, {"id": "take"}
        action = path.removeprefix("/v1/awake/live/take/")
        if action == "audio" and method == "POST":
            self.audio.append(body)
            if len(self.audio) == self.audio_failure:
                self.failed = True
                return None
            return 200, {}
        if action == "stop" and method == "POST":
            self.stopped.set()
            return 200, {}
        if action == "cancel" and method == "POST":
            self.cancelled.set()
            return 200, {}
        assert action == "state" and method == "GET"
        if self.failed:
            self.late_primary_reads += 1
        if self.stopped.is_set() or self.force_final:
            self.final_requested.set()
            if self.final_gate is not None:
                assert self.final_gate.wait(2)
            return 200, {"state": "final", "revision": 2, "text": self.label}
        return 200, {"state": "recording", "revision": int(bool(self.audio)),
                     "text": self.label + " draft" if self.audio else ""}


@contextmanager
def serve(gateway, *, host_port=None):
    tls, certificate = server_credentials()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def dispatch(self):
            assert self.headers["Host"] == f"127.0.0.1:{host_port or self.server.server_port}"
            assert self.headers["Origin"] is None
            if self.path == PROOF_PATH:
                assert self.headers["Authorization"] is None
                proof = certificate_proof(gateway.token, certificate, self.headers[CHALLENGE_HEADER],
                                          self.headers["Host"])
                response = 200, {"proof": proof}
            else:
                assert self.headers["Authorization"] == f"Bearer {gateway.token}"
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                response = gateway.request(self.command, self.path, body)
                self.close_connection = True
            if response is None:
                # The engine may consume the block even though the client sees EOF.
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            status, data = response
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = dispatch

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class Adapter:
    def __init__(self, scenario):
        self.scenario = scenario
        self.focus = object()
        self.events = []
        self.inserts = []
        self.copies = []
        self.finished = threading.Event()

    def configure_clipboard(self, mode):
        assert mode == "manual"

    def run(self, down, up, cancel):
        self.scenario(self, down, up, cancel)

    def stop(self):
        pass

    def capture_target(self):
        return self.focus

    def preview(self, text):
        self.events.append(text)

    def clear_preview(self):
        self.events.append("")
        self.finished.set()

    def insert(self, target, text):
        if target is not self.focus:
            return False
        self.inserts.append(text)
        return True

    def copy(self, text):
        self.copies.append(text)
        return True


@pytest.fixture
def wav_input(tmp_path):
    path = tmp_path / "test.wav"
    frames = [i.to_bytes(2, "little") * 480 for i in range(20)]
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"".join(frames))
    return frames, lambda on_frame, on_error: WavSource(path, on_frame, on_error)


def config(url, gateway, wav_input, **kwargs):
    return dict(gateway_url=url, token=gateway.token, source_factory=wav_input[1], **kwargs)


@pytest.mark.parametrize("focus_moves", [False, True])
def test_live_preview_and_delivery(wav_input, focus_moves):
    primary = Gateway("primary-test", "primary")

    def scenario(adapter, down, up, cancel):
        down()
        down()  # Auto-repeat cannot start another take.
        wait_for(lambda: "primary draft" in adapter.events)
        if focus_moves:
            adapter.focus = object()
        up()
        assert adapter.finished.wait(3)

    adapter = Adapter(scenario)
    with serve(primary) as url:
        assert GatewayClient(url, primary.token).health()["agy"] == "ready"
        core.run(config(url, primary, wav_input, clipboard_fallback="auto"), adapter)
    assert primary.audio
    assert adapter.events[-1] == ""
    assert primary.starts == 1
    assert adapter.inserts == ([] if focus_moves else ["primary"])
    assert adapter.copies == (["primary"] if focus_moves else [])


def test_escape_discards_a_final_already_in_flight(wav_input):
    allow_final = threading.Event()
    primary = Gateway("primary-test", "primary", final_gate=allow_final)

    def scenario(adapter, down, up, cancel):
        down()
        wait_for(lambda: "primary draft" in adapter.events)
        up()
        assert primary.final_requested.wait(3)
        cancel()
        allow_final.set()
        assert primary.cancelled.wait(3)

    adapter = Adapter(scenario)
    with serve(primary) as url:
        core.run(config(url, primary, wav_input), adapter)
    assert not adapter.inserts and not adapter.copies
    assert adapter.events[-1] == ""


def test_default_off_surfaces_transport_failure(wav_input, caplog):
    primary = Gateway("primary-test", "primary", audio_failure=1)

    def scenario(adapter, down, up, cancel):
        down()
        assert adapter.finished.wait(3)

    adapter = Adapter(scenario)
    with serve(primary) as url:
        core.run(config(url, primary, wav_input), adapter)
    assert len(primary.audio) == 1
    assert primary.cancelled.is_set()
    assert "Dictation failed: transport" in caplog.text
    assert not adapter.inserts and not adapter.copies


def test_handoff_replays_ambiguous_audio_once_and_ignores_late_primary(wav_input):
    frames, _ = wav_input
    primary = Gateway("primary-test", "primary", audio_failure=3)
    backup = Gateway("backup-test", "backup")

    def scenario(adapter, down, up, cancel):
        down()
        wait_for(lambda: "backup draft" in adapter.events)
        primary.force_final = True
        wait_for(lambda: sum(map(len, backup.audio)) == sum(map(len, frames)))
        up()
        wait_for(lambda: adapter.inserts == ["backup"])

    adapter = Adapter(scenario)
    remote_port = 8765
    with serve(primary) as url, serve(backup, host_port=remote_port) as backup_url:
        assert not backup_url.endswith(f":{remote_port}")
        core.run(config(url, primary, wav_input, backup_url=backup_url,
                        backup_token=backup.token, backup_host_port=remote_port), adapter)
    assert primary.starts == backup.starts == 1
    assert primary.cancelled.is_set() and primary.audio == frames[:3]
    assert primary.late_primary_reads == 0
    assert b"".join(backup.audio) == b"".join(frames)
    assert all(len(block) <= 16_000 for block in backup.audio)
    assert adapter.inserts == ["backup"] and not adapter.copies


@pytest.mark.parametrize("status, code", [(409, "busy"), (503, "setup_required"),
                                            (400, "no_speech"), (429, "limit")])
def test_non_engine_errors_do_not_fail_over(wav_input, status, code):
    primary = Gateway("primary-test", "primary", start_error=(status, {"error": code}))
    backup = Gateway("backup-test", "backup")

    def scenario(adapter, down, up, cancel):
        down()
        assert adapter.finished.wait(3)

    with serve(primary) as url, serve(backup) as backup_url:
        core.run(config(url, primary, wav_input, backup_url=backup_url,
                        backup_token=backup.token), Adapter(scenario))
    assert primary.starts == 1 and not backup.starts


def test_replay_limit_surfaces_failure_without_opening_backup(wav_input, caplog, monkeypatch):
    monkeypatch.setattr(core, "REPLAY_BYTES", len(wav_input[0][0]))
    primary = Gateway("primary-test", "primary", audio_failure=2)
    backup = Gateway("backup-test", "backup")

    def scenario(adapter, down, up, cancel):
        down()
        assert adapter.finished.wait(3)

    with serve(primary) as url, serve(backup) as backup_url:
        core.run(config(url, primary, wav_input, backup_url=backup_url,
                        backup_token=backup.token), Adapter(scenario))
    assert primary.cancelled.is_set() and not backup.starts
    assert "Dictation failed: replay_limit" in caplog.text


@pytest.mark.parametrize(("failure", "expected"), [("no_device", "no_device"), ("engine_failure", "engine_failure")])
def test_desktop_gets_listening_and_retained_error(wav_input, failure, expected):
    from types import SimpleNamespace

    primary = Gateway("primary-test", "primary",
                      start_error=(503, {"error": "engine_failure"}) if failure == "engine_failure" else None)
    def source(on_frame, on_error):
        return SimpleNamespace(start=lambda: on_error("no_device"), stop=lambda: None)
    capture = (None, source) if failure == "no_device" else wav_input

    def scenario(adapter, down, up, cancel):
        down()
        wait_for(lambda: ("error", expected) in adapter.feedback_events)

    adapter = Adapter(scenario)
    adapter.feedback_events = []
    adapter.feedback = lambda state, text="": adapter.feedback_events.append((state, text))
    with serve(primary) as url:
        core.run(config(url, primary, capture), adapter)
    assert adapter.feedback_events == [("listening", ""), ("error", expected)]
    assert not adapter.inserts


def test_start_feedback_precedes_focus_lookup_and_finishing_precedes_result(wav_input):
    primary = Gateway("primary-test", "primary")

    def scenario(adapter, down, up, cancel):
        down()
        wait_for(lambda: "primary draft" in adapter.events)
        up()
        wait_for(lambda: ("final", "primary") in adapter.feedback_events)

    adapter = Adapter(scenario)
    adapter.feedback_events = []
    adapter.feedback = lambda state, text="": adapter.feedback_events.append((state, text))
    def focus():
        assert adapter.feedback_events == [("listening", "")]
        return adapter.focus
    adapter.capture_target = focus
    with serve(primary) as url:
        core.run(config(url, primary, wav_input), adapter)
    assert adapter.feedback_events == [("listening", ""), ("finishing", ""), ("final", "primary")]


def test_capture_starts_before_target_lookup():
    primary = Gateway("primary-test", "primary")
    started = threading.Event()
    from types import SimpleNamespace

    def scenario(adapter, down, up, cancel):
        down()
        up()
        wait_for(lambda: ("error", "no_audio") in adapter.events)

    adapter = Adapter(scenario)
    adapter.feedback = lambda state, text="": adapter.events.append((state, text))

    def target():
        assert started.wait(.25)
        return adapter.focus

    adapter.capture_target = target
    with serve(primary) as url:
        core.run(config(url, primary, (None, lambda *_: SimpleNamespace(start=started.set, stop=lambda: None))), adapter)
    assert not primary.audio


@pytest.mark.parametrize("action", ["copy", "escape", "shutdown"])
def test_manual_default_copies_only_on_the_dictation_key(wav_input, action):
    primary = Gateway("primary-test", "primary")

    class ManualAdapter(Adapter):
        def feedback(self, state, text=""):
            self.events.append((state, text))

    def scenario(adapter, down, up, cancel):
        down()
        wait_for(lambda: "primary draft" in adapter.events)
        adapter.focus = object()
        up()
        wait_for(lambda: ("pending_copy", "") in adapter.events)
        assert adapter.copies == []
        if action == "copy":
            down()
            up()
            wait_for(lambda: ("copied", "primary") in adapter.events)
        elif action == "escape":
            cancel()
            assert adapter.finished.wait(3)

    adapter = ManualAdapter(scenario)
    with serve(primary) as url:
        core.run(config(url, primary, wav_input), adapter)
    assert primary.starts == 1
    assert adapter.copies == (["primary"] if action == "copy" else [])
    assert adapter.inserts == []
