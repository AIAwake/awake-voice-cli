from contextlib import contextmanager
from threading import Thread, current_thread, main_thread

import pytest

from awake_voice.typer.macos import MacDesktop
from awake_voice.typer.macos._native import Focus, KeyEvent


class FakeDesktop:
    def __init__(self):
        self.focus = Focus(42, "window", "editor", "editable")
        self.messages = []
        self.events = []
        self.clipboard_ok = True
        self.post_ok = True

    @contextmanager
    def hotkey(self, handle):
        self.handle = handle
        yield

    def defer(self, callback):
        callback()

    def pump(self, dispatch):
        if self.events:
            self.events.pop(0)(self.handle)
        dispatch()

    def capture_focus(self):
        assert current_thread() is main_thread()
        return self.focus

    def anchor(self, focus):
        assert current_thread() is main_thread()
        return bool(focus and focus.element and focus.editability != "blocked")

    def show(self, frame):
        assert current_thread() is main_thread()
        self.messages.append(("show", frame.text))

    def hide(self):
        assert current_thread() is main_thread()
        self.messages.append(("hide",))

    def same_element(self, first, second):
        return first == second

    def post_text(self, pid, text):
        self.messages.append(("post", pid, text))
        return self.post_ok

    def copy(self, text):
        self.messages.append(("copy", text))
        return self.clipboard_ok


def test_hotkey_edges_and_escape():
    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    edges = []

    def events(handle):
        assert not handle(KeyEvent("down", "f2", modified=True))
        assert not handle(KeyEvent("up", "f2"))
        assert handle(KeyEvent("down", "f2"))
        assert handle(KeyEvent("down", "f2", repeat=True))
        assert handle(KeyEvent("up", "f2", modified=True))
        assert not handle(KeyEvent("down", "esc"))
        assert not handle(KeyEvent("down", "esc", repeat=True))
        assert handle(KeyEvent("down", "f2"))
        assert not handle(KeyEvent("interrupted"))
        assert not handle(KeyEvent("up", "f2"))
        adapter.stop()

    desktop.events.append(events)
    adapter.run(*(lambda name=name: edges.append(name) for name in ("down", "up", "cancel")))
    assert edges == ["down", "up", "cancel", "down", "cancel"]


@pytest.mark.parametrize(
    "kind, changed_focus, escape, post_ok, expected_messages",
    [
        ("editable", None, False, True, [("post", 42, "café 😀")]),
        ("editable", None, False, False, [("post", 42, "café 😀"), ("copy", "café 😀")]),
        ("unknown", None, False, True, [("copy", "café 😀")]),
        ("blocked", None, False, True, [("copy", "café 😀")]),
        ("editable", Focus(43, "window", "editor", "editable"), False, True, [("copy", "café 😀")]),
        ("editable", Focus(42, "other window", "editor", "editable"), False, True, [("copy", "café 😀")]),
        ("editable", Focus(42, "window", "other control", "editable"), False, True, [("copy", "café 😀")]),
        ("editable", Focus(42, "window", None, "unknown"), False, True, [("copy", "café 😀")]),
        ("editable", None, True, True, []),
    ],
)
def test_fake_core_delivery(kind, changed_focus, escape, post_ok, expected_messages):
    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    desktop.focus = Focus(42, "window", "editor", kind)
    desktop.post_ok = post_ok
    state = {}

    def down():
        state["target"] = adapter.capture_target()
        adapter.preview("ca")

    def up():
        text = "café 😀"
        if not state.get("cancelled") and not adapter.insert(state["target"], text):
            assert adapter.copy(text)
        adapter.clear_preview()
        adapter.stop()

    def events(handle):
        assert handle(KeyEvent("down", "f2"))
        if changed_focus:
            desktop.focus = changed_focus
        if escape:
            handle(KeyEvent("down", "esc"))
            assert not adapter.insert(state["target"], "late")
            assert not adapter.copy("late")
        assert handle(KeyEvent("up", "f2"))

    desktop.events.append(events)
    adapter.run(down, up, lambda: state.update(cancelled=True))
    assert desktop.messages[:1] == [("show", "ca")]
    assert desktop.messages[1:-2] == expected_messages
    assert desktop.messages[-2:] == [("hide",), ("hide",)]


def test_worker_calls_are_delivered_on_main_thread():
    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    result = []
    errors = []

    def worker():
        try:
            target = adapter.capture_target()
            adapter.preview("partial")
            result.append(adapter.insert(target, "final"))
        except Exception as error:
            errors.append(error)
        finally:
            adapter.stop()

    thread = Thread(target=worker)
    desktop.events.append(lambda handle: handle(KeyEvent("down", "f2")))
    adapter.run(thread.start, lambda: None, lambda: None)
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert not errors
    assert result == [True]
    assert desktop.messages == [("show", "partial"), ("post", 42, "final"), ("hide",)]


