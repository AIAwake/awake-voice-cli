import importlib.resources
import os
import signal
import subprocess
import sys
import time
import wave
from types import ModuleType, SimpleNamespace

import pytest

from awake_voice import cli, settings


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("AWAKE_VOICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AWAKE_VOICE_PORT", "18765")
    monkeypatch.setenv("AWAKE_VOICE_AGY", sys.executable)
    monkeypatch.delenv("AWAKE_VOICE_BACKUP_URL", raising=False)
    monkeypatch.delenv("AWAKE_VOICE_BACKUP_TOKEN_FILE", raising=False)
    monkeypatch.delenv("AWAKE_VOICE_BACKUP_HOST_PORT", raising=False)
    return settings.load()


@pytest.mark.parametrize("command", [None, "install", "start", "stop", "status", "doctor", "selftest"])
def test_help_without_backend_or_settings(monkeypatch, command, capsys):
    monkeypatch.setenv("AWAKE_VOICE_PORT", "invalid")
    args = [command, "--help"] if command else ["--help"]
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 0
    assert "usage: awake-voice" in capsys.readouterr().out


def test_install_idempotent(isolated, capsys):
    assert cli.main(["install"]) == 0
    token = settings.read_token(isolated.token_path)
    assert cli.main(["install"]) == 0
    assert token == settings.read_token(isolated.token_path)
    assert token not in capsys.readouterr().out
    assert isolated.workspace.is_dir()
    if os.name != "nt":
        assert isolated.token_path.stat().st_mode & 0o777 == 0o600


def test_backup_is_explicit_and_distinct(monkeypatch, isolated, tmp_path):
    isolated.initialize()
    assert isolated.backup() is None
    path = tmp_path / "backup"
    if os.name == "nt":
        from awake_voice._windows_acl import open_new_private_file
        with os.fdopen(open_new_private_file(path), "w", encoding="ascii") as stream:
            stream.write("valid-test-token-for-backup")
    else:
        path.write_text("valid-test-token-for-backup", encoding="ascii")
        path.chmod(0o600)
    monkeypatch.setenv("AWAKE_VOICE_BACKUP_TOKEN_FILE", str(path))
    with pytest.raises(settings.SettingsError):
        isolated.backup()
    for url in ("http://localhost:8784", "http://127.0.0.1:18765", "http://127.0.0.1:8784/?x"):
        monkeypatch.setenv("AWAKE_VOICE_BACKUP_URL", url)
        with pytest.raises(settings.SettingsError):
            isolated.backup()
    monkeypatch.setenv("AWAKE_VOICE_BACKUP_URL", "http://127.0.0.1:8784")
    assert isolated.backup() == ("http://127.0.0.1:8784", path.read_text(), None)
    monkeypatch.setenv("AWAKE_VOICE_BACKUP_HOST_PORT", "18784")
    assert cli._typer_config(isolated)["backup_host_port"] == 18784
    from awake_voice.typer import client

    monkeypatch.setattr(client, "GatewayClient", lambda url, token, **kwargs: (url, token, kwargs))
    assert cli._client(isolated, backup=True) == (
        "http://127.0.0.1:8784", path.read_text(),
        {"timeout": client.BACKUP_TIMEOUT, "host_port": 18784},
    )
    monkeypatch.setenv("AWAKE_VOICE_BACKUP_HOST_PORT", "65536")
    with pytest.raises(settings.SettingsError):
        isolated.backup()


FAKE_GATEWAY = """
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from awake_voice import cli

module = ModuleType('awake_voice.gateway')
module.Config = SimpleNamespace
def serve(config):
    Path(config.cwd, 'running').touch()
    config.stop_event.wait(20)
    Path(config.cwd, 'closed').touch()
module.serve = serve
sys.modules[module.__name__] = module
raise SystemExit(cli.main(['start', '--foreground', '--engine-only']))
"""


