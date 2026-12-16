"""Single current-user agy lifecycle and in-memory take state."""

import os
import queue
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .feed import MicFeed

TERMINAL = frozenset(("final", "cancelled", "error"))
DICTATE = b"\x1b[15~"
CANCEL = b"\x1b"
CLEAR = b"\x15"
CURSOR_QUERY = b"\x1b[6n"
CURSOR_REPORT = b"\x1b[1;1R"
TAKE_SECONDS = 300
MAX_AUDIO = TAKE_SECONDS * 32_000
MAX_TEXT = 16_384
TEXT_TTL = 30
TICK = 0.025


class Rejected(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Config:
    argv: tuple[str, ...]
    cwd: Path
    token: str
    port: int = 8765
    stop_event: threading.Event | None = None
    ready_timeout: float = 15
    finish_timeout: float = 12
    settle_time: float = 0.5


class Take:
    def __init__(self, stream):
        self.id = secrets.token_urlsafe(18)
        self.stream = stream
        self.started = time.monotonic()
        self.state = "starting"
        self.text = ""
        self.error = None
        self.revision = 0
        self.expires = None
        self.audio_in_flight = False
        self.audio_bytes = 0
        self.stop_at = None

    def update(self, state, text="", error=None):
        if (self.state, self.text, self.error) != (state, text, error):
            self.state, self.text, self.error = state, text, error
            self.revision += 1
        if state in TERMINAL:
            self.expires = time.monotonic() + TEXT_TTL

    def snapshot(self):
        result = {"state": self.state, "revision": self.revision, "text": self.text}
        if self.error:
            result["error"] = self.error
        return result


class Child:
    def __init__(self, pty, screen):
        self.pty = pty
        self.screen = screen
        self.chunks = queue.Queue(maxsize=16)
        self.closed = threading.Event()
        self.eof = threading.Event()
        self.query_tail = b""
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while not self.closed.is_set():
                chunk = self.pty.read_chunk()
                if not chunk:
                    break
                for offset in range(0, len(chunk), 4096):
                    block = chunk[offset:offset + 4096]
                    while not self.closed.is_set():
                        try:
                            self.chunks.put(block, timeout=0.05)
                            break
                        except queue.Full:
                            continue
        except Exception:
            pass
        finally:
            self.eof.set()

    def pump(self):
        query = False
        for _ in range(16):
            try:
                chunk = self.chunks.get_nowait()
            except queue.Empty:
                break
            self.screen.feed(chunk)
            data = self.query_tail + chunk
            query |= CURSOR_QUERY in data
            self.query_tail = data[-(len(CURSOR_QUERY) - 1):]
        return query

    def close(self):
        self.closed.set()
        self.pty.close()
        self.reader.join(timeout=1)


class Engine:
    def __init__(self, config, spawn, screen_factory):
        self.config = config
        self.spawn = spawn
        self.screen_factory = screen_factory
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.agy = "starting"
        self.take = None
        self.retired_id = None
        self.cleaning = False
        self.feed = MicFeed()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        self.closed.set()
        self.thread.join()
        self.feed.close()

    def health(self):
        with self.lock:
            return {"service": "awake-voice-phase1", "protocol": 1, "agy": self.agy}

    def _expire(self):
        if self.take and self.take.expires and time.monotonic() >= self.take.expires:
            self.retired_id = self.take.id
            self.take = None

    def _lookup(self, take_id):
        self._expire()
        if self.take and self.take.id == take_id:
            return self.take
        raise Rejected(404, "unknown_take")

    def start(self):
        with self.lock:
            self._expire()
            if self.cleaning or (self.take and self.take.state not in TERMINAL):
                raise Rejected(409, "busy")
            if self.agy == "setup_required":
                raise Rejected(503, "setup_required")
            if self.agy == "error":
                raise Rejected(503, "engine_failure")
            self.retired_id = self.take.id if self.take else self.retired_id
            self.take = Take(self.feed.arm())
            return {"id": self.take.id}

    def state(self, take_id):
        with self.lock:
            return self._lookup(take_id).snapshot()

    def control(self, take_id, action):
        with self.lock:
            if take_id == self.retired_id:
                return {}
            take = self._lookup(take_id)
            if take.state in TERMINAL:
                return {}
            if action == "cancel":
                self.cleaning = True
                take.stream.close()
                take.update("cancelled")
            elif take.stop_at is None:
                take.stop_at = time.monotonic()
                take.stream.ended.set()
                take.update("finishing", take.text)
            return {}

    def begin_audio(self, take_id):
        with self.lock:
            take = self._lookup(take_id)
            if take.audio_in_flight:
                raise Rejected(409, "busy")
            if take.stop_at is not None or take.state in TERMINAL:
                raise Rejected(409, "take_closed")
            take.audio_in_flight = True
            return take

    def audio(self, take, block):
        deadline = time.monotonic() + 2
        while True:
            with self.lock:
                if take.stop_at is not None or take.state in TERMINAL:
                    raise Rejected(409, "take_closed")
                if take.audio_bytes + len(block) > MAX_AUDIO:
                    raise Rejected(413, "limit")
                try:
                    take.stream.blocks.put_nowait(block)
                except queue.Full:
                    pass
                else:
                    take.audio_bytes += len(block)
                    return {}
            if time.monotonic() >= deadline:
                raise Rejected(429, "limit")
            self.closed.wait(TICK)

    def end_audio(self, take):
        with self.lock:
            take.audio_in_flight = False

    def _transition(self, take, state, text="", error=None):
        with self.lock:
            if take.state not in TERMINAL:
                if take.stop_at is not None and state == "recording":
                    state = "finishing"
                if state in TERMINAL:
                    self.cleaning = True
                take.update(state, text, error)

    def _launch(self):
        screen = self.screen_factory()
        env = os.environ.copy()
        env["ANTIGRAVITY_MIC"] = f"127.0.0.1:{self.feed.port}"
        pty = self.spawn(self.config.argv, cwd=self.config.cwd, env=env, cols=120, rows=30)
        try:
            self.feed.set_owner(pty.pid)
            return Child(pty, screen)
        except Exception:
            pty.close()
            raise

    def _clear_prompt(self, child):
        child.pty.write(CLEAR)
        deadline = time.monotonic() + 1
        while not self.closed.is_set() and time.monotonic() < deadline:
            query = child.pump()
            screen = child.screen.state
            if screen.setup_blocked or child.eof.is_set() or child.pty.poll() is not None:
                return False
            if query:
                child.pty.write(CURSOR_REPORT)
            if screen.ready and not (screen.draft or screen.recording or screen.finishing or screen.connecting):
                return True
            self.closed.wait(TICK)
        return False

    def _drive(self, child):
        ready_at = time.monotonic() + self.config.ready_timeout
        current = None
        stop_sent = False
        saw_recording = False
        stable_since = None
        last_text = None
        while not self.closed.is_set():
            query = child.pump()
            screen = child.screen.state
            if screen.setup_blocked:
                return "setup_required"
            if screen.dictation_unavailable:
                return "engine_failure"
            if child.eof.is_set() or child.pty.poll() is not None:
                return "engine_failure"
            if query:
                child.pty.write(CURSOR_REPORT)
            now = time.monotonic()
            with self.lock:
                self._expire()
                take = self.take
                if take and take.state in TERMINAL and not self.cleaning:
                    take = None
                if screen.ready:
                    self.agy = "ready"
                ready = self.agy == "ready"
                cancelled = take is not None and take.state == "cancelled"
                stopping = take.stop_at if take else None
            if cancelled:
                if current is take:
                    child.pty.write(CANCEL)
                return None
            if not ready and now >= ready_at:
                return "engine_failure"
            if ready and take:
                if take.stream.failed.is_set() or screen.mic_failed:
                    return "engine_failure"
                if now - take.started > TAKE_SECONDS and stopping is None:
                    return "limit"
                if current is None:
                    child.pty.write(DICTATE)
                    current = take
                text = screen.draft.strip()
                if len(text) > MAX_TEXT:
                    return "limit"
                saw_recording |= screen.recording or bool(text)
                if screen.recording or text:
                    self._transition(take, "recording", text)
                if stopping is not None:
                    if not take.audio_bytes or screen.no_speech:
                        return "no_speech"
                    if now - stopping > self.config.finish_timeout:
                        return "engine_failure"
                    if stop_sent:
                        if (not screen.ready or screen.recording or screen.finishing
                                or screen.connecting or text != last_text):
                            stable_since = now
                        elif now - stable_since >= self.config.settle_time:
                            if text:
                                self._transition(take, "final", text)
                                self.feed.disarm()
                                if not self._clear_prompt(child):
                                    if child.screen.state.setup_blocked:
                                        return "setup_required"
                                    return None
                                with self.lock:
                                    self.cleaning = False
                                current = None
                                stop_sent = saw_recording = False
                                stable_since = last_text = None
                                continue
                    elif saw_recording and take.stream.drained.is_set():
                        child.pty.write(DICTATE)
                        stop_sent = True
                        stable_since = now
                    last_text = text
            self.closed.wait(TICK)
        return None

    def _run(self):
        while not self.closed.is_set():
            child = None
            try:
                child = self._launch()
                failure = self._drive(child)
            except Exception:
                failure = "engine_failure"
            with self.lock:
                self.agy = "error" if failure == "engine_failure" else "starting"
                if failure == "setup_required":
                    self.agy = failure
                self.cleaning = True
                if self.take and self.take.state not in TERMINAL:
                    self.take.update("error", error=failure or "engine_failure")
            self.feed.disarm()
            self.feed.set_owner(None)
            if child is not None:
                try:
                    child.close()
                except Exception:
                    # A failed reap cannot safely be followed by another launch.
                    with self.lock:
                        self.agy = "error"
                        self.cleaning = False
                    return
            with self.lock:
                self.cleaning = False
            if failure == "setup_required":
                return
            if failure == "engine_failure":
                if self.closed.wait(0.5):
                    return
                with self.lock:
                    self.agy = "starting"
