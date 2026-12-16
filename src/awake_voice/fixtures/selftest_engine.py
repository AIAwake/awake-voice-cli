"""Standalone PTY fixture for the bundled synthetic WAV smoke test."""

import os
import socket
import sys
import threading
import wave


def terminal_reader():
    if os.name != "nt":
        import tty

        tty.setraw(sys.stdin.fileno())
        return lambda: sys.stdin.read(1)

    import ctypes
    from ctypes import wintypes
    from msvcrt import get_osfhandle, getwch

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    api.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    for stream, clear, enable in ((sys.stdin, 0x0007, 0x0200), (sys.stdout, 0, 0x0004)):
        handle = get_osfhandle(stream.fileno())
        mode = wintypes.DWORD()
        if not api.GetConsoleMode(handle, ctypes.byref(mode)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not api.SetConsoleMode(handle, (mode.value & ~clear) | enable):
            raise ctypes.WinError(ctypes.get_last_error())
    return getwch


def read_key(read):
    first = read()
    if first in ("\x00", "\xe0"):
        return "dictate" if read() == "?" else ""
    if first == "\x1b" and read() == "[":
        return "dictate" if "".join(read() for _ in range(3)) == "15~" else ""
    return first


def draw(draft="", status="? for shortcuts"):
    rule = "─" * 80
    sys.stdout.write(f"\x1b[2J\x1b[H{rule}\r\n> {draft}\r\n{rule}\r\n{status}")
    sys.stdout.flush()


def read_audio(peer, expected, finished, verified):
    received = bytearray()
    try:
        while len(received) < len(expected):
            block = peer.recv(len(expected) - len(received))
            if not block:
                return
            received.extend(block)
        if received == expected:
            verified.set()
    finally:
        finished.set()


def main():
    sys.stdout.reconfigure(encoding="utf-8", newline="")
    read = terminal_reader()
    with wave.open(sys.argv[1], "rb") as wav:
        expected = wav.readframes(wav.getnframes()) + bytes(12_800)
    host, port = os.environ["ANTIGRAVITY_MIC"].rsplit(":", 1)
    if host != "127.0.0.1":
        return 1
    draw()
    if read_key(read) != "dictate":
        return 1
    with socket.create_connection((host, int(port)), timeout=10) as peer:
        finished, verified = threading.Event(), threading.Event()
        threading.Thread(target=read_audio, args=(peer, expected, finished, verified),
                         daemon=True).start()
        draw("garden quiet", "Recording")
        if read_key(read) != "dictate" or not finished.wait(3) or not verified.is_set():
            return 1
        draw("garden quiet yellow bird window")
        if read_key(read) != "\x15":
            return 1
        draw()
    # Wait for the gateway to reap this process after it clears the take.
    while read():
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