def spawn_engine():
    env = os.environ.copy()
    # Preserve a source-tree import when tests run without an editable install.
    package_root = str(importlib.resources.files("awake_voice").parent)
    env["PYTHONPATH"] = os.pathsep.join([package_root, env.get("PYTHONPATH", "")])
    return subprocess.Popen([sys.executable, "-c", FAKE_GATEWAY], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@pytest.mark.parametrize("method", ["stop", "signal"])
def test_fake_engine_lifecycle_and_retry(isolated, method):
    if os.name == "nt" and method == "signal":
        pytest.skip("SIGTERM terminates Windows subprocesses without dispatching Python handlers")
    engine = spawn_engine()
    try:
        ready = isolated.workspace / "running"
        deadline = time.monotonic() + 5
        while not ready.exists() and engine.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        identity = cli._instance(isolated)
        assert cli.INSTANCE_ID.fullmatch(identity)
        duplicate = spawn_engine()
        assert duplicate.wait(timeout=5) == 1
        assert cli._instance(isolated) == identity
        if method == "stop":
            assert cli.main(["stop"]) == 0
        else:
            engine.send_signal(signal.SIGTERM)
        assert engine.wait(timeout=5) == 0
        assert (isolated.workspace / "closed").exists()
        assert cli.main(["stop"]) == 0
    finally:
        if engine.poll() is None:
            engine.kill()
        engine.communicate(timeout=5)


def test_stale_record_does_not_target_a_process(isolated):
    isolated.initialize()
    (isolated.state_dir / "instance").write_text("a" * 32)
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
    try:
        assert cli.main(["stop"]) == 0
        assert unrelated.poll() is None
        assert list(isolated.state_dir.glob("stop-*")) == []
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)


def test_headless_doctor_skips_desktop(monkeypatch, isolated, capsys):
    def unexpected():
        raise AssertionError("desktop must stay unloaded")

    monkeypatch.setattr(cli, "_desktop", unexpected)
    monkeypatch.setattr(cli, "_engine_state", lambda config: "ready")
    assert cli.main(["doctor", "--engine-only"]) == 0
    assert capsys.readouterr().out == "agy=installed\nengine=ready\n"


class SelftestGateway:
    def __init__(self, partial, final_text):
        self.partial = partial
        self.final_text = final_text
        self.blocks = []
        self.stopped = False
        self.cancelled = False

    def health(self):
        return {"service": "awake-voice-phase1", "protocol": 1, "agy": "ready"}

    def start(self):
        return "take"

    def audio(self, take, pcm):
        assert take == "take"
        self.blocks.append(pcm)

    def state(self, take):
        assert take == "take"
        if self.stopped:
            return SimpleNamespace(state="final", text=self.final_text)
        return SimpleNamespace(state="recording", text=self.partial)

    def stop(self, take):
        assert take == "take"
        self.stopped = True

    def cancel(self, take):
        assert take == "take"
        self.cancelled = True


@pytest.mark.parametrize(
    ("partial", "final", "result"),
    [
        ("garden private-partial", "garden quiet yellow bird window private-final", 0),
        ("", "garden quiet yellow bird window private-final", 1),
        ("garden private-partial", "private-final", 1),
    ],
)
def test_selftest_paces_bundled_pcm_and_redacts(monkeypatch, isolated, capsys, partial, final, result):
    gateway = SelftestGateway(partial, final)
    monkeypatch.setattr(cli, "_client", lambda config, backup=False: gateway)
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(cli, "time", SimpleNamespace(
        monotonic=lambda: clock.now,
        sleep=lambda period: setattr(clock, "now", clock.now + period),
    ))
    assert cli.main(["selftest"]) == result
    output = capsys.readouterr().out
    assert "private-" not in output
    assert "total_ms=" in output
    if result == 0:
        assert "stage=complete" in output and "partial_ms=" in output
    fixture = importlib.resources.files("awake_voice").joinpath("fixtures", "selftest.wav")
    with fixture.open("rb") as handle, wave.open(handle) as source:
        assert (source.getnchannels(), source.getsampwidth(), source.getframerate()) == (1, 2, 16000)
        assert b"".join(gateway.blocks) == source.readframes(source.getnframes())
        assert clock.now >= source.getnframes() / source.getframerate()


