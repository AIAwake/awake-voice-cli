"""Installed command-line entry points for Awake Voice."""

from __future__ import annotations

import argparse
import errno
import importlib
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import wave
from contextlib import contextmanager, suppress
from importlib.resources import as_file, files
from tempfile import TemporaryDirectory

from . import __version__, settings

INSTANCE_ID = re.compile(r"[0-9a-f]{32}")
POLL = 0.05
ENGINE_STATES = {"starting", "ready", "setup_required", "error"}


class CliError(RuntimeError):
    """A safe, user-facing diagnostic."""


def parser():
    command = argparse.ArgumentParser(prog="awake-voice", description=__doc__)
    command.add_argument("--version", action="version", version=__version__)
    sub = command.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="Initialize private state and an app token")
    start = sub.add_parser("start", help="Start dictation or a headless engine")
    start.add_argument("--foreground", action="store_true", help="Keep the engine attached")
    start.add_argument("--engine-only", action="store_true", help="Skip desktop dictation")
    sub.add_parser("stop", help="Request orderly shutdown for this state directory")
    sub.add_parser("status", help="Report instance and engine state")
    doctor = sub.add_parser("doctor", help="Check engine, audio and desktop prerequisites")
    check = doctor.add_mutually_exclusive_group()
    check.add_argument("--engine-only", action="store_true", help="Skip desktop checks")
    check.add_argument("--offline", action="store_true", help="Check bundled files without agy or audio hardware")
    test = sub.add_parser("selftest", help="Verify the engine or preview synthetic desktop dictation")
    target = test.add_mutually_exclusive_group()
    target.add_argument("--backup", action="store_true", help="Test the configured SSH backup")
    target.add_argument("--offline", action="store_true", help="Test the bundled engine without agy")
    test.add_argument("--desktop", action="store_true", help="Use the real hotkey with --offline")
    return command


