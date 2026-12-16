"""macOS desktop adapter. Run its event loop on the process main thread."""

from concurrent.futures import Future
from collections import deque
from dataclasses import dataclass
from queue import Queue
from threading import Event, Lock, current_thread, main_thread
from time import monotonic

from ...settings import validate_clipboard_fallback
from ..pill import ACTIVE, PillFrame, error_label, pill_language

from ._native import Focus, NativeDesktop


@dataclass(frozen=True)
class _Target:
    generation: int
    focus: Focus


def create():
    return MacDesktop(NativeDesktop())


def permissions():
    """Return prompt-free status for Accessibility, Input Monitoring and Microphone."""
    return NativeDesktop().permissions()


class MacDesktop:
    def __init__(self, native):
        self._native = native
        self._stopped = Event()
        self._lock = Lock()
        self._pending = Queue()
        self._running = False
        self._held = False
        self._generation = 0
        self._cancelled = True
        self._levels = deque(maxlen=9)
        self._language = pill_language()
        self._pill = None
        self._pill_until = None
        self._pill_started = self._last_paint = 0
        self._draft = ""
        self._finishing = False

    def configure_clipboard(self, mode):
        validate_clipboard_fallback(mode, macos=True)

    def run(self, on_down, on_up, on_cancel):
        if current_thread() is not main_thread():
            raise RuntimeError("The macOS desktop must run on the main thread.")
        if self._stopped.is_set():
            return

        callback_error = None

        def invoke(action):
            nonlocal callback_error
            if self._stopped.is_set():
                return
            try:
                action()
            except Exception as error:
                callback_error = error
                self.stop()

        def cancel():
            self._generation += 1
            self._cancelled = True
            on_cancel()

        def handle(event):
            if event.kind == "interrupted" or (
                event.kind == "down" and event.key == "esc" and not event.repeat
            ):
                if event.kind == "interrupted":
                    self._held = False
                self._native.defer(lambda: invoke(cancel))
                return False

            if event.key != "f2":
                return False
            if event.kind == "up":
                if not self._held:
                    return False
                self._held = False
                self._native.defer(lambda: invoke(on_up))
                return True
            if self._held:
                return True
            if event.modified or event.repeat:
                return False
            self._held = True
            self._native.defer(lambda: invoke(on_down))
            return True

        with self._lock:
            if self._running:
                raise RuntimeError("The macOS desktop is already running.")
            self._running = True
        try:
            with self._native.hotkey(lambda event: not self._stopped.is_set() and handle(event)):
                while not self._stopped.is_set():
                    self._native.pump(self._drain_pending)
                    self._refresh_pill()
        finally:
            with self._lock:
                self._running = False
            self._drain_pending(discard=True)
            self._native.hide()
        if callback_error is not None:
            raise callback_error

    def stop(self):
        self._stopped.set()

    def _drain_pending(self, *, discard=False):
        # Bound each batch so new requests cannot starve incoming keyboard events.
        for _ in range(self._pending.qsize()):
            operation, result = self._pending.get_nowait()
            if discard or self._stopped.is_set():
                result.set_result(None)
                continue
            try:
                result.set_result(operation())
            except Exception as error:
                result.set_exception(error)

    def _on_main(self, operation, *, wait=True):
        with self._lock:
            if not self._running or self._stopped.is_set():
                return None
            if current_thread() is not main_thread():
                result = Future()
                self._pending.put((operation, result))
            else:
                result = None
        if result is None:
            return operation()
        if wait:
            return result.result()
        return None

    def capture_target(self):
        def capture():
            self._generation += 1
            self._cancelled = False
            focus = self._native.capture_focus()
            anchored = self._native.anchor(focus)
            if focus is None or (focus.editability != "editable" and not anchored):
                return None
            return _Target(self._generation, focus)

        return self._on_main(capture)

    def set_level(self, level_db):
        with self._lock:
            self._levels.append(level_db)

    def _refresh_pill(self):
        if self._pill is None:
            return
        now = monotonic()
        state, text = self._pill
        if self._pill_until is not None and now >= self._pill_until:
            self._pill = None
            self._native.hide()
        elif state in ACTIVE and now - self._last_paint >= .15:
            self._paint_pill(state, text, now)

    def _paint_pill(self, state, text, now):
        self._last_paint = now
        with self._lock:
            levels = tuple(self._levels)
        self._native.show(PillFrame(state, text, now - self._pill_started, levels, self._language))

    def _show_pill(self, state, text, delay=None):
        now = monotonic()
        self._pill = state, text
        self._pill_until = now + delay if delay is not None else None
        self._paint_pill(state, text, now)

    def feedback(self, state, text=""):
        def show():
            if state == "listening":
                self._pill_started = monotonic()
                with self._lock:
                    self._levels.clear()
                self._draft = ""
                self._finishing = False
                # The event pump paints after the core has captured the target.
                self._pill = state, ""
                self._pill_until = None
                self._last_paint = 0
            elif not self._cancelled:
                if state == "finishing":
                    self._finishing = True
                    self._show_pill(state, self._draft)
                elif state == "error":
                    self._show_pill(state, error_label(text, self._language), 4)
                elif state == "pending_copy":
                    self._draft = ""
                    self._show_pill(state, text)
                else:
                    self._show_pill(state, text, 2.5)
        self._on_main(show, wait=False)

    def preview(self, text):
        def show():
            if not self._cancelled and text:
                self._draft = text
                self._show_pill("finishing" if self._finishing else "live", text)
        self._on_main(show, wait=False)

    def clear_preview(self):
        def hide():
            self._pill = None
            self._native.hide()
        self._on_main(hide, wait=False)

    def insert(self, target, text):
        return bool(self._on_main(lambda: self._insert(target, text)))

    def _insert(self, target, text):
        if target is None or self._cancelled or target.generation != self._generation:
            return False
        original = target.focus
        current = self._native.capture_focus()
        if current is None or original.pid != current.pid:
            return False
        for before, after in ((original.window, current.window), (original.element, current.element)):
            if before is None or after is None or not self._native.same_element(before, after):
                return False
        if original.editability != "editable" or current.editability != "editable":
            return False
        return self._native.post_text(current.pid, text)

    def copy(self, text):
        return bool(self._on_main(lambda: not self._cancelled and self._native.copy(text)))
