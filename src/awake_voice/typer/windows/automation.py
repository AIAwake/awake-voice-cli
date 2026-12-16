"""Bound UI Automation calls to one background COM apartment."""

import ctypes
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
from queue import Queue
from threading import Event, Lock, Thread
from time import monotonic

from .anchor import focused_element

# Buttons, links, lists, menus, tabs, and other controls with no text entry.
NO_TEXT = {
    50000, 50001, 50002, 50005, 50006, 50007, 50008, 50009, 50010,
    50011, 50012, 50013, 50014, 50015, 50017, 50018, 50019, 50020,
    50021, 50022, 50023, 50024, 50037, 50038,
}
EDIT = 50004
TEXT_PATTERN = 10014
TEXT_PATTERN_2 = 10024
START, END = 0, 1
CHARACTER = 0
VALUE_AVAILABLE = 30043
VALUE_READ_ONLY = 30046
TEXT_EDIT_AVAILABLE = 30149
TYPE_LIBRARY_LOCK = Lock()


@dataclass(frozen=True)
class Geometry:
    field: tuple | None = None
    caret: tuple | None = None


def range_box(text_range):
    values = text_range.GetBoundingRectangles()
    if values and len(values) == 4 and values[2] >= 0 and values[3] > 0:
        x, y, width, height = values
        return round(x), round(y), round(x) + max(1, round(width)), round(y + height)
    return None


def classify(control, read_only, text_edit):
    if control in NO_TEXT or read_only is True:
        return False
    if read_only is False or control == EDIT or text_edit:
        return True
    return None


def load_api(client):
    # The first lookup generates Python files. Do not import a partly written module.
    with TYPE_LIBRARY_LOCK:
        return client.GetModule("UIAutomationCore.dll")


class Automation:
    def __init__(self):
        # Import on the caller before creating our explicit MTA.
        import comtypes.client

        self._com = comtypes
        self._requests = Queue()
        self._available = Lock()
        self._lifecycle = Lock()
        self._closed = Event()
        Thread(target=self._run, name="voice-uia", daemon=True).start()

    def close(self):
        with self._lifecycle:
            if not self._closed.is_set():
                self._closed.set()
                self._requests.put(None)

    def focus(self, pid):
        return self._focus_snapshot(pid, bounds=False)[:2]

    def snapshot(self, pid):
        return self._focus_snapshot(pid, bounds=True)

    def request_snapshot(self, pid):
        return self._submit(pid, bounds=True)

    def _submit(self, pid, *, bounds, timeout=0):
        with self._lifecycle:
            if self._closed.is_set() or not self._available.acquire(timeout=timeout):
                return None
            result = Future()
            self._requests.put((pid, bounds, result))
            return result

    def _focus_snapshot(self, pid, *, bounds):
        budget = 0.4 if bounds else 0.2
        deadline = monotonic() + budget
        result = self._submit(pid, bounds=bounds, timeout=budget)
        if result is not None:
            try:
                return result.result(timeout=max(0, deadline - monotonic()))
            except TimeoutError:
                pass
        return None, None, None

    def _run(self):
        # UIA and the Win32 pill must agree on physical coordinates, including
        # when the worker is created before the hotkey thread sets its context.
        set_context = ctypes.WinDLL("user32").SetThreadDpiAwarenessContext
        set_context.argtypes = (ctypes.c_void_p,)
        set_context.restype = ctypes.c_void_p
        previous = set_context(ctypes.c_void_p(-4))
        try:
            try:
                self._com.CoInitializeEx(self._com.COINIT_MULTITHREADED)
                try:
                    self._serve()
                finally:
                    self._com.CoUninitialize()
            except (OSError, ImportError, SyntaxError, self._com.COMError):
                self.close()
        finally:
            if previous:
                set_context(previous)

    def _serve(self):
        api = load_api(self._com.client)
        uia = self._com.client.CreateObject(api.CUIAutomation, interface=api.IUIAutomation)
        while (request := self._requests.get()) is not None:
            pid, bounds, result = request
            try:
                snapshot = self._focused(uia, api, pid, bounds)
            except (OSError, ValueError, self._com.COMError):
                snapshot = (None, None, None)
            finally:
                self._available.release()
            result.set_result(snapshot)

    def _focused(self, uia, api, pid, bounds):
        element = focused_element(uia)
        if not element or element.CurrentProcessId != pid:
            return None, None, None
        identity, editable = self.describe(element)
        if not element.CurrentHasKeyboardFocus:
            return None, None, None
        rect = self._bounds(element, api, editable) if bounds else None
        return identity, editable, rect

    def _bounds(self, element, api, editable):
        if editable is False:
            return None
        caret = self._caret(element, api)
        field = None
        if editable is True or caret:
            try:
                area = element.CurrentBoundingRectangle
                field = (area.left, area.top, area.right, area.bottom)
            except (AttributeError, OSError, self._com.COMError):
                pass
        return Geometry(field, caret)

    def _caret(self, element, api):
        errors = (AttributeError, OSError, ValueError, self._com.COMError)
        try:
            unknown = element.GetCurrentPattern(TEXT_PATTERN_2)
            if unknown:
                pattern = unknown.QueryInterface(api.IUIAutomationTextPattern2)
                active, caret = pattern.GetCaretRange()
                if active and caret:
                    rect = self._caret_box(caret)
                    if rect:
                        return rect
        except errors:
            pass
        try:
            unknown = element.GetCurrentPattern(TEXT_PATTERN)
            if unknown:
                selection = unknown.QueryInterface(api.IUIAutomationTextPattern).GetSelection()
                if selection and selection.Length == 1:
                    caret = selection.GetElement(0)
                    if caret and caret.CompareEndpoints(START, caret, END) == 0:
                        return self._caret_box(caret)
        except errors:
            pass
        return None

    def _caret_box(self, caret):
        rect = range_box(caret)
        if rect:
            return rect
        # A zero-length range can omit its rectangle. Use the neighboring
        # glyph's edge while leaving the control and selection untouched.
        neighbor = caret.Clone()
        if neighbor.MoveEndpointByUnit(END, CHARACTER, 1):
            rect = range_box(neighbor)
            if rect:
                return rect[0], rect[1], rect[0] + 1, rect[3]
        neighbor = caret.Clone()
        if neighbor.MoveEndpointByUnit(START, CHARACTER, -1):
            rect = range_box(neighbor)
            if rect:
                return rect[2], rect[1], rect[2] + 1, rect[3]
        return None

    def describe(self, element):
        runtime_id = tuple(element.GetRuntimeId() or ())
        control = element.CurrentControlType
        if not element.CurrentIsEnabled:
            return runtime_id or None, False
        # Preserve the element identity even if a provider can't describe editability.
        try:
            read_only = None
            if element.GetCurrentPropertyValue(VALUE_AVAILABLE) is True:
                value = element.GetCurrentPropertyValue(VALUE_READ_ONLY)
                if isinstance(value, bool):
                    read_only = value
            editable = classify(
                control, read_only, element.GetCurrentPropertyValue(TEXT_EDIT_AVAILABLE) is True
            )
        except (OSError, ValueError, self._com.COMError):
            editable = classify(control, None, False)
        return runtime_id or None, editable
