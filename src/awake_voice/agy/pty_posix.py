"""POSIX PTY with a controlling terminal and an owned child process."""
import errno
import fcntl
import os
import select
import struct
import subprocess
import sys
import termios
from threading import Lock

# Set up the controlling terminal in a fresh interpreter. A preexec_fn
# would run after fork in a potentially multithreaded gateway process.
_LAUNCH = """
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
os.execv(sys.argv[1], sys.argv[1:])
"""


class PosixPty:
    def __init__(self, argv, *, cwd, env, cols, rows):
        self._lock = Lock()
        self._close_lock = Lock()
        master, slave = os.openpty()
        try:
            os.set_blocking(master, False)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            env.setdefault("TERM", "xterm-256color")
            self._process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _LAUNCH, *argv],
                stdin=slave, stdout=slave, stderr=slave,
                cwd=cwd, env=env, start_new_session=True,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self._fd = master

    @property
    def pid(self):
        return self._process.pid

    def _wait(self, fd, *, writing=False):
        # poll supports descriptors beyond select()'s FD_SETSIZE.
        poller = select.poll()
        poller.register(fd, select.POLLOUT if writing else select.POLLIN)
        return bool(poller.poll(50))

    def read_chunk(self) -> bytes:
        while self._fd is not None:
            with self._lock:
                fd = self._fd
                if fd is None:
                    break
                try:
                    return os.read(fd, 8192)
                except BlockingIOError:
                    pass
                except OSError as exc:
                    # Linux reports EIO when the last slave handle closes.
                    if exc.errno == errno.EIO:
                        return b""
                    raise
            if not self._wait(fd) and self.poll() is not None:
                break
        return b""

    def write(self, data: bytes) -> None:
        remaining = memoryview(data)
        while remaining:
            with self._lock:
                fd = self._fd
                if fd is None or self.poll() is not None:
                    raise BrokenPipeError("PTY has closed")
                try:
                    remaining = remaining[os.write(fd, remaining):]
                    continue
                except BlockingIOError:
                    pass
            self._wait(fd, writing=True)

    def poll(self) -> int | None:
        return self._process.poll()

    def close(self) -> None:
        with self._close_lock:
            with self._lock:
                if self._fd is not None:
                    os.close(self._fd)
                    self._fd = None
            if self.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait()
