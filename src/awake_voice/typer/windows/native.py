"""Win32 hotkey, focus, Unicode input, preview and clipboard bindings."""

import ctypes as C
import logging
from contextlib import contextmanager
from ctypes import wintypes as W
from secrets import token_bytes
from time import monotonic, sleep

from ..pill import PillFrame, pill_label, premultiplied_bgra
from . import reference_pill
from .reference_pill import ACTIVE, M, PILL_H, PILL_W
from .anchor import field_line, field_ok, overlaps, pill_box, pill_width

VK_F1, VK_ESCAPE = 0x70, 0x1B
MOD_NOREPEAT, HOTKEY_ID = 0x4000, 1
WM_QUIT, WM_HOTKEY = 0x0012, 0x0312
WS_EX_NOACTIVATE, WS_EX_LAYERED = 0x08000000, 0x80000
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT = 0x8, 0x80, 0x20
WS_POPUP = 0x80000000
SW_HIDE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0, 0x10, 0x40
SWP_NOSIZE, SWP_NOZORDER = 1, 4
log = logging.getLogger(__name__)
_PRIVATE_CLIPBOARD_FORMATS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "CanIncludeInClipboardHistory",
    "CanUploadToCloudClipboard",
)
INPUT_KEYBOARD, KEYEVENTF_UNICODE, KEYEVENTF_KEYUP = 1, 4, 2
_CLIPBOARD_OWNER = "AwakeVoiceClipboardOwner"
CF_UNICODETEXT, GMEM_MOVEABLE, HWND_MESSAGE = 13, 2, W.HWND(-3)


class BitmapInfo(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("width", W.LONG), ("height", W.LONG),
        ("planes", W.WORD), ("bits", W.WORD), ("compression", W.DWORD),
        ("image_size", W.DWORD), ("x_ppm", W.LONG), ("y_ppm", W.LONG),
        ("colors", W.DWORD), ("important", W.DWORD),
    ]


class Blend(C.Structure):
    _fields_ = [(name, C.c_ubyte) for name in ("operation", "flags", "opacity", "alpha")]


class GuiThreadInfo(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("flags", W.DWORD), ("active", W.HWND),
        ("focus", W.HWND), ("capture", W.HWND), ("menu_owner", W.HWND),
        ("move_size", W.HWND), ("caret", W.HWND), ("caret_rect", W.RECT),
    ]


class MonitorInfo(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("monitor", W.RECT), ("work", W.RECT), ("flags", W.DWORD),
    ]


class KeyboardInput(C.Structure):
    _fields_ = [
        ("vk", W.WORD), ("scan", W.WORD), ("flags", W.DWORD),
        ("time", W.DWORD), ("extra", C.c_size_t),
    ]


class MouseInput(C.Structure):
    _fields_ = [
        ("x", W.LONG), ("y", W.LONG), ("data", W.DWORD), ("flags", W.DWORD),
        ("time", W.DWORD), ("extra", C.c_size_t),
    ]


class InputPayload(C.Union):
    # The mouse member defines the full native union size and alignment.
    _fields_ = [("keyboard", KeyboardInput), ("mouse", MouseInput)]


class Input(C.Structure):
    _fields_ = [("kind", W.DWORD), ("payload", InputPayload)]


def unicode_events(text):
    encoded = text.encode("utf-16-le")
    for index in range(0, len(encoded), 2):
        unit = int.from_bytes(encoded[index:index + 2], "little")
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            yield Input(INPUT_KEYBOARD, InputPayload(keyboard=KeyboardInput(0, unit, flags)))


def bind(library, name, restype, *argtypes):
    func = getattr(library, name)
    func.restype = restype
    func.argtypes = argtypes


def _rect(area):
    return area.left, area.top, area.right, area.bottom


