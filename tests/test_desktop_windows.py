from contextlib import contextmanager
import os
import sys
from threading import Thread
from time import monotonic, sleep

import pytest

from awake_voice.typer.pill import LABELS
from awake_voice.typer.windows import WindowsDesktop
from awake_voice.typer.windows.automation import Geometry, classify, load_api
from awake_voice.typer.windows.native import pill_box, unicode_events


class FakeAutomation:
    element = (11, True)

    def focus(self, pid):
        assert pid == 3
        runtime_id, editable = self.element
        return (runtime_id,), editable

    def snapshot(self, pid):
        return *self.focus(pid), Geometry(field=(200, 300, 500, 345))

    def request_snapshot(self, pid):
        return None

    def close(self):
        pass


class FakeNative:
    identity = (1, 2, 3, 4)
    elevated = False
    input_ok = True

    def __init__(self):
        self.events = []
        self.frames = iter(())
        self.finished = False

    def focus(self):
        return self.identity

    def anchor_preview(self, focus, field=None, *, caret=None, allow_native=True):
        self.anchor = field
        return field is not None

    def blocked(self, pid):
        return self.elevated

    def send_text(self, text, allowed):
        if not allowed() or not self.input_ok:
            return False
        self.events.append(("insert", text))
        return True

    def copy(self, text, allowed):
        if not allowed():
            return False
        self.events.append(("clipboard", text))
        return True

    @contextmanager
    def session(self):
        try:
            yield
        finally:
            self.finished = True

    def pump(self):
        self.pressed, self.f2, self.escape = next(self.frames)
        return self.pressed

    def escape_down(self):
        return getattr(self, "escape", False)

    def hotkey_down(self):
        return self.f2

    def show_preview(self, frame):
        text = "" if frame is None else frame.text or LABELS[frame.language][frame.state]
        self.events.append(("preview", text))


@pytest.fixture
def desktop():
    native, uia = FakeNative(), FakeAutomation()
    return WindowsDesktop(native, uia), native, uia


@pytest.mark.parametrize("failure", ["button", "read_only", "window", "hwnd", "element",
                                      "uia_unavailable", "elevated", "input"])
def test_failed_insertion_copies_via_core(desktop, failure):
    adapter, native, uia = desktop
    if failure in ("button", "read_only"):
        uia.element = (11, False)
    target = adapter.capture_target()
    if failure == "window":
        native.identity = (9, 2, 3, 4)
    if failure == "hwnd":
        native.identity = (1, 2, 3, 9)
    if failure == "element":
        uia.element = (77, True)
    if failure == "uia_unavailable":
        uia.focus = lambda pid: (None, None)
    native.elevated = failure == "elevated"
    native.input_ok = failure != "input"
    assert not adapter.insert(target, "Tiếng Việt")
    assert adapter.copy("Tiếng Việt")
    assert native.events == [("clipboard", "Tiếng Việt")]


@pytest.mark.parametrize("mode", ["auto", "manual", "auto_clear"])
def test_successful_insert_skips_the_clipboard(desktop, mode):
    adapter, native, _ = desktop
    adapter.configure_clipboard(mode)
    assert adapter.insert(adapter.capture_target(), "hello")
    assert native.events == [("insert", "hello")]


@pytest.mark.parametrize("unknown_at_capture", [False, True])
def test_unknown_field_declines_insertion_without_touching_clipboard(desktop, unknown_at_capture):
    adapter, native, uia = desktop
    if unknown_at_capture:
        uia.element = (11, None)
    target = adapter.capture_target()
    uia.element = (11, True if unknown_at_capture else None)
    assert not adapter.insert(target, "hello")
    assert native.events == []


@pytest.mark.parametrize("escape_before_release", [False, True])
def test_hotkey_preview_release_and_escape(desktop, escape_before_release):
    adapter, native, _ = desktop
    native.frames = iter([
        (True, True, False),
        (False, escape_before_release, escape_before_release),
        (False, False, True),
    ])
    target = None

    def down():
        nonlocal target
        target = adapter.capture_target()
        adapter.preview("partial")

    def up():
        assert native.events == [("preview", "partial")]
        native.events.append(("release", None))

    def cancel():
        assert not adapter.insert(target, "late")
        assert not adapter.copy("late")
        adapter.clear_preview()
        native.events.append(("cancel", None))
        # Stop after the last frame, including the cancelled hold's release.
        expected_pump = native.pump

        def last_pump():
            result = expected_pump()
            adapter.stop()
            return result

        native.pump = last_pump
        if not escape_before_release:
            adapter.stop()

    adapter.run(down, up, cancel)
    expected = [("preview", "partial")]
    if not escape_before_release:
        expected.append(("release", None))
    expected.append(("cancel", None))
    if escape_before_release:
        expected.append(("preview", ""))
    assert native.events == expected
    assert native.finished