def test_press_ignored_by_core_preserves_original_take():
    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    targets = []

    def down():
        if not targets:
            targets.append(adapter.capture_target())

    def events(handle):
        handle(KeyEvent("down", "f2"))
        handle(KeyEvent("up", "f2"))
        handle(KeyEvent("down", "f2"))
        assert adapter.insert(targets[0], "final")
        adapter.stop()

    desktop.events.append(events)
    adapter.run(down, lambda: None, lambda: None)
    assert desktop.messages == [("post", 42, "final"), ("hide",)]


def test_unknown_focused_field_declines_insertion_without_touching_clipboard():
    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    desktop.focus = Focus(42, "window", "editor", "unknown")

    def down():
        assert not adapter.insert(adapter.capture_target(), "final")
        adapter.stop()

    desktop.events.append(lambda handle: handle(KeyEvent("down", "f2")))
    adapter.run(down, lambda: None, lambda: None)
    assert desktop.messages == [("hide",)]


def test_quartz_events_without_registering_a_tap(monkeypatch):
    q = pytest.importorskip("Quartz")
    pytest.importorskip("ApplicationServices")
    from awake_voice.typer.macos._native import NativeDesktop

    native = NativeDesktop()
    callbacks = []
    enabled = []
    observed = []
    monkeypatch.setattr(native, "_can_post", lambda: True)
    monkeypatch.setattr(q, "CGPreflightListenEventAccess", lambda: True)
    monkeypatch.setattr(q, "CGEventTapCreate", lambda *args: callbacks.append(args[4]) or "tap")
    monkeypatch.setattr(q, "CGEventTapEnable", lambda _, value: enabled.append(value))
    monkeypatch.setattr(q, "CFMachPortCreateRunLoopSource", lambda *_: "source")
    for name in ("CFRunLoopAddSource", "CFRunLoopRemoveSource", "CFMachPortInvalidate"):
        monkeypatch.setattr(q, name, lambda *_: None)

    def handle(event):
        observed.append(event)
        return event.key == "f2"

    with native.hotkey(handle):
        callback, = callbacks
        down = q.CGEventCreateKeyboardEvent(None, 120, True)
        q.CGEventSetFlags(down, q.kCGEventFlagMaskSecondaryFn)
        assert callback(None, q.kCGEventKeyDown, down, None) is None
        q.CGEventSetIntegerValueField(down, q.kCGKeyboardEventAutorepeat, 1)
        assert callback(None, q.kCGEventKeyDown, down, None) is None
        up = q.CGEventCreateKeyboardEvent(None, 120, False)
        assert callback(None, q.kCGEventKeyUp, up, None) is None
        escape = q.CGEventCreateKeyboardEvent(None, 53, True)
        assert callback(None, q.kCGEventKeyDown, escape, None) is escape
        callback(None, q.kCGEventTapDisabledByTimeout, None, None)

    assert enabled == [True, True, False]
    assert observed == [
        KeyEvent("down", "f2"), KeyEvent("down", "f2", repeat=True),
        KeyEvent("up", "f2"), KeyEvent("down", "esc"), KeyEvent("interrupted"),
    ]


def test_native_post_builds_unicode_events_without_sending_input(monkeypatch):
    q = pytest.importorskip("Quartz")
    pytest.importorskip("ApplicationServices")
    from types import SimpleNamespace

    from awake_voice.typer.macos._native import NativeDesktop

    native = NativeDesktop()
    front = SimpleNamespace(processIdentifier=lambda: 42)
    workspace = SimpleNamespace(frontmostApplication=lambda: front)
    native.appkit = SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace))
    monkeypatch.setattr(native, "_can_post", lambda: True)
    posted = []
    monkeypatch.setattr(q, "CGEventPostToPid", lambda pid, event: posted.append((pid, event)))

    text = "012345678😀café"
    assert native.post_text(42, text)
    assert [pid for pid, _ in posted] == [42] * 4
    assert [q.CGEventKeyboardGetUnicodeString(event, 20, None, None) for _, event in posted] == [
        (11, "012345678😀"), (11, "012345678😀"), (4, "café"), (4, "café"),
    ]
    assert not native.post_text(43, text)
    assert len(posted) == 4


