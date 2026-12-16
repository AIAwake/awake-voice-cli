"""PTY-driven fake that never performs setup, sign-in, or networking."""
import os
from pathlib import Path
import sys
import time

RULE = "─" * 80


def draw(draft="", status="? for shortcuts"):
    frame = f"\x1b[2J\x1b[H{RULE}\r\n> {draft}\r\n{RULE}\r\n{status}"
    sys.stdout.write(frame)
    sys.stdout.flush()


def configure_windows_console():
    import ctypes
    from ctypes import wintypes
    from msvcrt import get_osfhandle

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    api.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    stdout = get_osfhandle(sys.stdout.fileno())
    mode = wintypes.DWORD()
    if not api.GetConsoleMode(stdout, ctypes.byref(mode)):
        raise ctypes.WinError(ctypes.get_last_error())
    enable_virtual_terminal_processing = 0x0004
    if not api.SetConsoleMode(stdout, mode.value | enable_virtual_terminal_processing):
        raise ctypes.WinError(ctypes.get_last_error())


def run():
    sys.stdout.reconfigure(encoding="utf-8", newline="")

    mode = sys.argv[1]
    if mode == "exit":
        print("exit marker", end="", flush=True)
        return 7
    if mode == "setup":
        print("Terms of Service\r\nSign in to continue", end="", flush=True)
        time.sleep(60)
        return 1
    if not (sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()):
        return 2
    if Path.cwd().name != "isolated workspace" or list(Path.cwd().iterdir()):
        return 3
    if os.environ.get("ANTIGRAVITY_MIC") != "127.0.0.1:54678":
        return 4

    if os.name == "nt":
        from msvcrt import getwch

        configure_windows_console()
        read_key = getwch
    else:
        import tty

        tty.setraw(sys.stdin.fileno())
        read_key = lambda: sys.stdin.read(1)

    draw()
    if read_key() != "r":
        return 5
    draw("café", "Recording…")
    if read_key() != "s":
        return 6
    draw("café", "Finishing up…")
    # Wait for the harness before drawing the next frame.
    if read_key() != "f":
        return 8
    draw("café au lait")
    time.sleep(60)
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