def test_unicode_events_pair_keyups_and_keep_surrogates():
    events = [(event.payload.keyboard.scan, event.payload.keyboard.flags)
              for event in unicode_events("ế😀")]
    assert events == [
        (0x1EBF, 4), (0x1EBF, 6), (0xD83D, 4), (0xD83D, 6), (0xDE00, 4), (0xDE00, 6)
    ]


def test_control_classification():
    assert classify(50000, False, False) is False
    assert classify(50004, True, False) is False
    assert classify(50004, None, False) is True
    assert classify(50030, None, True) is True
    assert classify(50025, None, False) is None


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("AWAKE_VOICE_WINDOWS_INTERACTIVE") != "1",
    reason="requires an isolated interactive Windows desktop and physical F2/Esc",
)
def test_isolated_windows_desktop():
    """Run with pytest -s in the isolated desktop and follow the window titles."""
    import ctypes as C
    from ctypes import wintypes as W

    from awake_voice.typer.windows import create
    from awake_voice.typer.windows.native import bind

    adapter = create()
    native = adapter._native
    user = native.user
    bind(user, "GetWindowTextW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
    bind(user, "GetClipboardData", W.HANDLE, W.UINT)
    bind(user, "IsWindowVisible", W.BOOL, W.HWND)
    bind(user, "SetFocus", W.HWND, W.HWND)
    bind(user, "SetForegroundWindow", W.BOOL, W.HWND)
    window = user.CreateWindowExW(
        0, "STATIC", "Windows dictation test", 0x10CF0000,
        80, 80, 580, 180, None, None, None, None
    )
    assert window
    edit = user.CreateWindowExW(
        0, "EDIT", "", 0x50810080, 12, 12, 520, 30, window, None, None, None
    )
    button = user.CreateWindowExW(
        0, "BUTTON", "Clipboard fallback test", 0x50010000, 12, 52, 240, 30,
        window, None, None, None
    )
    failures = []
    actions = []
    target = None
    phrase = "Tiếng Việt — café"

    def title(text):
        user.SetWindowTextW(window, text)
        print(text, flush=True)

    def down():
        nonlocal target
        target = adapter.capture_target()
        adapter.preview("Live partial")
        actions.append("down")

    def up():
        if not adapter.insert(target, phrase):
            if not adapter.copy(phrase):
                failures.append("clipboard failed")
        adapter.clear_preview()
        actions.append("up")

    def cancel():
        adapter.clear_preview()
        actions.append("cancel")

    def run():
        try:
            adapter.run(down, up, cancel)
        except Exception as exc:
            failures.append(exc)

    def wait_for(condition):
        deadline = monotonic() + 45
        while monotonic() < deadline:
            native.pump()
            assert not failures, failures
            if condition():
                return
            sleep(0.01)
        pytest.fail("Interactive step timed out")

    def edit_text():
        buffer = C.create_unicode_buffer(128)
        user.GetWindowTextW(edit, buffer, len(buffer))
        return buffer.value

    def clipboard_text():
        if not user.OpenClipboard(window):
            return None
        try:
            handle = user.GetClipboardData(13)
            address = native.kernel.GlobalLock(handle) if handle else None
            if address:
                try:
                    return C.wstring_at(address)
                finally:
                    native.kernel.GlobalUnlock(handle)
        finally:
            user.CloseClipboard()
        return None

    def preview_visible():
        return native._window and user.IsWindowVisible(native._window)

    thread = Thread(target=run)
    try:
        assert edit and button
        user.SetForegroundWindow(window)
        user.SetFocus(edit)
        thread.start()
        title("Click the field. Hold F2 until the partial appears.")
        wait_for(lambda: native._window and user.GetForegroundWindow() == window
                 and native.focus() and native.focus()[3] == edit and preview_visible())
        title("Release F2 for one Unicode insertion.")
        wait_for(lambda: edit_text() == phrase and actions.count("up") == 1)

        assert adapter.copy("clipboard sentinel")
        title("Click the button, hold F2 until the partial appears, then release.")
        wait_for(lambda: actions.count("up") == 2)
        assert target.native[3] == button
        assert clipboard_text() == phrase
        assert edit_text() == phrase

        assert adapter.copy("clipboard sentinel")
        title("Click the field, hold F2 until the partial appears, press Esc, then release.")
        wait_for(lambda: actions.count("down") == 3 and actions.count("cancel") == 1)
        wait_for(lambda: not native.hotkey_down() and not preview_visible())
        assert actions.count("up") == 2
        assert edit_text() == phrase
        assert clipboard_text() == "clipboard sentinel"
    finally:
        adapter.stop()
        if thread.ident is not None:
            thread.join(3)
        user.DestroyWindow(window)
        assert not thread.is_alive()



@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("AWAKE_VOICE_WINDOWS_PRIVATE_DESKTOP") != "1",
    reason="requires a separate Windows desktop",
)
def test_private_desktop_native_apis():
    import ctypes as C
    from ctypes import wintypes as W

    from awake_voice.typer.windows import create
    from awake_voice.typer.windows.native import Input, bind

    adapter = create()
    native = adapter._native
    user = native.user
    bind(user, "GetThreadDesktop", W.HANDLE, W.DWORD)
    bind(native.kernel, "GetCurrentThreadId", W.DWORD)
    bind(user, "GetUserObjectInformationW", W.BOOL, W.HANDLE, C.c_int,
         C.c_void_p, W.DWORD, C.POINTER(W.DWORD))
    name = C.create_unicode_buffer(256)
    assert user.GetUserObjectInformationW(
        user.GetThreadDesktop(native.kernel.GetCurrentThreadId()),
        2, name, C.sizeof(name), C.byref(W.DWORD())
    )
    assert name.value.casefold() not in ("", "default", "winlogon", "disconnect")
    assert C.sizeof(Input) == (40 if C.sizeof(C.c_void_p) == 8 else 28)
    assert not native.blocked(os.getpid())

    bind(user, "IsWindowVisible", W.BOOL, W.HWND)
    owner = user.CreateWindowExW(
        0, "STATIC", "", 0x10000000, 0, 0, 400, 200, None, None, None, None
    )
    assert owner
    try:
        foreground = user.GetForegroundWindow()
        with native.preview_window():
            native.show_preview("Live partial")
            preview = native._window
            assert user.GetWindowLongW(preview, -20) & 0x80000  # WS_EX_LAYERED
            assert user.IsWindowVisible(preview)
            assert user.GetForegroundWindow() == foreground
            native.show_preview("")
            assert not user.IsWindowVisible(preview)
        assert native._window is None

        from comtypes import client
        api = load_api(client)
        uia = client.CreateObject(api.CUIAutomation, interface=api.IUIAutomation)
        identities = set()
        for cls, style, expected in [
            ("EDIT", 0x50000080, True),
            ("EDIT", 0x50000880, False),
            ("BUTTON", 0x50000000, False),
        ]:
            control = user.CreateWindowExW(
                0, cls, "", style, 0, 0, 200, 24, owner, None, None, None
            )
            assert control
            runtime_id, editable = adapter._automation.describe(uia.ElementFromHandle(control))
            assert runtime_id and runtime_id not in identities
            identities.add(runtime_id)
            assert editable is expected
    finally:
        user.DestroyWindow(owner)
        adapter.stop()


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("AWAKE_VOICE_WINDOWS_PRIVATE_STATION") != "1",
    reason="requires a separate station because the clipboard is shared across desktops",
)
def test_private_station_clipboard(monkeypatch):
    import ctypes as C
    from ctypes import wintypes as W

    from awake_voice.typer.windows import create
    from awake_voice.typer.windows.native import bind

    adapter = create()
    native = adapter._native
    user = native.user
    bind(user, "GetProcessWindowStation", W.HANDLE)
    bind(user, "GetUserObjectInformationW", W.BOOL, W.HANDLE, C.c_int,
         C.c_void_p, W.DWORD, C.POINTER(W.DWORD))
    name = C.create_unicode_buffer(256)
    assert user.GetUserObjectInformationW(
        user.GetProcessWindowStation(), 2, name, C.sizeof(name), C.byref(W.DWORD())
    )
    if not name.value or name.value.casefold() == "winsta0":
        adapter.stop()
        pytest.skip("Clipboard is shared with the interactive station")
    bind(user, "GetClipboardData", W.HANDLE, W.UINT)
    owner = user.CreateWindowExW(
        0, "STATIC", "", 0, 0, 0, 0, 0, None, None, None, None
    )
    assert owner

    def clipboard_text():
        assert user.OpenClipboard(owner)
        try:
            handle = user.GetClipboardData(13)
            if not handle:
                return None
            address = native.kernel.GlobalLock(handle)
            assert address
            try:
                return C.wstring_at(address)
            finally:
                native.kernel.GlobalUnlock(handle)
        finally:
            user.CloseClipboard()

    from awake_voice.typer.windows import native as bindings

    now = [0]
    monkeypatch.setattr(bindings, "monotonic", lambda: now[0])
    adapter.configure_clipboard("auto_clear")

    def allowed():
        return True

    try:
        assert adapter.copy("Tiếng Việt 😀")
        ours = native._clipboard_item[0]
        assert ours == user.GetClipboardSequenceNumber()
        assert clipboard_text() == "Tiếng Việt 😀"
        now[0] = 59
        native.expire_clipboard()
        assert clipboard_text() == "Tiếng Việt 😀"
        now[0] = 60
        native.expire_clipboard()
        assert clipboard_text() is None

        assert adapter.copy("previous synthetic item")
        ours = native._clipboard_item[0]
        now[0] = 119
        other_writer = bindings.NativeDesktop()
        assert other_writer.copy("new synthetic item", allowed)
        assert native._clipboard_item[0] == ours
        assert user.GetClipboardSequenceNumber() != ours
        now[0] = 120
        native.expire_clipboard()
        assert clipboard_text() == "new synthetic item"

        assert adapter.copy("shutdown synthetic item")
        native.expire_clipboard(force=True)
        assert clipboard_text() is None
        print("native_clipboard_sequence=stable expiry=cleared replacement=preserved shutdown=cleared")
    finally:
        user.DestroyWindow(owner)
        adapter.stop()