def test_unrecognized_mac_field_uses_clipboard_without_posting():
    desktop = FakeDesktop()
    desktop.focus = Focus(42, "window", "toolbar group", "unknown")
    desktop.anchor = lambda focus: False
    adapter = MacDesktop(desktop)

    def take(handle):
        assert handle(KeyEvent("down", "f2"))
        assert handle(KeyEvent("up", "f2"))
        adapter.stop()

    def release():
        assert not adapter.insert(targets[0], "synthetic")
        assert adapter.copy("synthetic")

    targets = []
    desktop.events.append(take)
    adapter.run(lambda: targets.append(adapter.capture_target()), release, lambda: None)
    assert desktop.messages == [("copy", "synthetic"), ("hide",)]


def test_first_listening_frame_paints_after_focus_capture():
    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    real_show = desktop.show
    anchored = False

    def anchor(focus):
        nonlocal anchored
        anchored = True
        return True

    def show(frame):
        assert anchored
        real_show(frame)
        adapter.stop()

    desktop.anchor = anchor
    desktop.show = show

    def down():
        adapter.feedback("listening")
        assert desktop.messages == []
        adapter.capture_target()

    desktop.events.append(lambda handle: handle(KeyEvent("down", "f2")))
    adapter.run(down, lambda: None, lambda: None)
    assert desktop.messages == [("show", ""), ("hide",)]


@pytest.mark.parametrize("field, caret, expected", [
    ((120, 300, 560, 475), (230, 408, 231, 426), (112, 238, 456, 56)),
    ((120, 45, 560, 175), (230, 115, 231, 133), (112, 181, 456, 56)),
    ((120, 45, 560, 875), (230, 115, 231, 133), None),
    ((104, 45, 1100, 850), (230, 408, 231, 426), (222, 346, 376, 56)),
    ((100, 45, 1100, 900), None, (340, 702, 520, 56)),
])
def test_mac_layout_matches_windows_and_protects_whole_field(field, caret, expected):
    from types import SimpleNamespace

    from awake_voice.typer.macos._native import NativeDesktop, _font
    from awake_voice.typer.pill import PillFrame
    from awake_voice.typer.windows import reference_pill

    geometry = SimpleNamespace(origin=SimpleNamespace(x=0, y=0),
                               size=SimpleNamespace(width=1440, height=900))
    screen = SimpleNamespace(frame=lambda: geometry, visibleFrame=lambda: geometry,
                             backingScaleFactor=lambda: 1)
    window = (100, 45, 1100, 900)
    native = object.__new__(NativeDesktop)
    native.appkit = SimpleNamespace(
        NSScreen=SimpleNamespace(screens=lambda: [screen], mainScreen=lambda: screen),
        NSEvent=SimpleNamespace(mouseLocation=lambda: (0, 0)),
        NSMakePoint=lambda x, y: (x, y), NSPointInRect=lambda point, rect: True,
        NSMakeRect=lambda x, y, w, h: (x, y, w, h),
    )
    native._element_rect = {"window": window, "editor": field}.get
    native._caret_rect = lambda element: caret
    native.anchor(Focus(42, "window", "editor", "editable"))
    frame = PillFrame("live", "synthetic words", 3)
    layout = native._layout(frame)
    if expected is None:
        assert layout is None
        return
    rect, picture = layout
    x, y, width, height = expected
    assert rect == (x, 900 - y - height, width, height)
    reference = reference_pill.render("live", frame.text, actions=("cancel",),
                                      width=width, elapsed_s=3, font=_font)
    assert picture.tobytes() == reference.tobytes()


def test_mac_clipboard_adds_privacy_markers_before_writing():
    from types import SimpleNamespace

    from awake_voice.typer.macos._native import NativeDesktop

    calls = []
    item = SimpleNamespace(
        setData_forType_=lambda data, kind: calls.append(kind) or True,
        setString_forType_=lambda text, kind: calls.append(kind) or True,
    )
    board = SimpleNamespace(prepareForNewContentsWithOptions_=lambda options: calls.append(options),
                            writeObjects_=lambda items: calls.append("publish") or True)
    native = object.__new__(NativeDesktop)
    native.appkit = SimpleNamespace(
        NSPasteboard=SimpleNamespace(generalPasteboard=lambda: board),
        NSPasteboardItem=SimpleNamespace(alloc=lambda: SimpleNamespace(init=lambda: item)),
        NSData=SimpleNamespace(data=lambda: b""), NSPasteboardTypeString="text",
        NSPasteboardContentsCurrentHostOnly="current-host-only",
    )
    assert native.copy("fixture")
    assert calls == ["org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType",
                     "text", "current-host-only", "publish"]


def test_mac_rejects_auto_clear_without_touching_clipboard():
    from awake_voice.settings import SettingsError

    desktop = FakeDesktop()
    adapter = MacDesktop(desktop)
    with pytest.raises(SettingsError, match="only on Windows"):
        adapter.configure_clipboard("auto_clear")
    assert desktop.messages == []