@contextmanager
def _lock(config):
    """A process-held local file lock. The lock file is never unlinked."""
    with (config.state_dir / "instance.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            yield False
        else:
            yield True


def _instance(config):
    if config.state_dir.exists():
        with _lock(config) as acquired:
            if not acquired:
                try:
                    identity = (config.state_dir / "instance").read_text(encoding="ascii")
                except FileNotFoundError:
                    return None
                if INSTANCE_ID.fullmatch(identity):
                    return identity
    return None


def _stop(config):
    identity = _instance(config)
    if identity is None:
        print("instance=stopped")
        return 0
    request = config.state_dir / f"stop-{identity}"
    request.touch(mode=0o600)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _instance(config) != identity:
            request.unlink(missing_ok=True)
            print("instance=stopped")
            return 0
        time.sleep(POLL)
    raise CliError("Shutdown is pending.")


def _desktop():
    if sys.platform == "win32":
        platform = "windows"
    elif sys.platform == "darwin":
        platform = "macos"
    else:
        raise CliError("Desktop dictation requires Windows or macOS. Use --engine-only.")
    try:
        return importlib.import_module(f".typer.{platform}", __package__)
    except ImportError:
        raise CliError("Install Awake Voice with the desktop extra.") from None


def _foreground(config, engine_only, identity):
    from .gateway import Config, serve

    with _lock(config) as acquired:
        if not acquired:
            raise CliError("An instance already owns this state directory.")
        record = config.state_dir / "instance"
        temporary = config.state_dir / f".instance-{identity}"
        request = config.state_dir / f"stop-{identity}"
        stopped = threading.Event()

        def on_signal(_number, _frame):
            stopped.set()

        def watch():
            while not stopped.wait(POLL):
                if request.exists():
                    stopped.set()
            if adapter is not None:
                adapter.stop()

        engine = Config(argv=(config.agy,), cwd=config.workspace,
                        token=settings.read_token(config.token_path), port=config.port,
                        stop_event=stopped)
        adapter = None
        typer = None
        if not engine_only:
            typer = _typer_config(config)
            adapter = _desktop().create()
        previous = {number: signal.signal(number, on_signal)
                    for number in (signal.SIGINT, signal.SIGTERM)}
        watcher = threading.Thread(target=watch)
        try:
            temporary.write_text(identity, encoding="ascii")
            temporary.replace(record)
            watcher.start()
            if adapter is None:
                serve(engine)
            else:
                _run_desktop(engine, typer, adapter, config, serve, stopped)
        finally:
            stopped.set()
            if watcher.ident is not None:
                watcher.join()
            for number, handler in previous.items():
                signal.signal(number, handler)
            request.unlink(missing_ok=True)
            temporary.unlink(missing_ok=True)
            record.unlink(missing_ok=True)


def _run_desktop(engine, typer, adapter, config, serve, stopped):
    from .typer import core

    failed = threading.Event()

    def run_engine():
        try:
            serve(engine)
        except Exception:
            failed.set()
        finally:
            stopped.set()

    worker = threading.Thread(target=run_engine, name="voice-engine")
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while not stopped.is_set() and time.monotonic() < deadline:
            if _engine_state(config) != "unreachable":
                core.run(typer, adapter)
                break
            stopped.wait(POLL)
        else:
            if not stopped.is_set():
                raise CliError("Engine listener did not start.")
    finally:
        stopped.set()
        worker.join()
    if failed.is_set():
        raise CliError("Engine failed.")


def _start(config, args):
    if not args.engine_only:
        desktop = _desktop()
    if config.agy is None:
        raise CliError("Antigravity CLI is missing. Install agy and put it on PATH.")
    if not args.engine_only and sys.platform == "darwin":
        permissions = desktop.permissions()
        if any(permissions[name] != "granted" for name in ("accessibility", "input_monitoring")):
            raise CliError("Enable Accessibility and Input Monitoring for the dictation process "
                           "in System Settings > Privacy & Security, then run start again.")
    config.initialize()
    identity = os.environ.pop("_AWAKE_VOICE_INSTANCE", None) or secrets.token_hex(16)
    if not INSTANCE_ID.fullmatch(identity):
        raise CliError("Invalid instance identity.")
    if args.foreground or not args.engine_only:
        _foreground(config, args.engine_only, identity)
        return 0
    environment = dict(os.environ, _AWAKE_VOICE_INSTANCE=identity)
    kwargs = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
              if os.name == "nt" else {"start_new_session": True})
    process = subprocess.Popen(
        [sys.executable, "-m", "awake_voice.cli", "start", "--foreground", "--engine-only"],
        env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **kwargs,
    )
    deadline = time.monotonic() + 10
    while process.poll() is None and time.monotonic() < deadline:
        if _instance(config) == identity and _engine_state(config) != "unreachable":
            print("instance=running")
            return 0
        time.sleep(POLL)
    if _instance(config) == identity:
        (config.state_dir / f"stop-{identity}").touch(mode=0o600)
    raise CliError("Engine did not start. Run start --foreground --engine-only for diagnostics.")


def _typer_config(config):
    result = {"gateway_url": config.url, "token": settings.read_token(config.token_path),
              "clipboard_fallback": settings.clipboard_fallback(),
              "mic_device": settings.mic_input(), "mic_status_path": config.state_dir / "mic-status.json"}
    backup = config.backup()
    if backup is not None:
        result["backup_url"], result["backup_token"], result["backup_host_port"] = backup
    return result


def _client(config, *, backup=False, timeout=None):
    from .typer.client import BACKUP_TIMEOUT, GatewayClient

    if backup:
        target = config.backup()
        if target is None:
            raise CliError("No SSH backup is configured.")
        url, token, host_port = target
        return GatewayClient(url, token, timeout=BACKUP_TIMEOUT if timeout is None else timeout,
                             host_port=host_port)
    return GatewayClient(config.url, settings.read_token(config.token_path),
                         timeout=2 if timeout is None else timeout)


def _engine_state(config):
    from .typer.client import GatewayError

    try:
        health = _client(config, timeout=0.5).health()
    except (GatewayError, settings.SettingsError):
        return "unreachable"
    if health.get("service") != "awake-voice-phase1" or health.get("protocol") != 1:
        return "unreachable"
    agy = health.get("agy")
    return agy if isinstance(agy, str) and agy in ENGINE_STATES else "unknown"