def test_selected_hotkey_is_used_for_registration_and_release(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from awake_voice.typer.windows import native

    user = MagicMock()
    user.RegisterHotKey.return_value = True
    user.GetAsyncKeyState.return_value = 0
    monkeypatch.setattr(native.C, "WinDLL", lambda *a, **kw: user, raising=False)
    desktop = native.NativeDesktop("F3")
    monkeypatch.setattr(desktop, "preview_window", nullcontext)

    with desktop.session():
        assert not desktop.hotkey_down()

    user.RegisterHotKey.assert_called_once_with(None, native.HOTKEY_ID, native.MOD_NOREPEAT, 0x72)
    user.GetAsyncKeyState.assert_called_once_with(0x72)
    user.UnregisterHotKey.assert_called_once_with(None, native.HOTKEY_ID)


def test_error_lingers_then_clears_without_typing(desktop, monkeypatch):
    adapter, native, _ = desktop
    tick = [0]
    monkeypatch.setattr("awake_voice.typer.windows.monotonic", lambda: tick[0])
    adapter.capture_target()
    assert native.anchor == (200, 300, 500, 345)
    adapter.feedback("listening")
    adapter._flush_preview()
    adapter.feedback("error", "no_device")
    adapter._flush_preview()
    tick[0] = 3
    adapter._flush_preview()
    assert native.events == [
        ("preview", "Listening…"),
        ("preview", "No microphone available. Connect or enable an input."),
    ]
    tick[0] = 4
    adapter._flush_preview()
    assert native.events[-1] == ("preview", "")


def test_unclassified_control_without_field_never_sends_keys(desktop):
    adapter, native, uia = desktop
    uia.snapshot = lambda pid: ((11,), None, None)
    uia.element = (11, None)
    assert not adapter.insert(adapter.capture_target(), "synthetic")
    assert adapter.copy("synthetic")
    assert native.events == [("clipboard", "synthetic")]


@pytest.mark.parametrize("dpi", [96, 144, 168])
def test_windows_pill_uses_scaled_reference_spacing(dpi):
    scale = dpi / 96
    field = (200, 500, 740, 550)
    x, y, width, height = pill_box((0, 0, 1920, 1080), field, dpi=dpi)
    shadow = round(8 * scale)
    body_height = round(40 * scale)
    assert (x,y) == (200 - shadow, 500 - body_height - round(14 * scale) - shadow)
    assert width == max(540, round(360 * scale)) + 2 * shadow
    assert height == body_height + 2 * shadow


def test_windows_fallback_uses_reference_foreground_center():
    foreground = (200, 170, 1230, 1050)
    x, y, width, height = pill_box((0, 0, 1920, 1080), None, foreground=foreground)
    assert (x, y, width, height) == (455, 852, 520, 56)


def test_live_preview_refreshes_geometry_without_retargeting_delivery(desktop, monkeypatch):
    from concurrent.futures import Future

    adapter, native, uia = desktop
    current_time = [100]
    monkeypatch.setattr("awake_voice.typer.windows.monotonic", lambda: current_time[0])
    frames = []
    requests = []

    def request(pid):
        assert pid == 3
        result = Future()
        requests.append(result)
        return result

    uia.request_snapshot = request
    native.show_preview = lambda frame: frames.append((frame.state, native.anchor))
    original = adapter.capture_target()
    adapter.feedback("listening")
    adapter._flush_preview()
    current_time[0] += .2
    adapter.preview("synthetic")
    adapter._flush_preview()
    assert requests
    moved = (200, 340, 590, 425)
    requests[-1].set_result(((11,), True, Geometry(field=moved)))
    current_time[0] += .01
    adapter._flush_preview()
    assert frames[-1] == ("live", moved)
    uia.element = (12, True)
    assert not adapter.insert(original, "synthetic")


def test_multiline_caret_moves_pill_without_shrinking_field_width():
    from awake_voice.typer.windows.native import field_line

    field = (290, 450, 1110, 650)
    first = field_line(field, (330, 490, 331, 515))
    second = field_line(field, (420, 532, 421, 557))
    assert first == (290, 490, 1110, 515)
    assert second == (290, 532, 1110, 557)
    work = (0, 0, 1920, 1080)
    before = pill_box(work, first, dpi=168)
    after = pill_box(work, second, dpi=168)
    assert before[0] == after[0]
    assert before[1] + 42 == after[1]
    assert before[2:] == after[2:] == (848, 98)


def test_first_listening_paint_does_not_reserve_delivery_uia_slot(desktop):
    from concurrent.futures import Future
    from threading import get_ident

    adapter, native, uia = desktop
    request = Future()
    busy = False
    default_snapshot = uia.snapshot

    def reserve(pid):
        nonlocal busy
        busy = True
        return request

    def capture(pid):
        return (None, None, None) if busy else default_snapshot(pid)

    uia.request_snapshot = reserve
    uia.snapshot = capture
    adapter._preview_thread = get_ident()
    adapter.feedback("listening")
    target = adapter.capture_target()
    assert target is not None
    assert native.anchor == (200, 300, 500, 345)
    assert adapter.insert(target, "synthetic")


def test_first_visible_frame_uses_focused_field(desktop):
    from threading import get_ident

    adapter, native, _ = desktop
    adapter._preview_thread = get_ident()
    paints = []
    native.show_preview = lambda frame: paints.append(native.anchor) if frame else None
    adapter.feedback("listening")
    assert paints == []
    assert adapter.capture_target() is not None
    adapter._flush_preview()
    assert paints == [(200, 300, 500, 345)]


@pytest.mark.parametrize("field,caret", [
    ((150, 570, 1050, 650), (290, 602, 291, 623)),
    ((150, 51, 1050, 76), None),
    (None, (220, 42, 221, 62)),
    ((150, 520, 1050, 650), None),
])
def test_reference_pill_does_not_overlap_field_or_caret(field, caret):
    protected = field or caret
    box = pill_box((0, 0, 1600, 1200), protected, dpi=168, logical_height=96)
    assert box is not None
    x, y, width, height = box
    for rect in (field, caret):
        if rect:
            left, top, right, bottom = rect
            assert x + width <= left or x >= right or y + height <= top or y >= bottom


def test_late_uia_cannot_move_visible_fallback_until_next_take(desktop, monkeypatch):
    from concurrent.futures import Future

    adapter, native, uia = desktop
    now = [100]
    monkeypatch.setattr("awake_voice.typer.windows.monotonic", lambda: now[0])
    full_snapshot = uia.snapshot
    ready = Future()
    ready.set_result(full_snapshot(3))
    uia.request_snapshot = lambda _: ready
    uia.snapshot = lambda _: (None, None, None)
    paints = []
    native.show_preview = lambda frame: paints.append(native.anchor) if frame else None
    adapter.feedback("listening")
    assert adapter.capture_target() is None
    adapter._flush_preview()
    now[0] += .5
    adapter._flush_preview()
    assert paints == [None, None]
    uia.snapshot = full_snapshot
    adapter.feedback("listening")
    assert adapter.capture_target() is not None
    adapter._flush_preview()
    assert paints[-1] == (200, 300, 500, 345)



@pytest.mark.parametrize("metadata_ok", [False, True])
def test_windows_clipboard_publishes_exclusions_before_text(monkeypatch, metadata_ok):
    from types import SimpleNamespace

    from awake_voice.typer.windows.native import CF_UNICODETEXT, NativeDesktop, _PRIVATE_CLIPBOARD_FORMATS

    native = object.__new__(NativeDesktop)
    formats = {name: index for index, name in enumerate(_PRIVATE_CLIPBOARD_FORMATS, 100)}
    native.user = SimpleNamespace(RegisterClipboardFormatW=formats.__getitem__, CreateWindowExW=lambda *args: 1,
                                  OpenClipboard=lambda owner: True, EmptyClipboard=lambda: True,
                                  CloseClipboard=lambda: None, DestroyWindow=lambda owner: None)
    published = []

    def publish(format_id, payload):
        published.append((format_id, payload))
        return metadata_ok

    monkeypatch.setattr(native, "_clipboard_data", publish)
    assert native.copy("fixture", lambda: True) == metadata_ok
    expected = [(code, bytes(4)) for code in formats.values()]
    if metadata_ok:
        expected.append((CF_UNICODETEXT, "fixture".encode("utf-16-le") + b"\0\0"))
    assert published == (expected if metadata_ok else expected[:1])


@pytest.mark.parametrize("replaced", [False, True])
def test_windows_expiry_checks_sequence_while_clipboard_is_locked(monkeypatch, replaced):
    from types import SimpleNamespace

    from awake_voice.typer.windows import native as bindings

    now = [59]
    events = []
    native = object.__new__(bindings.NativeDesktop)
    native._clipboard_item = (1, 60, 100, b"marker")
    native._has_clipboard_marker = lambda format_id, marker: True
    native.user = SimpleNamespace(
        OpenClipboard=lambda handle: events.append("open") or True,
        GetClipboardSequenceNumber=lambda: 2 if replaced else 1,
        EmptyClipboard=lambda: events.append("clear") or True,
        CloseClipboard=lambda: events.append("close"),
    )
    monkeypatch.setattr(bindings, "monotonic", lambda: now[0])
    native.expire_clipboard()
    assert not events
    now[0] = 60
    native.expire_clipboard()
    assert events == (["open", "close"] if replaced else ["open", "clear", "close"])
    assert native._clipboard_item is None


def test_windows_expiry_warns_when_lock_is_unavailable(monkeypatch, caplog):
    from types import SimpleNamespace

    from awake_voice.typer.windows import native as bindings

    native = object.__new__(bindings.NativeDesktop)
    native._clipboard_item = (1, 60, 100, b"marker")
    native._clipboard_expiry_warned = False
    native.user = SimpleNamespace(OpenClipboard=lambda handle: False)
    monkeypatch.setattr(bindings, "monotonic", lambda: 60)
    native.expire_clipboard()
    native.expire_clipboard(force=True)
    assert native._clipboard_item == (1, 60, 100, b"marker")
    assert caplog.text.count("Could not clear the copied dictation automatically") == 1


def test_windows_expiry_preserves_replacement_before_sequence_snapshot(monkeypatch):
    from types import SimpleNamespace

    from awake_voice.typer.windows import native as bindings

    calls = []
    native = object.__new__(bindings.NativeDesktop)
    native._clipboard_item = (2, 60, 100, b"marker")
    native._has_clipboard_marker = lambda format_id, marker: False
    native.user = SimpleNamespace(
        OpenClipboard=lambda handle: True,
        GetClipboardSequenceNumber=lambda: 2,
        EmptyClipboard=lambda: calls.append("erase") or True,
        CloseClipboard=lambda: None,
    )
    monkeypatch.setattr(bindings, "monotonic", lambda: 60)
    native.expire_clipboard()
    assert calls == []
    assert native._clipboard_item is None
