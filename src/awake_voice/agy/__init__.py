"""Current-user Antigravity PTY and screen adapter."""
from pathlib import Path
import os
import shutil

from .screen import Screen, ScreenState

__all__ = ["Screen", "ScreenState", "resolve_executable", "spawn"]


def _resolve(command, cwd=None, path=None):
    command = os.fspath(command)
    if os.path.dirname(command) and not os.path.isabs(command) and cwd is not None:
        command = os.path.join(cwd, command)
    executable = shutil.which(command, path=path)
    if executable is None:
        raise FileNotFoundError("Requested executable is unavailable")
    return os.path.abspath(executable)


def resolve_executable(setting: str | os.PathLike | None = None) -> str:
    """Resolve an explicit executable or find agy on the current user's PATH."""
    if setting is None:
        return _resolve("agy", path=os.environ.get("PATH", os.defpath))
    return _resolve(Path(setting).expanduser().absolute())


def spawn(argv, *, cwd, env, cols, rows):
    """Start one PTY child using the supplied workspace and environment."""
    if not argv:
        raise ValueError("A PTY command is required")
    if not (1 <= cols <= 32767 and 1 <= rows <= 32767):
        raise ValueError("Invalid PTY dimensions")

    cwd = os.path.abspath(cwd)
    env = dict(env)
    path = os.pathsep.join(
        os.path.join(cwd, entry) for entry in env.get("PATH", os.defpath).split(os.pathsep)
    )
    executable = _resolve(argv[0], cwd, path)
    command = [executable, *(os.fspath(arg) for arg in argv[1:])]
    if os.name == "nt":
        from .pty_windows import ConPty as Pty
    else:
        from .pty_posix import PosixPty as Pty
    return Pty(command, cwd=cwd, env=env, cols=cols, rows=rows)
