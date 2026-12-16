"""Hold F2 to stream audio, release to deliver, or press Escape to cancel."""

from array import array
from collections import deque
from contextlib import suppress
import logging
from math import log10
import threading
import time

from ..settings import CLIPBOARD_FALLBACK_DEFAULT
from .audio import MicSource, RATE
from .client import BACKUP_AUDIO_BYTES, BACKUP_TIMEOUT, GatewayClient, GatewayError

POLL_PERIOD = 0.05
START_TIMEOUT = 20.0
FINAL_TIMEOUT = 30.0
REPLAY_BYTES = 30 * RATE * 2
PENDING_BYTES = 30 * RATE * 2
log = logging.getLogger(__name__)


class _Cancelled(Exception):
    pass


class _Take:
    """A single delivery generation. Network state belongs to its worker."""

    def __init__(self, adapter, target, source_factory, primary, backup, clipboard_fallback):
        self.adapter = adapter
        self.feedback = getattr(adapter, "feedback", None)
        self._level = getattr(adapter, "set_level", None)
        self._capture_allowed = getattr(adapter, "capture_allowed", None)
        self.target = target
        self.primary = primary
        self.backup = backup
        self._clipboard_fallback = clipboard_fallback
        self._awaiting_copy = False
        self._copy_requested = False
        self._condition = threading.Condition()
        self._capture_stop = threading.Event()
        self._pending = deque()
        self._pending_bytes = 0
        self._total_bytes = 0
        self._peak = 0
        self._error = None
        self._released = False
        self._cancelled = False
        self._capture_done = False
        self._source = source_factory(self._frame, self._audio_error)
        self._capture = threading.Thread(target=self._record, name="typer-capture")
        self.worker = threading.Thread(target=self._run, name="typer-take")

    def _frame(self, pcm):
        if not pcm or (self._capture_allowed is not None and not self._capture_allowed()):
            return
        with self._condition:
            if self._released or self._cancelled or self._error:
                return
            if self._pending_bytes + len(pcm) > PENDING_BYTES:
                self._error = "audio_backlog"
                self._capture_stop.set()
            else:
                self._pending.append(pcm)
                self._pending_bytes += len(pcm)
                self._total_bytes += len(pcm)
                if self._level is not None or log.isEnabledFor(logging.INFO):
                    peak = max(map(abs, array("h", pcm)), default=0)
                    self._peak = max(self._peak, peak)
                    if self._level is not None:
                        self._level(20 * log10(max(1, peak) / 32768))
            self._condition.notify()

    def _audio_error(self, code):
        with self._condition:
            if not self._released and not self._cancelled:
                self._error = code
                self._capture_stop.set()
                self._condition.notify()

    def _record(self):
        try:
            if not self._capture_stop.is_set():
                self._source.start()
                self._capture_stop.wait()
        except (OSError, RuntimeError):
            self._audio_error("capture_failed")
        finally:
            try:
                self._source.stop()
            finally:
                with self._condition:
                    self._capture_done = True
                    self._condition.notify()

    def release(self):
        with self._condition:
            self._released = True
            self._capture_stop.set()
            self._condition.notify()

    def cancel(self):
        with self._condition:
            self._cancelled = True
            self._capture_stop.set()
            self._condition.notify()

    def _check(self):
        if self._cancelled:
            raise _Cancelled
        if self._error:
            raise GatewayError(self._error)

    def _can_replay(self):
        with self._condition:
            self._check()
            return self._total_bytes <= REPLAY_BYTES

    def _next_audio(self, replay, batch):
        # Keep replay frames ahead of newly captured frames, without holding the lock for HTTP.
        frames = []
        size = 0
        while replay or self._pending:
            source = replay if replay else self._pending
            if frames and size + len(source[0]) > batch:
                break
            frame = source.popleft()
            if source is self._pending:
                self._pending_bytes -= len(frame)
            frames.append(frame)
            size += len(frame)
        return b"".join(frames) if frames else None

    def _exchange(self, gateway, replay, *, on_backup=False):
        take_id = None
        terminal = False
        try:
            with self._condition:
                self._check()
                if on_backup and self._total_bytes > REPLAY_BYTES:
                    raise GatewayError("replay_limit")
            take_id = gateway.start()
            log.info("take_started backup=%d", on_backup)
            next_poll = 0
            start_deadline = time.monotonic() + START_TIMEOUT
            recording = False
            revision = -1
            stop_deadline = None
            to_replay = deque(replay) if on_backup else deque()
            batch = BACKUP_AUDIO_BYTES if on_backup else 0
            while True:
                now = time.monotonic()
                with self._condition:
                    self._check()
                if not recording and stop_deadline is None and now >= start_deadline:
                    raise GatewayError("start_timeout", retry_on_backup=True)
                if stop_deadline is not None and now >= stop_deadline:
                    raise GatewayError("final_timeout", retry_on_backup=True)
                if now >= next_poll:
                    state = gateway.state(take_id)
                    next_poll = now + POLL_PERIOD
                    with self._condition:
                        self._check()
                        if state.revision < revision:
                            continue
                        if state.state == "cancelled":
                            terminal = True
                            raise _Cancelled
                        if state.state == "final":
                            terminal = True
                            if stop_deadline is None:
                                raise GatewayError("unexpected_final")
                            log.info("take_final chars=%d", len(state.text))
                            return state.text
                        if state.revision > revision and (state.text or revision >= 0):
                            if state.text:
                                log.info("take_partial chars=%d", len(state.text))
                            self.adapter.preview(state.text)
                        revision = state.revision
                        recording |= state.state == "recording"

                # Let a cold gateway arm its microphone before filling its queue.
                with self._condition:
                    self._check()
                    if not recording and not (
                        self._capture_done and self._released and not self._total_bytes
                        and not replay and stop_deadline is None
                    ):
                        self._condition.wait(max(0, next_poll - time.monotonic()))
                        continue

                with self._condition:
                    self._check()
                    pcm = self._next_audio(to_replay, batch)
                    if pcm is None:
                        if self._capture_done and self._released and stop_deadline is None:
                            if not self._total_bytes:
                                raise GatewayError("no_audio")
                            stop_deadline = time.monotonic() + FINAL_TIMEOUT
                        else:
                            self._condition.wait(max(0, next_poll - time.monotonic()))
                            continue
                if pcm is None:
                    if self.feedback is not None:
                        self.feedback("finishing")
                    gateway.stop(take_id)
                    continue

                # Audio requests run outside the capture queue lock.
                if not on_backup and self.backup is not None:
                    if self._can_replay():
                        replay.append(pcm)
                    else:
                        replay.clear()
                try:
                    gateway.audio(take_id, pcm)
                except GatewayError as failure:
                    if failure.code == "take_closed":
                        # The take can become terminal between a poll and an audio POST.
                        gateway.state(take_id)
                    raise
        finally:
            if not terminal and take_id is not None:
                with suppress(GatewayError):
                    gateway.cancel(take_id)

    def request_copy(self):
        with self._condition:
            if self._awaiting_copy and not self._cancelled:
                self._copy_requested = True
                self._condition.notify()

    def _await_copy(self):
        with self._condition:
            self._check()
            if self._clipboard_fallback == "manual":
                self._awaiting_copy = True
                if self.feedback is not None:
                    self.feedback("pending_copy")
                self._condition.wait_for(lambda: self._copy_requested or self._cancelled)
                self._awaiting_copy = False
                self._check()

    def _run(self):
        replay = []
        keep_feedback = False
        try:
            try:
                text = self._exchange(self.primary, replay)
            except GatewayError as failure:
                if not failure.retry_on_backup or self.backup is None:
                    raise
                if not self._can_replay():
                    raise GatewayError("replay_limit") from None
                if self.feedback is None:
                    self.adapter.clear_preview()
                else:
                    self.feedback("listening")
                text = self._exchange(self.backup, replay, on_backup=True)

            replay.clear()
            with self._condition:
                self._check()
            result = "final"
            if text:
                inserted = self.adapter.insert(self.target, text)
                log.info("take_insert ok=%d", inserted)
                if not inserted:
                    self._await_copy()
                    copied = self.adapter.copy(text)
                    log.info("take_copy ok=%d", copied)
                    if not copied:
                        raise GatewayError("clipboard_unavailable")
                    result = "copied"
            with self._condition:
                self._check()
                if self.feedback is not None:
                    if text:
                        self.feedback(result, text)
                    else:
                        self.feedback("error", "no_speech")
                    keep_feedback = True
        except _Cancelled:
            pass
        except GatewayError as failure:
            log.warning("Dictation failed: %s", failure.code)
            with self._condition:
                if self.feedback is not None and not self._cancelled:
                    self.feedback("error", failure.code)
                    keep_feedback = True
        finally:
            self._capture_stop.set()
            self._capture.join()
            report = getattr(self._source, "report_capture", None)
            if report is not None and self._released and not self._cancelled:
                report(self._total_bytes)
            log.info("take_capture bytes=%d peak_pcm16=%d", self._total_bytes, self._peak)
            self._pending.clear()
            self._pending_bytes = 0
            if not keep_feedback:
                self.adapter.clear_preview()