def _doctor(config, engine_only):
    print("agy=" + ("installed" if config.agy else "missing"))
    engine = _engine_state(config)
    print(f"engine={engine}")
    healthy = bool(config.agy) and engine == "ready"
    if engine_only:
        return 0 if healthy else 1

    desktop = _desktop()
    device = settings.mic_input()
    try:
        from .typer.audio import has_input

        available = has_input(device) if device else has_input()
    except (ImportError, OSError, RuntimeError):
        available = False
    empty = settings.mic_capture_status(config.state_dir / "mic-status.json", device) == "no_frames"
    print("audio=" + ("no_frames" if available and empty else "available" if available else "unavailable"))
    if device:
        print(f"microphone={device[0]} [{device[1]}]")
    if empty:
        print("The last take received 0 bytes from the microphone. Reconnect the selected input or hold "
              "the key until the waveform responds, then try again.")
    if not available:
        print("No usable microphone opened. Connect or enable the selected input, then run doctor again.")
    available = available and not empty
    if sys.platform == "darwin":
        try:
            permissions = desktop.permissions()
        except (ImportError, OSError, RuntimeError):
            permissions = {}
        for name in ("accessibility", "input_monitoring", "microphone"):
            state = permissions.get(name)
            if state not in ("granted", "denied", "restricted", "not_determined"):
                state = "unknown"
            print(f"{name}={state}")
            healthy &= state == "granted"
    else:
        print("desktop_permissions=interactive_session_required")
        print("microphone_permission=check_windows_privacy_settings")
    return 0 if healthy and available else 1


def _offline_doctor():
    fixture = files(__package__).joinpath("fixtures")
    try:
        with fixture.joinpath("selftest.wav").open("rb") as source, wave.open(source, "rb") as speech:
            wav_ready = (
                speech.getnchannels() == 1
                and speech.getsampwidth() == 2
                and speech.getframerate() == 16_000
                and speech.getnframes() > 0
            )
    except (OSError, EOFError, wave.Error):
        wav_ready = False
    engine_ready = fixture.joinpath("selftest_engine.py").is_file()
    print("fixture_wav=" + ("ready" if wav_ready else "invalid_or_missing"))
    print("fixture_engine=" + ("ready" if engine_ready else "missing"))
    return 0 if wav_ready and engine_ready else 1


EXPECTED_WORDS = ("garden", "quiet", "yellow", "bird", "window")


def _selftest(gateway, backup=False):
    from .typer.client import BACKUP_AUDIO_BYTES, GatewayError

    begin = time.monotonic()
    partial_ms = None
    chunks = 0
    stage = request = "health"
    take = None
    final = False
    try:
        health = gateway.health()
        if (health.get("service"), health.get("protocol"), health.get("agy")) != (
            "awake-voice-phase1", 1, "ready"
        ):
            raise CliError("engine_not_ready")
        stage = request = "start"
        take = gateway.start()
        stage = "audio"
        request = "wav"
        block_frames = BACKUP_AUDIO_BYTES // 2 if backup else 800
        frames_sent = 0
        with files(__package__).joinpath("fixtures", "selftest.wav").open("rb") as source:
            with wave.open(source, "rb") as speech:
                if (speech.getnchannels(), speech.getsampwidth(), speech.getframerate()) != (
                    1, 2, 16000
                ):
                    raise CliError("invalid_wav")
                stream_begin = time.monotonic()
                while pcm := speech.readframes(block_frames):
                    request = "audio"
                    gateway.audio(take, pcm)
                    chunks += 1
                    frames_sent += len(pcm) // 2
                    request = "state"
                    state = gateway.state(take)
                    if state.state in {"starting", "recording"} and state.text.strip():
                        if partial_ms is None:
                            partial_ms = round((time.monotonic() - begin) * 1000)
                    elif state.state not in {"starting", "recording"}:
                        raise CliError("unexpected_take_state")
                    time.sleep(max(0, stream_begin + frames_sent / 16_000 - time.monotonic()))
                    request = "wav"
        stage = "finish"
        request = "stop"
        gateway.stop(take)
        request = "state"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            state = gateway.state(take)
            if state.state == "final":
                final = True
                break
            if state.state == "cancelled":
                raise CliError("take_cancelled")
            time.sleep(POLL)
        if not final:
            raise CliError("final_timeout")
        stage = request = "validate"
        words = re.findall(r"[a-z]+", state.text.casefold())
        ordered = iter(words)
        matched = sum(word in ordered for word in EXPECTED_WORDS)
        if partial_ms is None or matched != len(EXPECTED_WORDS):
            raise CliError("partial_or_expected_words_missing")
        print(f"stage=complete chunks={chunks} words={len(words)} matched={matched} "
              f"partial_ms={partial_ms} total_ms={round((time.monotonic() - begin) * 1000)}")
        return 0
    except (CliError, GatewayError, OSError, wave.Error) as exc:
        if isinstance(exc, GatewayError):
            reason = exc.code
        elif isinstance(exc, CliError):
            reason = str(exc)
        else:
            reason = "invalid_wav" if isinstance(exc, wave.Error) else "wav_unavailable"
        print(f"stage={stage} result=failed request={request} reason={reason} chunks={chunks} "
              f"total_ms={round((time.monotonic() - begin) * 1000)}")
        return 1
    finally:
        if take is not None and not final:
            with suppress(GatewayError):
                gateway.cancel(take)