def test_macos_doctor_reports_audio_and_permissions(monkeypatch, isolated, capsys):
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(cli, "_engine_state", lambda config: "ready")
    desktop = SimpleNamespace(permissions=lambda: {
        "accessibility": "granted",
        "input_monitoring": "denied",
        "microphone": "not_determined",
    })
    monkeypatch.setattr(cli, "_desktop", lambda: desktop)
    typer = ModuleType("awake_voice.typer")
    audio = ModuleType("awake_voice.typer.audio")
    audio.has_input = lambda: True
    typer.audio = audio
    monkeypatch.setitem(sys.modules, typer.__name__, typer)
    monkeypatch.setitem(sys.modules, audio.__name__, audio)
    assert cli.main(["doctor"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "agy=installed",
        "engine=ready",
        "audio=available",
        "accessibility=granted",
        "input_monitoring=denied",
        "microphone=not_determined",
    ]


def test_mac_start_points_to_permissions_without_running_desktop(monkeypatch, isolated, capsys):
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    desktop = SimpleNamespace(permissions=lambda: {
        "accessibility": "denied",
        "input_monitoring": "denied",
        "microphone": "not_determined",
    })
    monkeypatch.setattr(cli, "_desktop", lambda: desktop)
    assert cli.main(["start"]) == 1
    assert capsys.readouterr().err == (
        "Enable Accessibility and Input Monitoring for the dictation process "
        "in System Settings > Privacy & Security, then run start again.\n"
    )
    assert not isolated.state_dir.exists()


def test_windows_hotkey_conflict_is_actionable(monkeypatch, isolated, capsys):
    def conflict(config, args):
        error = OSError("private runtime details")
        error.winerror = 1409
        raise error

    monkeypatch.setenv("AWAKE_VOICE_HOTKEY", "F3")
    monkeypatch.setattr(cli, "_start", conflict)
    assert cli.main(["start"]) == 1
    assert capsys.readouterr().err == (
        "F3 is already registered. Set AWAKE_VOICE_HOTKEY to an unused "
        "function key from F1 through F11 and run start again.\n"
    )


def test_windows_hotkey_setting(monkeypatch):
    monkeypatch.delenv("AWAKE_VOICE_HOTKEY", raising=False)
    assert settings.windows_hotkey() == "F2"
    monkeypatch.setenv("AWAKE_VOICE_HOTKEY", " f11 ")
    assert settings.windows_hotkey() == "F11"
    monkeypatch.setenv("AWAKE_VOICE_HOTKEY", "Escape")
    with pytest.raises(settings.SettingsError, match="F1 through F11"):
        settings.windows_hotkey()


def test_offline_selftest_without_agy_or_installation(monkeypatch, isolated, capsys):
    monkeypatch.setenv("AWAKE_VOICE_AGY", str(isolated.state_dir / "missing-agy"))
    monkeypatch.setenv("AWAKE_VOICE_BACKUP_URL", "invalid")
    assert cli.main(["doctor", "--offline"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "fixture_wav=ready", "fixture_engine=ready",
    ]
    assert cli.main(["selftest", "--offline"]) == 0
    output = capsys.readouterr().out
    assert "engine=offline_fixture" in output
    assert "stage=complete chunks=99 words=5 matched=5" in output
    assert "garden quiet" not in output
    assert not isolated.state_dir.exists()


def test_selftest_offline_and_backup_are_exclusive():
    with pytest.raises(SystemExit) as exc:
        cli.main(["selftest", "--offline", "--backup"])
    assert exc.value.code == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX token file permissions")
def test_read_token_rejects_shared_permissions(tmp_path):
    path = tmp_path / "token"
    path.write_text("valid-test-token", encoding="ascii")
    path.chmod(0o644)
    with pytest.raises(settings.SettingsError, match="private"):
        settings.read_token(path)
    path.chmod(0o600)
    assert settings.read_token(path) == "valid-test-token"


def test_offline_desktop_delivers_fixture_without_microphone(monkeypatch, isolated, capsys):
    from threading import Event

    from awake_voice.typer import core

    partial = Event()
    inserted = Event()
    expected = "garden quiet yellow bird window"

    class Desktop:
        def configure_clipboard(self, mode):
            assert mode == "manual"

        def run(self, down, up, cancel):
            down()
            assert partial.wait(4)
            time.sleep(5.2)
            up()
            assert inserted.wait(5)

        def capture_target(self):
            return self

        def preview(self, text):
            if text == "garden quiet":
                partial.set()

        def insert(self, target, text):
            assert target is self
            assert text == expected
            inserted.set()
            return True

        def clear_preview(self):
            pass

        def stop(self):
            pass

    def reject_microphone(*args, **kwargs):
        pytest.fail("Offline desktop selftest must never open a microphone")

    monkeypatch.setattr(core, "MicSource", reject_microphone)
    monkeypatch.setattr(cli, "_desktop", lambda: SimpleNamespace(create=Desktop))
    monkeypatch.setenv("AWAKE_VOICE_BACKUP_URL", "invalid")
    assert cli.main(["selftest", "--offline", "--desktop"]) == 0
    assert "engine=offline_fixture" in capsys.readouterr().out
    assert not isolated.state_dir.exists()


def test_desktop_selftest_requires_offline():
    with pytest.raises(SystemExit) as exc:
        cli.main(["selftest", "--desktop"])
    assert exc.value.code == 2



@pytest.mark.skipif(os.name != "posix", reason="POSIX directory protection")
@pytest.mark.parametrize("resource", ["state_dir", "workspace"])
def test_existing_shared_directory_is_refused(isolated, resource):
    isolated.initialize()
    path = getattr(isolated, resource)
    path.chmod(0o755)
    with pytest.raises(settings.SettingsError, match="directories must be private"):
        isolated.verify_existing()


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL enforcement")
def test_windows_verifies_created_acl_and_refuses_shared_backup_token(isolated, tmp_path):
    import win32security as security

    isolated.initialize()
    isolated.verify_existing()
    assert settings.read_token(isolated.token_path)
    token = tmp_path / "shared-backup"
    token.write_text("valid-test-token-for-backup", encoding="ascii")
    dacl = security.ACL()
    dacl.AddAccessAllowedAce(security.ACL_REVISION, 0x120089,
                             security.CreateWellKnownSid(security.WinWorldSid, None))
    security.SetNamedSecurityInfo(str(token), security.SE_FILE_OBJECT,
                                  security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
                                  None, None, dacl, None)
    with pytest.raises(settings.SettingsError, match="private user and SYSTEM ACL"):
        settings.read_token(token)


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS extended ACLs")
def test_macos_private_creation_prevents_acl_inheritance(isolated):
    parent = isolated.state_dir.parent
    subprocess.run(["chmod", "+a", "everyone allow list,search,file_inherit,directory_inherit",
                    str(parent)], check=True)
    isolated.initialize()
    read_acl = subprocess.run(["ls", "-lde", isolated.state_dir, isolated.workspace,
                               isolated.token_path], check=True, capture_output=True, text=True)
    assert "inherited" not in read_acl.stdout
    assert settings.read_token(isolated.token_path)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
@pytest.mark.parametrize("directory", ["state_dir", "workspace"])
def test_macos_existing_directory_rejects_acl_grants(isolated, directory):
    isolated.initialize()
    path = getattr(isolated, directory)
    subprocess.run(["chmod", "+a", "everyone allow list,search", str(path)], check=True)
    assert path.stat().st_mode & 0o777 == 0o700
    with pytest.raises(settings.SettingsError, match="private"):
        isolated.verify_existing()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
@pytest.mark.parametrize("backup", [False, True])
def test_macos_verifies_effective_acl_on_open_token(isolated, monkeypatch, tmp_path, backup):
    import pwd

    from awake_voice._macos_acl import open_new_file

    isolated.initialize()
    path = isolated.token_path
    if backup:
        path = tmp_path / "backup-token"
        with os.fdopen(open_new_file(path), "w", encoding="ascii") as stream:
            stream.write("synthetic-backup-token")
        monkeypatch.setenv("AWAKE_VOICE_BACKUP_URL", "http://127.0.0.1:18784")
        monkeypatch.setenv("AWAKE_VOICE_BACKUP_TOKEN_FILE", str(path))

    def read():
        return isolated.backup()[1] if backup else settings.read_token(path)

    user = pwd.getpwuid(os.geteuid()).pw_name
    expected = read()
    subprocess.run(["chmod", "+a", f"user:{user} allow read", str(path)], check=True)
    assert read() == expected
    subprocess.run(["chmod", "+a", "everyone allow read", str(path)], check=True)
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(settings.SettingsError, match="private"):
        read()


def test_clipboard_fallback_default_and_invalid_setting(monkeypatch):
    monkeypatch.delenv("AWAKE_VOICE_CLIPBOARD_FALLBACK", raising=False)
    assert settings.clipboard_fallback() == settings.CLIPBOARD_FALLBACK_DEFAULT
    monkeypatch.setattr(settings, "CLIPBOARD_FALLBACK_DEFAULT", "manual")
    assert settings.clipboard_fallback() == "manual"
    monkeypatch.setenv("AWAKE_VOICE_CLIPBOARD_FALLBACK", "auto")
    assert settings.clipboard_fallback() == "auto"
    monkeypatch.setenv("AWAKE_VOICE_CLIPBOARD_FALLBACK", "invalid")
    with pytest.raises(settings.SettingsError):
        settings.clipboard_fallback()


def test_clipboard_expiry_setting_is_windows_only_for_desktop(monkeypatch):
    monkeypatch.setenv("AWAKE_VOICE_CLIPBOARD_FALLBACK", "auto_clear")
    monkeypatch.setattr(settings, "_IS_MACOS", True)
    with pytest.raises(settings.SettingsError, match="only on Windows"):
        settings.clipboard_fallback()
    monkeypatch.setattr(settings, "_IS_MACOS", False)
    assert settings.clipboard_fallback() == "auto_clear"