def run(config, adapter):
    """Run the platform event loop with a local gateway and optional backup.

    Config accepts gateway_url, token, optional backup_url and backup_token,
    and optional mic_device. backup_host_port is the remote engine port if it
    differs from the local SSH forward. source_factory(on_frame, on_error) can inject
    paced audio for tests. The adapter owns native focus and UI dispatch.
    """
    primary = GatewayClient(config["gateway_url"], config["token"])
    backup_url = config.get("backup_url")
    backup_token = config.get("backup_token")
    if bool(backup_url) != bool(backup_token):
        raise ValueError("backup gateway requires a URL and token")
    backup = None
    backup_host_port = config.get("backup_host_port")
    if backup_url:
        backup = GatewayClient(backup_url, backup_token, timeout=BACKUP_TIMEOUT, host_port=backup_host_port)
    elif backup_host_port is not None:
        raise ValueError("backup Host port requires a configured backup gateway")
    if backup and (backup.port == primary.port or backup_token == config["token"]):
        raise ValueError("backup gateway requires a distinct port and token")
    clipboard_fallback = config.get("clipboard_fallback", CLIPBOARD_FALLBACK_DEFAULT)
    if clipboard_fallback != "auto":
        adapter.configure_clipboard(clipboard_fallback)
    source_factory = config.get("source_factory")
    if source_factory is None:
        def source_factory(on_frame, on_error):
            return MicSource(on_frame, on_error, device=config.get("mic_device"),
                             status_path=config.get("mic_status_path"))

    active = None
    held = False
    hotkey_lock = threading.Lock()

    def down():
        nonlocal active, held
        with hotkey_lock:
            log.info("hotkey_down")
            if held:
                return
            held = True
            if active is not None and active.worker.is_alive():
                active.request_copy()
                return
            feedback = getattr(adapter, "feedback", None)
            if feedback is not None:
                feedback("listening")
            active = _Take(adapter, None, source_factory, primary, backup, clipboard_fallback)
            active._capture.start()
            try:
                active.target = adapter.capture_target()
            finally:
                active.worker.start()

    def up():
        nonlocal held
        with hotkey_lock:
            log.info("hotkey_up")
            held = False
            if active is not None:
                active.release()

    def cancel():
        nonlocal held
        with hotkey_lock:
            held = False
            if active is not None:
                active.cancel()
        adapter.clear_preview()

    try:
        adapter.run(down, up, cancel)
    finally:
        if active is not None:
            active.cancel()
            active.worker.join()
        adapter.stop()
