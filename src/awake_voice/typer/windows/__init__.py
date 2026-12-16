"""Windows hold-to-dictate adapter."""

import logging
import sys
from collections import deque
from dataclasses import dataclass
from threading import Event, Lock
from time import monotonic

from ..pill import ACTIVE, PillFrame, error_label, pill_language


log = logging.getLogger(__name__)

@dataclass(frozen=True)
class Target:
    # Native identity includes the foreground HWND, thread, process and focused HWND.
    native: tuple
    element: tuple | None
    editable: bool | None
    cancelled: Event


class WindowsDesktop:
    def __init__(self, native, automation):
        self._native = native
        self._automation = automation
        self._stopping = Event()
        self._cancelled = Event()
        self._preview_lock = Lock()
        self._pending_preview = None
        self._preview_until = None
        self._anchor_focus = None
        self._anchor_request = None
        self._next_anchor = 0
        self._fallback_locked = False
        self._shown = None
        self._levels = deque(maxlen=9)
        self._started = self._last_paint = 0
        self._draft = ""
        self._finishing = False
        self._language = pill_language()
        self._clipboard_fallback = "auto"

    def configure_clipboard(self, mode):
        self._clipboard_fallback = mode

    def run(self, on_down, on_up, on_cancel):
        """Own the hotkey and preview window on the calling thread."""
        if self._stopping.is_set():
            return
        held = False
        cancelled_hold = False
        escape_was_down = self._native.escape_down()
        try:
            with self._native.session():
                while not self._stopping.is_set():
                    pressed = self._native.pump()
                    if pressed and not held:
                        held = True
                        cancelled_hold = False
                        self._cancelled = Event()
                        on_down()

                    escape_down = self._native.escape_down()
                    if escape_down and not escape_was_down:
                        # Keep watching during finalization, even after the hotkey is up.
                        cancelled_hold = held
                        self._cancelled.set()
                        on_cancel()
                    escape_was_down = escape_down

                    if held and not self._native.hotkey_down():
                        held = False
                        if not cancelled_hold:
                            on_up()

                    self._flush_preview()
                    if self._clipboard_fallback == "auto_clear":
                        self._native.expire_clipboard()
                    self._stopping.wait(0.01)
        finally:
            self.stop()
            if self._clipboard_fallback == "auto_clear":
                self._native.expire_clipboard(force=True)

    def stop(self):
        self._stopping.set()
        self._automation.close()
        with self._preview_lock:
            self._pending_preview = None

    def set_level(self, level_db):
        with self._preview_lock:
            self._levels.append(level_db)

    def _paint(self, state, text, now):
        self._last_paint = now
        if state == "hidden":
            self._native.show_preview(None)
            return
        with self._preview_lock:
            levels = tuple(self._levels)
        self._native.show_preview(PillFrame(state, text, now - self._started, levels, self._language))

    def _flush_preview(self):
        now = monotonic()
        with self._preview_lock:
            pending, self._pending_preview = self._pending_preview, None
        if pending is not None:
            text, delay, state = pending
            self._shown = (state, text)
            self._preview_until = now + delay if delay is not None else None
            if state in ACTIVE:
                self._refresh_anchor(now)
            else:
                self._anchor_request = None
                if state == "pending_copy":
                    self._native.anchor_preview(None)
            self._paint(state, text, now)
            log.info("pill_state=%s", state)
        elif self._preview_until is not None and now >= self._preview_until:
            self._paint("hidden", "", now)
            self._shown = None
            self._preview_until = None
        elif self._shown and self._shown[0] in ACTIVE:
            moved = self._refresh_anchor(now)
            if moved or now - self._last_paint >= .15:
                self._paint(*self._shown, now)

    def _place(self, focus, editable, geometry):
        return self._native.anchor_preview(
            focus, geometry.field if geometry else None,
            caret=geometry.caret if geometry else None, allow_native=editable is not False,
        )

    def _refresh_anchor(self, now):
        if self._fallback_locked:
            return False
        ready = self._anchor_request is not None and self._anchor_request.done()
        due = now >= self._next_anchor
        if not ready and not due:
            return False
        focus = self._native.focus()
        moved = focus != self._anchor_focus
        if moved:
            self._anchor_focus = focus
            self._anchor_request = None
            self._place(focus, None, None)
        if ready and self._anchor_request is not None:
            element, editable, geometry = self._anchor_request.result()
            self._anchor_request = None
            if (element is not None or geometry is not None) and self._native.focus() == focus:
                self._place(focus, editable, geometry)
                moved = True
        if due:
            self._next_anchor = now + .15
            if focus is not None and self._anchor_request is None:
                self._anchor_request = self._automation.request_snapshot(focus[2])
        return moved

    def preview(self, text):
        if text:
            with self._preview_lock:
                if not self._stopping.is_set():
                    self._draft = text
                    state = "finishing" if self._finishing else "live"
                    self._pending_preview = (text, None, state)

    def feedback(self, state, text=""):
        with self._preview_lock:
            if self._stopping.is_set():
                return
            delay = None
            if state == "listening":
                self._started = monotonic()
                self._levels.clear()
                self._draft = ""
                self._finishing = False
            elif state == "finishing":
                self._finishing = True
                text = self._draft
            elif state == "error":
                text, delay = error_label(text, self._language), 4.0
            elif state == "pending_copy":
                self._draft = ""
            elif state in ("final", "copied"):
                delay = 2.5
            self._pending_preview = (text, delay, state)

    def capture_allowed(self):
        return self._native.hotkey_down() and not self._cancelled.is_set()

    def clear_preview(self):
        self.feedback("hidden")

    def capture_target(self):
        cancelled = self._cancelled
        native = self._native.focus()
        self._anchor_focus = native
        self._anchor_request = None
        self._next_anchor = monotonic() + .15
        # A take that missed the first-frame budget stays at its fallback.
        self._fallback_locked = True
        if native is None:
            self._native.anchor_preview(None)
            return None
        element, editable, geometry = self._automation.snapshot(native[2])
        if self._native.focus() != native:
            self._native.anchor_preview(None)
            return None
        anchored = self._place(native, editable, geometry)
        self._fallback_locked = not anchored
        if editable is False or (editable is None and not anchored):
            return None
        return Target(native, element, editable, cancelled)

    def insert(self, target, text):
        if target is None or target.editable is not True:
            return False

        def still_focused():
            return (
                not self._stopping.is_set()
                and not target.cancelled.is_set()
                and self._native.focus() == target.native
            )

        if not still_focused() or self._native.blocked(target.native[2]):
            return False
        element, editable = self._automation.focus(target.native[2])
        # A shared HWND (for example in a browser) can host many fields.
        if element != target.element or editable is not True or not still_focused():
            return False
        return self._native.send_text(text, still_focused)

    def _copy(self, text, allowed):
        if self._clipboard_fallback == "auto_clear":
            return self._native.copy(text, allowed, track=True)
        return self._native.copy(text, allowed)

    def copy(self, text):
        cancelled = self._cancelled

        def can_copy():
            return not self._stopping.is_set() and not cancelled.is_set()

        return can_copy() and self._copy(text, can_copy)


def create():
    if sys.platform != "win32":
        raise RuntimeError("The Windows dictation adapter requires Windows.")
    from ...settings import windows_hotkey
    from .automation import Automation
    from .native import NativeDesktop

    return WindowsDesktop(NativeDesktop(windows_hotkey()), Automation())
