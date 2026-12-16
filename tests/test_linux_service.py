"""Unit checks and an opt-in smoke on a disposable systemd user manager."""

import configparser
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import socket
import subprocess
import time

import pytest


UNIT = Path(__file__).resolve().parents[1] / "deploy/awake-voice-engine.service"
ENGINE_HOME = PurePosixPath(".local/share/awake-voice-engine")
FAKE_ENGINE = """#!/usr/bin/python3
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path, PurePosixPath
import sys

assert sys.argv[1:] == ["start", "--foreground", "--engine-only"]
assert Path.home() / ".local/share/awake-voice-engine/workspace" == Path.cwd()
assert "DISPLAY" not in os.environ and "WAYLAND_DISPLAY" not in os.environ
assert Path(os.environ["AWAKE_VOICE_WORKSPACE"]) == Path.cwd()
token = (Path(os.environ["AWAKE_VOICE_STATE_DIR"]) / "token").read_text()
port = int(os.environ["AWAKE_VOICE_PORT"])


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        if self.headers.get("Host") != f"127.0.0.1:{port}":
            self.send_error(400)
            return
        if self.headers.get("Authorization") != "Bearer " + token:
            self.send_error(401)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"service":"awake-voice-phase1","protocol":1,"agy":"ready"}')

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


def test_headless_entry_point():
    unit = configparser.ConfigParser(interpolation=None)
    unit.read(UNIT)
    service = unit["Service"]
    engine_home = f"%h/{ENGINE_HOME}"
    assert service["ExecStart"].split() == [
        f"{engine_home}/venv/bin/awake-voice", "start", "--foreground", "--engine-only"
    ]
    assert service["WorkingDirectory"] == f"{engine_home}/workspace"
    assert set(service["Environment"].split()) == {
        "HOME=%h",
        f"AWAKE_VOICE_STATE_DIR={engine_home}/state",
        f"AWAKE_VOICE_WORKSPACE={engine_home}/workspace",
    }
    assert service["EnvironmentFile"] == f"-{engine_home}/state/engine.env"
    assert {"DISPLAY", "WAYLAND_DISPLAY"} <= set(service["UnsetEnvironment"].split())
    assert int(service["UMask"], 8) == 0o077


def _run(*args):
    result = subprocess.run(args, text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, f"{args[0]}: {result.stdout}{result.stderr}"
    return result.stdout


def _free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _health(port, engine_port, token):
    deadline = time.monotonic() + 8
    while True:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/health", headers={
                "Host": f"127.0.0.1:{engine_port}",
                "Authorization": f"Bearer {token}",
            })
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read()) == {
                "service": "awake-voice-phase1", "protocol": 1, "agy": "ready"
            }
            return
        except (OSError, http.client.RemoteDisconnected):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
        finally:
            connection.close()


@pytest.mark.skipif(
    os.getenv("AWAKE_VOICE_TEST_SSH_CONFIG") is None,
    reason="requires a disposable Linux user manager with a voice-test-engine SSH alias",
)
def test_user_service_over_ssh():
    runtime_units = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd/user"
    runtime_unit = runtime_units / UNIT.name
    engine_home = Path.home() / ENGINE_HOME
    load_state = _run("systemctl", "--user", "show", "-p", "LoadState", "--value", UNIT.name)
    assert load_state.strip() == "not-found"
    assert not runtime_unit.exists()
    engine_home.mkdir(mode=0o700, parents=True, exist_ok=False)

    port = _free_port()
    token = secrets.token_urlsafe(24)
    try:
        executable = engine_home / "venv/bin/awake-voice"
        executable.parent.mkdir(parents=True)
        executable.write_text(FAKE_ENGINE)
        executable.chmod(0o700)
        (engine_home / "workspace").mkdir()
        state = engine_home / "state"
        state.mkdir(mode=0o700)
        (state / "token").write_text(token)
        (state / "engine.env").write_text(f"AWAKE_VOICE_PORT={port}\n")

        _run("systemd-analyze", "--user", "verify", str(UNIT))
        runtime_units.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(UNIT, runtime_unit)
        _run("systemctl", "--user", "daemon-reload")
        try:
            _run("systemctl", "--user", "start", UNIT.name)
            _health(port, port, token)
            listeners = _run("ss", "-H", "-ltn", f"sport = :{port}").splitlines()
            assert [line.split()[3] for line in listeners] == [f"127.0.0.1:{port}"]

            local_port = _free_port()
            with subprocess.Popen([
                "ssh", "-F", os.environ["AWAKE_VOICE_TEST_SSH_CONFIG"],
                "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                "-N", "-L", f"127.0.0.1:{local_port}:127.0.0.1:{port}", "voice-test-engine",
            ]) as forward:
                try:
                    _health(local_port, port, token)
                    assert forward.poll() is None
                finally:
                    if forward.poll() is None:
                        forward.terminate()
        finally:
            _run("systemctl", "--user", "stop", UNIT.name)
        active_state = _run("systemctl", "--user", "show", "-p", "ActiveState", "--value", UNIT.name)
        assert active_state.strip() == "inactive"
        assert not _run("ss", "-H", "-ltn", f"sport = :{port}").strip()
    finally:
        if runtime_unit.exists():
            runtime_unit.unlink()
            _run("systemctl", "--user", "daemon-reload")
        shutil.rmtree(engine_home)