def _offline_selftest(desktop=False):
    from .agy import Screen, spawn
    from .gateway import Config, GatewayServer
    from .typer.client import GatewayClient

    fixture = files(__package__).joinpath("fixtures")
    token = secrets.token_urlsafe(32)
    with (TemporaryDirectory(prefix="awake-voice-selftest-") as workspace,
          as_file(fixture.joinpath("selftest_engine.py")) as fake,
          as_file(fixture.joinpath("selftest.wav")) as wav):
        config = Config((sys.executable, "-I", str(fake), str(wav)), workspace, token, port=0)
        adapter = _desktop().create() if desktop else None
        with GatewayServer(config, spawn, Screen) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": POLL})
            worker.start()
            try:
                deadline = time.monotonic() + config.ready_timeout
                while server.engine.health()["agy"] == "starting" and time.monotonic() < deadline:
                    time.sleep(POLL)
                url = f"http://127.0.0.1:{server.server_port}"
                print("engine=offline_fixture", flush=True)
                if adapter is not None:
                    if server.engine.health()["agy"] != "ready":
                        raise CliError("The bundled engine did not become ready.")
                    return _offline_desktop(url, token, adapter, wav)
                return _selftest(GatewayClient(url, token))
            finally:
                server.shutdown()
                worker.join()

def _offline_desktop(url, token, adapter, wav):
    from .fixtures_audio import FixtureSource
    from .typer import core

    def stop(_number, _frame):
        adapter.stop()

    key = settings.windows_hotkey() if sys.platform == "win32" else "F2"
    previous = {number: signal.signal(number, stop)
                for number in (signal.SIGINT, signal.SIGTERM)}
    config = {
        "gateway_url": url,
        "token": token,
        "clipboard_fallback": settings.clipboard_fallback(),
        "source_factory": lambda on_frame, on_error: FixtureSource(wav, on_frame, on_error),
    }
    try:
        print(f"Focus a blank test field. Hold {key} for six seconds, then release. "
              "Press Ctrl-C in this terminal to exit.", flush=True)
        core.run(config, adapter)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 0


def main(argv=None):
    command = parser()
    args = command.parse_args(argv)
    if args.command == "selftest" and args.desktop and not args.offline:
        command.error("--desktop requires --offline")

    if args.command == "start" and os.environ.get("AWAKE_VOICE_DIAGNOSTICS") == "1":
        logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.command == "selftest" and args.offline:
            return _offline_selftest(args.desktop)
        if args.command == "doctor" and args.offline:
            return _offline_doctor()
        config = settings.load()
        config.verify_existing()
        if args.command == "install":
            config.initialize()
            print("install=ready")
        elif args.command == "start":
            return _start(config, args)
        elif args.command == "stop":
            return _stop(config)
        elif args.command == "status":
            print("instance=" + ("running" if _instance(config) else "stopped"))
            print(f"engine={_engine_state(config)}")
        elif args.command == "doctor":
            return _doctor(config, args.engine_only)
        elif args.command == "selftest":
            return _selftest(_client(config, backup=args.backup), args.backup)
        return 0
    except (CliError, settings.SettingsError) as exc:
        print(exc, file=sys.stderr)
    except ImportError:
        print("Required Awake Voice components are unavailable.", file=sys.stderr)
    except (OSError, RuntimeError, ValueError) as exc:
        if args.command == "start" and getattr(exc, "winerror", None) == 1409:
            key = settings.windows_hotkey()
            print(f"{key} is already registered. Set AWAKE_VOICE_HOTKEY to an unused "
                  "function key from F1 through F11 and run start again.", file=sys.stderr)
        else:
            print("Awake Voice could not complete the command.", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
