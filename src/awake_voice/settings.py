"""Local install settings shared by the CLI entry points."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
CLIPBOARD_FALLBACK_DEFAULT = "manual"
_IS_MACOS = sys.platform == "darwin"
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~+/-]{16,256}={0,2}")


class SettingsError(ValueError):
    """An invalid or incomplete installation setting."""



def windows_hotkey() -> str:
    key = os.environ.get("AWAKE_VOICE_HOTKEY", "F2").strip().upper()
    if not re.fullmatch(r"F(?:[1-9]|10|11)", key):
        raise SettingsError("AWAKE_VOICE_HOTKEY must be a function key from F1 through F11.")
    return key

def validate_clipboard_fallback(mode: str, *, macos: bool) -> str:
    if mode not in {"auto", "auto_clear", "manual"}:
        raise SettingsError("AWAKE_VOICE_CLIPBOARD_FALLBACK must be auto, auto_clear, or manual.")
    if macos and mode == "auto_clear":
        raise SettingsError("Clipboard auto_clear is available only on Windows. Use auto or manual on macOS.")
    return mode


def clipboard_fallback() -> str:
    return validate_clipboard_fallback(
        os.environ.get("AWAKE_VOICE_CLIPBOARD_FALLBACK", CLIPBOARD_FALLBACK_DEFAULT), macos=_IS_MACOS,
    )


def mic_input() -> tuple[str, str] | None:
    name = os.environ.get("AWAKE_VOICE_MIC_NAME", "").strip()
    host = os.environ.get("AWAKE_VOICE_MIC_HOST_API", "").strip()
    if not name and not host:
        return None
    if not name or not host:
        raise SettingsError("Set both AWAKE_VOICE_MIC_NAME and AWAKE_VOICE_MIC_HOST_API.")
    return name, host


def mic_capture_status(path: Path, device) -> str | None:
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if receipt.get("device") == (list(device) if device else None):
            return receipt.get("status")
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _port(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise SettingsError("Port must be between 1 and 65535.")
    return int(value)


def _state_dir() -> Path:
    override = os.environ.get("AWAKE_VOICE_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        default = Path.home() / "AppData" / "Local"
        return Path(os.environ.get("LOCALAPPDATA", default)) / "Awake Voice" / "Phase 1"
    default = Path.home() / ".local" / "state"
    return Path(os.environ.get("XDG_STATE_HOME", default)) / "awake-voice-phase1"


def _verify_directory(path: Path) -> None:
    try:
        if _IS_MACOS:
            from ._macos_acl import verify
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise PermissionError
                verify(fd)
            finally:
                os.close(fd)
            return
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PermissionError
        if os.name == "posix":
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError
        else:
            from ._windows_acl import verify_directory
            verify_directory(path)
    except FileNotFoundError:
        raise
    except OSError:
        raise SettingsError("State and workspace directories must be private and owned by your user.") from None


def _make_private_directory(path: Path) -> None:
    if os.name == "nt":
        from ._windows_acl import make_private_directory
        make_private_directory(path)
    elif _IS_MACOS:
        from ._macos_acl import make_directory
        make_directory(path)
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _verify_directory(path)


def read_token(path: Path) -> str:
    try:
        if os.name == "posix":
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), encoding="ascii") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077):
                    raise SettingsError("App token must be a private regular file owned by your user.")
                if _IS_MACOS:
                    from ._macos_acl import verify
                    try:
                        verify(stream.fileno())
                    except OSError:
                        raise SettingsError("App token must have a private owner-only ACL.") from None
                token = stream.read().strip()
        else:
            from ._windows_acl import verify_file
            with path.open(encoding="ascii") as stream:
                try:
                    verify_file(stream)
                except OSError:
                    raise SettingsError("App token must have a private user and SYSTEM ACL.") from None
                token = stream.read().strip()
    except (OSError, UnicodeError):
        raise SettingsError("App token file is missing or unreadable.") from None
    if not TOKEN_PATTERN.fullmatch(token):
        raise SettingsError("App token file contains an invalid token.")
    return token


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    port: int
    workspace: Path
    agy: str | None

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}"

    @property
    def token_path(self) -> Path:
        return self.state_dir / "token"

    def initialize(self) -> None:
        _make_private_directory(self.state_dir)
        _make_private_directory(self.workspace)
        # Publish the complete token atomically and keep an existing install's
        # token when install is retried or concurrent.
        temporary = self.state_dir / f".token-{secrets.token_hex(16)}"
        try:
            if os.name == "nt":
                from ._windows_acl import open_new_private_file
                fd = open_new_private_file(temporary)
            elif _IS_MACOS:
                from ._macos_acl import open_new_file
                fd = open_new_file(temporary)
            else:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(secrets.token_urlsafe(32) + "\n")
            try:
                os.link(temporary, self.token_path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
        read_token(self.token_path)

    def verify_existing(self) -> None:
        for directory in {self.state_dir, self.workspace}:
            try:
                _verify_directory(directory)
            except FileNotFoundError:
                continue

    def backup(self) -> tuple[str, str, int | None] | None:
        url = os.environ.get("AWAKE_VOICE_BACKUP_URL")
        token_file = os.environ.get("AWAKE_VOICE_BACKUP_TOKEN_FILE")
        host_port = os.environ.get("AWAKE_VOICE_BACKUP_HOST_PORT")
        if not url and not token_file and not host_port:
            return None
        match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", url or "")
        if not match or not token_file:
            raise SettingsError("Backup requires a loopback HTTP URL and an app token file.")
        port = _port(match[1])
        token = read_token(Path(token_file).expanduser())
        if port == self.port or secrets.compare_digest(token, read_token(self.token_path)):
            raise SettingsError("Backup requires a distinct port and app token.")
        return f"http://{LOOPBACK}:{port}", token, _port(host_port) if host_port else None


def load() -> Settings:
    state = _state_dir()
    workspace = os.environ.get("AWAKE_VOICE_WORKSPACE")
    agy = shutil.which(os.path.expanduser(os.environ.get("AWAKE_VOICE_AGY", "agy")))
    return Settings(
        state_dir=state,
        port=_port(os.environ.get("AWAKE_VOICE_PORT", str(DEFAULT_PORT))),
        workspace=Path(workspace).expanduser().resolve() if workspace else state / "workspace",
        agy=os.path.abspath(agy) if agy else None,
    )