class NativeDesktop:
    def __init__(self, hotkey="F2"):
        self._clipboard_item = None
        self._clipboard_expiry_warned = False
        self.hotkey_vk = VK_F1 + int(hotkey[1:]) - 1
        self._window = None
        self._take_lines = 1
        self._anchor = None
        self._anchor_window = None
        self._field_bounds = self._caret_bounds = None
        self._anchor_source = "f2_fallback"
        self._last_paint_status = None
        self.user = user = C.WinDLL("user32", use_last_error=True)
        self.kernel = kernel = C.WinDLL("kernel32", use_last_error=True)
        self.advapi = advapi = C.WinDLL("advapi32", use_last_error=True)
        self.gdi = gdi = C.WinDLL("gdi32", use_last_error=True)
        bind(gdi, "DeleteObject", W.BOOL, W.HANDLE)
        bind(gdi, "CreateCompatibleDC", W.HDC, W.HDC)
        bind(gdi, "DeleteDC", W.BOOL, W.HDC)
        bind(gdi, "SelectObject", W.HANDLE, W.HDC, W.HANDLE)
        bind(gdi, "CreateDIBSection", W.HANDLE, W.HDC, C.POINTER(BitmapInfo), W.UINT,
             C.POINTER(C.c_void_p), W.HANDLE, W.DWORD)
        bind(user, "GetDC", W.HDC, W.HWND)
        bind(user, "ReleaseDC", C.c_int, W.HWND, W.HDC)
        bind(user, "UpdateLayeredWindow", W.BOOL, W.HWND, W.HDC, C.POINTER(W.POINT),
             C.POINTER(W.SIZE), W.HDC, C.POINTER(W.POINT), W.COLORREF, C.POINTER(Blend), W.DWORD)
        bind(user, "GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
        bind(user, "GetWindowRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
        bind(user, "ClientToScreen", W.BOOL, W.HWND, C.POINTER(W.POINT))
        bind(user, "RegisterHotKey", W.BOOL, W.HWND, C.c_int, W.UINT, W.UINT)
        bind(user, "UnregisterHotKey", W.BOOL, W.HWND, C.c_int)
        bind(user, "GetAsyncKeyState", C.c_short, C.c_int)
        bind(user, "PeekMessageW", W.BOOL, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT)
        bind(user, "TranslateMessage", W.BOOL, C.POINTER(W.MSG))
        bind(user, "DispatchMessageW", W.LPARAM, C.POINTER(W.MSG))
        bind(user, "GetForegroundWindow", W.HWND)
        bind(user, "GetWindowThreadProcessId", W.DWORD, W.HWND, C.POINTER(W.DWORD))
        bind(user, "GetGUIThreadInfo", W.BOOL, W.DWORD, C.POINTER(GuiThreadInfo))
        bind(user, "SendInput", W.UINT, W.UINT, C.POINTER(Input), C.c_int)
        bind(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
             C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID)
        bind(user, "DestroyWindow", W.BOOL, W.HWND)
        bind(user, "SetWindowTextW", W.BOOL, W.HWND, W.LPCWSTR)
        bind(user, "SetWindowPos", W.BOOL, W.HWND, W.HWND, C.c_int, C.c_int,
             C.c_int, C.c_int, W.UINT)
        bind(user, "ShowWindow", W.BOOL, W.HWND, C.c_int)
        bind(user, "MonitorFromWindow", W.HANDLE, W.HWND, W.DWORD)
        bind(user, "MonitorFromRect", W.HANDLE, C.POINTER(W.RECT), W.DWORD)
        bind(user, "GetDpiForWindow", W.UINT, W.HWND)
        bind(user, "SetThreadDpiAwarenessContext", W.HANDLE, W.HANDLE)
        bind(user, "IsWindowVisible", W.BOOL, W.HWND)
        bind(user, "GetWindowLongW", W.LONG, W.HWND, C.c_int)
        bind(user, "GetMonitorInfoW", W.BOOL, W.HANDLE, C.POINTER(MonitorInfo))
        bind(user, "OpenClipboard", W.BOOL, W.HWND)
        bind(user, "EmptyClipboard", W.BOOL)
        bind(user, "GetClipboardSequenceNumber", W.DWORD)
        bind(user, "RegisterClipboardFormatW", W.UINT, W.LPCWSTR)
        bind(user, "SetClipboardData", W.HANDLE, W.UINT, W.HANDLE)
        bind(user, "GetClipboardData", W.HANDLE, W.UINT)
        bind(user, "CloseClipboard", W.BOOL)
        bind(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
        bind(kernel, "CloseHandle", W.BOOL, W.HANDLE)
        bind(kernel, "GlobalAlloc", W.HGLOBAL, W.UINT, C.c_size_t)
        bind(kernel, "GlobalSize", C.c_size_t, W.HANDLE)
        bind(kernel, "GlobalLock", C.c_void_p, W.HGLOBAL)
        bind(kernel, "GlobalUnlock", W.BOOL, W.HGLOBAL)
        bind(kernel, "GlobalFree", W.HGLOBAL, W.HGLOBAL)
        bind(advapi, "OpenProcessToken", W.BOOL, W.HANDLE, W.DWORD, C.POINTER(W.HANDLE))
        bind(advapi, "GetTokenInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p,
             W.DWORD, C.POINTER(W.DWORD))

    @contextmanager
    def session(self):
        if not self.user.RegisterHotKey(None, HOTKEY_ID, MOD_NOREPEAT, self.hotkey_vk):
            raise C.WinError(C.get_last_error())
        previous_dpi = self.user.SetThreadDpiAwarenessContext(C.c_void_p(-4))
        try:
            with self.preview_window():
                yield
        finally:
            if previous_dpi:
                self.user.SetThreadDpiAwarenessContext(previous_dpi)
            self.user.UnregisterHotKey(None, HOTKEY_ID)

    @contextmanager
    def preview_window(self):
        try:
            ex_style = WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_LAYERED
            style = WS_POPUP
            self._window = self.user.CreateWindowExW(
                ex_style, "STATIC", "", style, 0, 0, 0, 0, None, None, None, None
            )
            if not self._window:
                raise OSError("Could not create the dictation preview window.")
            log.info("pill_created=1")
            yield
        finally:
            if self._window:
                self.user.DestroyWindow(self._window)
                self._window = None

    def pump(self):
        pressed = False
        msg = W.MSG()
        for _ in range(64):
            if not self.user.PeekMessageW(C.byref(msg), None, 0, 0, 1):
                break
            if msg.message == WM_QUIT:
                raise KeyboardInterrupt
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                pressed = True
            else:
                self.user.TranslateMessage(C.byref(msg))
                self.user.DispatchMessageW(C.byref(msg))
        return pressed

    def _down(self, vk):
        return bool(self.user.GetAsyncKeyState(vk) & 0x8000)

    def hotkey_down(self):
        return self._down(self.hotkey_vk)

    def escape_down(self):
        return self._down(VK_ESCAPE)

    def anchor_preview(self, focus, field=None, *, caret=None, allow_native=True):
        self._anchor_window = focus[0] if focus else self.user.GetForegroundWindow()
        self._anchor = None
        self._field_bounds = self._caret_bounds = None
        self._anchor_source = "f2_fallback"
        if not focus:
            return False
        window = W.RECT()
        if not self.user.GetWindowRect(focus[0], C.byref(window)):
            return False

        def valid(bounds):
            if bounds is None:
                return False
            left, top, right, bottom = bounds
            return (window.left <= left < right <= window.right
                    and window.top <= top < bottom <= window.bottom
                    and bounds != _rect(window))

        field = field if field and field_ok(field, _rect(window), None)[0] else None
        ui_caret = valid(caret)
        caret = caret if ui_caret else None
        if caret is None and allow_native:
            gui = GuiThreadInfo(size=C.sizeof(GuiThreadInfo))
            if self.user.GetGUIThreadInfo(focus[1], C.byref(gui)) and gui.caret and gui.focus == focus[3]:
                point = W.POINT(gui.caret_rect.left, gui.caret_rect.top)
                if self.user.ClientToScreen(gui.caret, C.byref(point)):
                    native_caret = (point.x, point.y, point.x + 1,
                                    point.y + gui.caret_rect.bottom - gui.caret_rect.top)
                    if valid(native_caret):
                        caret = native_caret
        self._anchor = field_line(field, caret)
        self._field_bounds, self._caret_bounds = field, caret
        if caret:
            self._anchor_source = "uia_caret" if ui_caret else "win32_caret"
        elif field:
            self._anchor_source = "uia_field"
        return self._anchor is not None

    def show_preview(self, frame):
        if not frame:
            self.user.ShowWindow(self._window, SW_HIDE)
            self._take_lines = 1
            self._last_paint_status = None
            return
        if isinstance(frame, str):
            frame = PillFrame("live", frame)
        focus_before = self.user.GetForegroundWindow()
        foreground = self._anchor_window or focus_before
        if self._anchor is not None:
            left, top, right, bottom = self._caret_bounds or self._anchor
            area = W.RECT(left, top, max(left + 1, right), max(top + 1, bottom))
            monitor = self.user.MonitorFromRect(C.byref(area), 2)
        else:
            monitor = self.user.MonitorFromWindow(foreground, 2 if foreground else 1)
        info = MonitorInfo(size=C.sizeof(MonitorInfo))
        if not self.user.GetMonitorInfoW(monitor, C.byref(info)):
            return
        if monitor != self.user.MonitorFromWindow(self._window, 2):
            area = info.work
            self.user.SetWindowPos(self._window, None, (area.left + area.right) // 2,
                                   (area.top + area.bottom) // 2, 0, 0,
                                   SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOSIZE)
        dpi = self.user.GetDpiForWindow(self._window) or 96
        work = _rect(info.work)
        foreground_rect = W.RECT()
        foreground_bounds = (_rect(foreground_rect)
                             if foreground and self.user.GetWindowRect(foreground, C.byref(foreground_rect))
                             else None)
        # Use F2's field top even if the caret sits lower inside a multiline edit.
        line = self._field_bounds or self._anchor
        width = pill_width(work, line, dpi) + 2 * round(M * dpi / 96)
        state = "done" if frame.state in ("final", "copied") else frame.state
        active = state in ACTIVE
        if not active or frame.state == "listening" and frame.elapsed < .2:
            self._take_lines = 1
        words = frame.text if active else ""
        label = (pill_label(frame) if state == "done" or not frame.text
                 else frame.text if state == "error" else "")
        image = reference_pill.render(
            state, words, label, ("cancel",) if active else (), width=width,
            levels=frame.levels, elapsed_s=frame.elapsed, min_lines=self._take_lines, dpi=dpi,
        )
        if active:
            self._take_lines = image.lines
        box = pill_box(work, line, foreground=foreground_bounds, dpi=dpi,
                       logical_height=reference_pill.pill_height(image.lines))
        if box is None or overlaps((*box[:2], *image.size), self._caret_bounds):
            self.user.ShowWindow(self._window, SW_HIDE)
            self._last_paint_status = None
            return
        x, y, _, _ = box
        width, height = image.size
        painted = self._paint_layered(image, x, y)
        positioned = painted and self.user.SetWindowPos(
            self._window, W.HWND(-1), x, y, width, height, SWP_NOACTIVATE | SWP_SHOWWINDOW
        )
        if log.isEnabledFor(logging.INFO):
            status = (bool(positioned and self.user.IsWindowVisible(self._window)),
                      bool(self.user.GetWindowLongW(self._window, -20) & WS_EX_TOPMOST),
                      self.user.GetForegroundWindow() == focus_before, dpi, x, y, width, height)
            window_class = C.create_unicode_buffer(256)
            if foreground:
                self.user.GetClassNameW(foreground, window_class, len(window_class))
            receipt = (status, self._anchor_source, self._anchor, self._field_bounds,
                       self._caret_bounds, monitor, window_class.value)
            if receipt != self._last_paint_status:
                self._last_paint_status = receipt
                log.info("pill_shown=%d topmost=%d focus_unchanged=%d dpi=%d x=%d y=%d w=%d h=%d", *status)
                log.info("pill_anchor source=%s anchor=%s field=%s caret=%s monitor=%s class=%s",
                         self._anchor_source, self._anchor, self._field_bounds, self._caret_bounds,
                         monitor, window_class.value)

    def _paint_layered(self, image, x, y):
        user, gdi = self.user, self.gdi
        width, height = image.size
        screen = user.GetDC(None)
        if not screen:
            return False
        canvas = gdi.CreateCompatibleDC(screen)
        bitmap = previous = None
        try:
            if not canvas:
                return False
            info = BitmapInfo(C.sizeof(BitmapInfo), width, -height, 1, 32)
            memory = C.c_void_p()
            bitmap = gdi.CreateDIBSection(canvas, C.byref(info), 0, C.byref(memory), None, 0)
            if not bitmap or not memory.value:
                return False
            previous = gdi.SelectObject(canvas, bitmap)
            if not previous:
                return False
            pixels = premultiplied_bgra(image)
            C.memmove(memory, pixels, len(pixels))
            return user.UpdateLayeredWindow(
                self._window, screen, C.byref(W.POINT(x, y)), C.byref(W.SIZE(width, height)),
                canvas, C.byref(W.POINT(0, 0)), 0, C.byref(Blend(0, 0, 255, 1)), 2,
            )
        finally:
            if previous:
                gdi.SelectObject(canvas, previous)
            if bitmap:
                gdi.DeleteObject(bitmap)
            if canvas:
                gdi.DeleteDC(canvas)
            user.ReleaseDC(None, screen)

    def focus(self):
        hwnd = self.user.GetForegroundWindow()
        if not hwnd:
            return None
        pid = W.DWORD()
        thread = self.user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        info = GuiThreadInfo(size=C.sizeof(GuiThreadInfo))
        if not thread or not self.user.GetGUIThreadInfo(thread, C.byref(info)):
            return None
        # GUI_INMOVESIZE | GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE.
        if not info.focus or info.flags & 0x1E or self.user.GetForegroundWindow() != hwnd:
            return None
        return hwnd, thread, pid.value, info.focus

    def blocked(self, pid):
        process = self.kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return True
        token = W.HANDLE()
        try:
            if not self.advapi.OpenProcessToken(process, 0x0008, C.byref(token)):  # TOKEN_QUERY
                return True
            elevated, size = W.DWORD(), W.DWORD()
            ok = self.advapi.GetTokenInformation(
                token, 20, C.byref(elevated), C.sizeof(elevated), C.byref(size)
            )
            return not ok or bool(elevated.value)
        finally:
            if token:
                self.kernel.CloseHandle(token)
            self.kernel.CloseHandle(process)

    def send_text(self, text, allowed):
        # A modifier held by the user can change the meaning of synthetic keys.
        if any(self._down(vk) for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
            return False
        events = list(unicode_events(text))
        if not events:
            return True
        batch = (Input * len(events))(*events)
        return allowed() and self.user.SendInput(len(batch), batch, C.sizeof(Input)) == len(batch)

    def _clipboard_data(self, format_id, payload):
        handle = self.kernel.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            return False
        try:
            address = self.kernel.GlobalLock(handle)
            if not address:
                return False
            C.memmove(address, payload, len(payload))
            self.kernel.GlobalUnlock(handle)
            if not self.user.SetClipboardData(format_id, handle):
                return False
            handle = None  # The system owns the memory after SetClipboardData.
            return True
        finally:
            if handle:
                self.kernel.GlobalFree(handle)

    def copy(self, text, allowed, *, track=False):
        formats = tuple(self.user.RegisterClipboardFormatW(name) for name in _PRIVATE_CLIPBOARD_FORMATS)
        if not all(formats):
            return False
        if track:
            marker_format = self.user.RegisterClipboardFormatW(_CLIPBOARD_OWNER)
            if not marker_format:
                return False
            marker = token_bytes(16)
        raw = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        payload = raw.encode("utf-16-le") + b"\0\0"
        owner = self.user.CreateWindowExW(
            0, "STATIC", None, 0, 0, 0, 0, 0, HWND_MESSAGE, None, None, None
        )
        if not owner:
            return False
        try:
            for _ in range(20):
                if not allowed():
                    return False
                if self.user.OpenClipboard(owner):
                    break
                sleep(0.025)
            else:
                return False
            try:
                if not allowed() or not self.user.EmptyClipboard():
                    return False
                self._clipboard_item = None
                if not all(self._clipboard_data(format_id, bytes(4)) for format_id in formats):
                    return False
                if track and not self._clipboard_data(marker_format, marker):
                    return False
                if not self._clipboard_data(CF_UNICODETEXT, payload):
                    return False
            finally:
                self.user.CloseClipboard()
            if track:
                # Windows commits additional clipboard formats when the writer closes it.
                sequence = self.user.GetClipboardSequenceNumber()
                self._clipboard_expiry_warned = False
                if sequence:
                    self._clipboard_item = (sequence, monotonic() + 60, marker_format, marker)
                else:
                    self._warn_clipboard_expiry()
            return True
        finally:
            self.user.DestroyWindow(owner)

    def _warn_clipboard_expiry(self):
        if not self._clipboard_expiry_warned:
            log.warning("Could not clear the copied dictation automatically. Clear the clipboard if needed.")
            self._clipboard_expiry_warned = True

    def _has_clipboard_marker(self, format_id, marker):
        handle = self.user.GetClipboardData(format_id)
        if not handle or self.kernel.GlobalSize(handle) < len(marker):
            return False
        address = self.kernel.GlobalLock(handle)
        if not address:
            return None
        try:
            return C.string_at(address, len(marker)) == marker
        finally:
            self.kernel.GlobalUnlock(handle)

    def expire_clipboard(self, *, force=False):
        item = self._clipboard_item
        if item is None:
            return
        sequence, deadline, marker_format, marker = item
        if not force and monotonic() < deadline:
            return
        if not self.user.OpenClipboard(None):
            self._warn_clipboard_expiry()
            return
        try:
            if self._clipboard_item != item:
                return
            current = self.user.GetClipboardSequenceNumber()
            if not current:
                self._warn_clipboard_expiry()
                return
            if current == sequence:
                # A writer could have replaced our item before we read the post-close sequence.
                ours = self._has_clipboard_marker(marker_format, marker)
                if ours is None or (ours and not self.user.EmptyClipboard()):
                    self._warn_clipboard_expiry()
                    return
            self._clipboard_item = None
        finally:
            self.user.CloseClipboard()
