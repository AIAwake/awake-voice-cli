"""Bounded PCM stream from the gateway to the agy loopback microphone."""

import logging
import queue
import socket
import threading
import time

import psutil

log = logging.getLogger(__name__)

MAX_BLOCK = 16_000
QUEUE_BLOCKS = 8
TAIL = bytes(12_800)  # 0.4 seconds at 16 kHz, PCM16 mono.
PEER_STATES = {psutil.CONN_ESTABLISHED, psutil.CONN_FIN_WAIT1, psutil.CONN_FIN_WAIT2}


def owns_peer(owner, peer):
    if owner is None or not owner.is_running():
        return False

    # Query the client end, with both endpoints in the opposite order from
    # the gateway's socket. The live tuple is unique among established peers.
    local = peer.getpeername()
    remote = peer.getsockname()
    for process in (owner, *owner.children(recursive=True)):
        try:
            if not process.is_running():
                continue
            matched = any(
                conn.laddr == local and conn.raddr == remote and conn.status in PEER_STATES
                for conn in process.net_connections(kind="tcp4")
            )
            if matched and process.is_running() and owner.is_running():
                return True
        except psutil.Error:
            continue
    return False


class Stream:
    def __init__(self):
        self.blocks = queue.Queue(maxsize=QUEUE_BLOCKS)
        self.ended = threading.Event()
        self.closed = threading.Event()
        self.drained = threading.Event()
        self.failed = threading.Event()
        self.socket = None
        self.sender = None

    def close(self):
        self.closed.set()
        if self.socket is not None:
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        while True:
            try:
                self.blocks.get_nowait()
            except queue.Empty:
                break

    def send(self, peer):
        while not self.closed.is_set():
            # Once ended is set, the producer has published its last block.
            ended = self.ended.is_set()
            try:
                block = self.blocks.get(timeout=0 if ended else 0.05)
            except queue.Empty:
                if not ended:
                    continue
                peer.sendall(TAIL)
                self.drained.set()
                # Keep the microphone connection open until agy or cleanup closes it.
                while not self.closed.is_set():
                    try:
                        if not peer.recv(1024):
                            return
                    except socket.timeout:
                        continue
                return
            peer.sendall(block)


class MicFeed:
    def __init__(self):
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._stream = None
        self._owner = None
        self._listener = socket.socket()
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self._listener.bind(("127.0.0.1", 0))
            self._listener.listen(4)
            self._listener.settimeout(0.1)
        except OSError:
            self._listener.close()
            raise
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def set_owner(self, pid):
        owner = psutil.Process(pid) if pid is not None else None
        with self._lock:
            self._owner = owner

    def arm(self):
        with self._lock:
            if self._stream is not None:
                raise RuntimeError("microphone already armed")
            self._stream = Stream()
            return self._stream

    def disarm(self):
        with self._lock:
            stream = self._stream
            self._stream = None
        if stream is not None:
            stream.close()
            if stream.sender is not None:
                stream.sender.join()

    def close(self):
        self._closed.set()
        self.disarm()
        self._listener.close()
        self._thread.join()

    def _accept(self):
        next_warning = 0.0
        while not self._closed.is_set():
            try:
                peer, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._admit(peer):
                now = time.monotonic()
                if now >= next_warning:
                    log.warning("Rejected microphone feed connection")
                    next_warning = now + 30
                peer.close()

    def _admit(self, peer):
        with self._lock:
            stream, owner = self._stream, self._owner
            if stream is None or stream.closed.is_set() or stream.socket is not None:
                return False
        try:
            if not owns_peer(owner, peer):
                return False
        except (OSError, psutil.Error):
            return False

        with self._lock:
            if (stream is not self._stream or owner is not self._owner
                    or stream.closed.is_set() or self._closed.is_set()):
                return False
            peer.settimeout(0.5)
            stream.socket = peer
            stream.sender = threading.Thread(target=self._send, args=(stream, peer), daemon=True)
            stream.sender.start()
            return True

    @staticmethod
    def _send(stream, peer):
        with peer:
            try:
                stream.send(peer)
            except OSError:
                if not stream.closed.is_set():
                    stream.failed.set()
