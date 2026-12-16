"""AppKit, Accessibility and Quartz calls confined to the desktop main thread."""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from time import monotonic

from PIL import ImageFont

from ..pill import PillFrame, pill_label
from ..windows import reference_pill
from ..windows.anchor import field_ok, overlaps, pill_box, pill_width


@dataclass(frozen=True)
class Focus:
    pid: int
    window: object
    element: object
    editability: str


@dataclass(frozen=True)
class KeyEvent:
    kind: str
    key: str | None = None
    modified: bool = False
    repeat: bool = False


# Carbon virtual key codes identify the standard keys independently of layout.
_KEYS = {120: "f2", 53: "esc"}
_NON_TEXT_ROLES = {
    "AXButton", "AXCheckBox", "AXImage", "AXLink", "AXMenu",
    "AXMenuBar", "AXMenuItem", "AXPopUpButton", "AXRadioButton",
    "AXScrollBar", "AXSlider", "AXStaticText", "AXTab", "AXToolbar",
}
_TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}


@lru_cache(maxsize=32)
def _font(bold, size):
    try:
        return ImageFont.truetype("/System/Library/Fonts/SFNS.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


class NativeDesktop:
    def __init__(self):
        import AppKit
        import ApplicationServices
        import Quartz
        import objc

        self.appkit = AppKit
        self.ax = ApplicationServices
        self.quartz = Quartz
        self.objc = objc
        self._panel = None
        self._image_view = None
        self._anchor = None
        self._caret = None
        self._foreground = None
        self._pointer = None
        self._take_lines = 1
        self._take_focus = None
        self._anchor_valid = True
        self._refresh_at = 0.0
        self._callbacks = deque()

    def permissions(self):
        import AVFoundation as av

        microphone = av.AVCaptureDevice.authorizationStatusForMediaType_(av.AVMediaTypeAudio)
        microphone_status = {
            av.AVAuthorizationStatusAuthorized: "granted",
            av.AVAuthorizationStatusDenied: "denied",
            av.AVAuthorizationStatusRestricted: "restricted",
            av.AVAuthorizationStatusNotDetermined: "not_determined",
        }
        return {
            "accessibility": "granted" if self._can_post() else "denied",
            "input_monitoring": "granted" if self.quartz.CGPreflightListenEventAccess() else "denied",
            "microphone": microphone_status.get(microphone, "unknown"),
        }

    def _can_post(self):
        return self.ax.AXIsProcessTrusted() and self.quartz.CGPreflightPostEventAccess()

    @contextmanager
    def hotkey(self, handle):
        q = self.quartz
        unavailable = [
            name for name, granted in (
                ("Accessibility", self._can_post()),
                ("Input Monitoring", q.CGPreflightListenEventAccess()),
            )
            if not granted
        ]
        if unavailable:
            raise RuntimeError("macOS permissions unavailable: " + ", ".join(unavailable))

        modifiers = (
            q.kCGEventFlagMaskCommand | q.kCGEventFlagMaskAlternate
            | q.kCGEventFlagMaskControl | q.kCGEventFlagMaskShift
        )

        def callback(_proxy, kind, event, _info):
            if kind in (q.kCGEventTapDisabledByTimeout, q.kCGEventTapDisabledByUserInput):
                handle(KeyEvent("interrupted"))
                q.CGEventTapEnable(tap, True)
                return event
            keycode = q.CGEventGetIntegerValueField(event, q.kCGKeyboardEventKeycode)
            key = _KEYS.get(keycode)
            if key is None:
                return event
            down = kind == q.kCGEventKeyDown
            handled = handle(KeyEvent(
                "down" if down else "up",
                key,
                bool(q.CGEventGetFlags(event) & modifiers),
                down and bool(q.CGEventGetIntegerValueField(event, q.kCGKeyboardEventAutorepeat)),
            ))
            return None if handled else event

        mask = (1 << q.kCGEventKeyDown) | (1 << q.kCGEventKeyUp)
        tap = q.CGEventTapCreate(
            q.kCGSessionEventTap, q.kCGHeadInsertEventTap, q.kCGEventTapOptionDefault,
            mask, callback, None,
        )
        if tap is None:
            raise RuntimeError("Cannot open the macOS keyboard event tap in this session.")
        source = None
        loop = q.CFRunLoopGetCurrent()
        try:
            source = q.CFMachPortCreateRunLoopSource(None, tap, 0)
            if source is None:
                raise RuntimeError("Cannot attach the macOS keyboard event tap.")
            q.CFRunLoopAddSource(loop, source, q.kCFRunLoopCommonModes)
            q.CGEventTapEnable(tap, True)
            yield
        finally:
            q.CGEventTapEnable(tap, False)
            if source is not None:
                q.CFRunLoopRemoveSource(loop, source, q.kCFRunLoopCommonModes)
            q.CFMachPortInvalidate(tap)

    def defer(self, callback):
        self._callbacks.append(callback)

    def pump(self, dispatch):
        with self.objc.autorelease_pool():
            q = self.quartz
            q.CFRunLoopRunInMode(q.kCFRunLoopDefaultMode, 0.025, True)
            # AX queries from the core can take longer than an event tap callback.
            while self._callbacks:
                self._callbacks.popleft()()
            dispatch()

    def _attribute(self, element, attribute):
        error, value = self.ax.AXUIElementCopyAttributeValue(element, attribute, None)
        return value if error == self.ax.kAXErrorSuccess else None

    def capture_focus(self):
        ax = self.ax
        front = self.appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is None:
            return None
        pid = front.processIdentifier()
        app = ax.AXUIElementCreateApplication(pid)
        ax.AXUIElementSetMessagingTimeout(app, 0.15)
        window = self._attribute(app, ax.kAXFocusedWindowAttribute)
        element = self._attribute(app, ax.kAXFocusedUIElementAttribute)
        if element is None:
            return Focus(pid, window, None, "unknown")
        return Focus(pid, window, element, self._editability(element))

    def _editability(self, element):
        ax = self.ax
        role = self._attribute(element, ax.kAXRoleAttribute)
        subrole = self._attribute(element, ax.kAXSubroleAttribute)
        if role in _NON_TEXT_ROLES or subrole == "AXSecureTextField":
            return "blocked"
        attributes = (ax.kAXSelectedTextAttribute, ax.kAXValueAttribute)
        statuses = [ax.AXUIElementIsAttributeSettable(element, attr, None) for attr in attributes]
        if role in _TEXT_ROLES:
            if any(error == ax.kAXErrorSuccess and writable for error, writable in statuses):
                return "editable"
            if all(error in (ax.kAXErrorSuccess, ax.kAXErrorAttributeUnsupported) for error, _ in statuses):
                return "blocked"
        return "unknown"

    def same_element(self, first, second):
        return self.quartz.CFEqual(first, second)

    def post_text(self, pid, text):
        q = self.quartz
        if not self._can_post():
            return False
        events = []
        try:
            for start in range(0, len(text), 10):
                chunk = text[start:start + 10]
                units = len(chunk.encode("utf-16-le")) // 2
                for down in (True, False):
                    event = q.CGEventCreateKeyboardEvent(None, 0, down)
                    if event is None:
                        return False
                    q.CGEventSetFlags(event, 0)
                    q.CGEventKeyboardSetUnicodeString(event, units, chunk)
                    events.append(event)
        except (ValueError, TypeError):
            return False
        front = self.appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is None or front.processIdentifier() != pid:
            return False
        for event in events:
            q.CGEventPostToPid(pid, event)
        return bool(events)

    def copy(self, text):
        n = self.appkit
        pasteboard = n.NSPasteboard.generalPasteboard()
        item = n.NSPasteboardItem.alloc().init()
        for marker in ("org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType"):
            if not item.setData_forType_(n.NSData.data(), marker):
                return False
        if not item.setString_forType_(text, n.NSPasteboardTypeString):
            return False
        pasteboard.prepareForNewContentsWithOptions_(n.NSPasteboardContentsCurrentHostOnly)
        return bool(pasteboard.writeObjects_([item]))

    def _caret_rect(self, element):
        ax = self.ax
        selection = self._attribute(element, ax.kAXSelectedTextRangeAttribute)
        if selection is None:
            return None
        error, bounds = ax.AXUIElementCopyParameterizedAttributeValue(
            element, ax.kAXBoundsForRangeParameterizedAttribute, selection, None
        )
        if error != ax.kAXErrorSuccess or bounds is None:
            return None
        ok, rect = ax.AXValueGetValue(bounds, ax.kAXValueCGRectType, None)
        if ok and rect.size.width >= 0 and rect.size.height > 0:
            x, y = rect.origin.x, rect.origin.y
            return x, y, x + max(1, rect.size.width), y + rect.size.height
        return None

    def _element_rect(self, element):
        if element is None:
            return None
        ax = self.ax
        position = self._attribute(element, ax.kAXPositionAttribute)
        size = self._attribute(element, ax.kAXSizeAttribute)
        if position is None or size is None:
            return None
        point_ok, point = ax.AXValueGetValue(position, ax.kAXValueCGPointType, None)
        size_ok, extent = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
        if point_ok and size_ok and extent.width > 0 and extent.height > 0:
            return point.x, point.y, point.x + extent.width, point.y + extent.height
        return None

    def _capture_geometry(self, focus):
        self._foreground = self._element_rect(focus.window)
        self._caret = self._caret_rect(focus.element)
        field = self._element_rect(focus.element) if focus.editability == "editable" or self._caret else None
        if field is not None and not field_ok(field, self._foreground, None)[0]:
            field = None
        self._anchor = field or self._caret
        return self._anchor is not None

    def anchor(self, focus):
        self._anchor = None
        self._caret = None
        self._foreground = None
        self._pointer = self.appkit.NSEvent.mouseLocation()
        self._take_lines = 1
        self._take_focus = None
        self._anchor_valid = True
        self._refresh_at = monotonic() + 0.25
        if focus is None or focus.element is None or focus.editability == "blocked":
            self._foreground = self._element_rect(focus.window) if focus else None
            return False
        if not self._capture_geometry(focus):
            return False
        self._take_focus = focus
        return True

    def _refresh_anchor(self):
        saved = self._take_focus
        if saved is None or monotonic() < self._refresh_at:
            return self._anchor_valid
        self._refresh_at = monotonic() + 0.25
        current = self.capture_focus()
        self._anchor_valid = (
            current is not None and current.pid == saved.pid and current.editability != "blocked"
            and current.element is not None and self.same_element(current.element, saved.element)
            and (saved.window is None or
                 (current.window is not None and self.same_element(current.window, saved.window)))
            and self._capture_geometry(current)
        )
        return self._anchor_valid

    def _layout(self, frame):
        n = self.appkit
        screens = n.NSScreen.screens()
        if not screens:
            return None
        primary = screens[0].frame()
        origin = primary.origin.y + primary.size.height
        target = self._caret or self._anchor or self._foreground
        if target is None:
            point = self._pointer or n.NSEvent.mouseLocation()
        else:
            left, top, right, bottom = target
            point = n.NSMakePoint((left + right) / 2, origin - (top + bottom) / 2)
        screen = next((item for item in screens if n.NSPointInRect(point, item.frame())),
                      n.NSScreen.mainScreen() or screens[0])
        visible = screen.visibleFrame()
        left, bottom = visible.origin.x, visible.origin.y
        work = (left, origin - bottom - visible.size.height, left + visible.size.width, origin - bottom)
        if visible.size.width <= 2 * reference_pill.M:
            return None
        width = pill_width(work, self._anchor, reference_pill.BASE_DPI) + 2 * reference_pill.M
        scale = screen.backingScaleFactor()
        state = "done" if frame.state in ("final", "copied") else frame.state
        active = state in reference_pill.ACTIVE
        words = frame.text if active else ""
        label = pill_label(frame) if state == "done" or not frame.text else frame.text if state == "error" else ""
        picture = reference_pill.render(
            state, words, label, ("cancel",) if active else (), width=round(width * scale),
            levels=frame.levels, elapsed_s=frame.elapsed, min_lines=self._take_lines,
            dpi=round(reference_pill.BASE_DPI * scale), font=_font,
        )
        if active:
            self._take_lines = picture.lines
        height = reference_pill.pill_height(picture.lines)
        box = pill_box(work, self._anchor, foreground=self._foreground, logical_height=height)
        if box is None or overlaps(box, self._caret):
            return None
        x, y, width, height = box
        if y + height > work[3]:
            return None
        return n.NSMakeRect(x, origin - y - height, width, height), picture

    def show(self, frame):
        if not frame:
            self.hide()
            return
        if isinstance(frame, str):
            frame = PillFrame("live", frame)
        if frame.state == "pending_copy":
            self.anchor(None)
        layout = self._layout(frame) if self._refresh_anchor() else None
        if layout is None:
            self.hide()
            return
        rect, picture = layout
        n = self.appkit
        width, height = rect.size.width, rect.size.height
        if self._panel is None:
            app = n.NSApplication.sharedApplication()
            app.setActivationPolicy_(n.NSApplicationActivationPolicyAccessory)
            self._panel = n.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                rect, n.NSWindowStyleMaskBorderless | n.NSWindowStyleMaskNonactivatingPanel,
                n.NSBackingStoreBuffered, False,
            )
            self._panel.setLevel_(n.NSFloatingWindowLevel)
            self._panel.setHidesOnDeactivate_(False)
            self._panel.setIgnoresMouseEvents_(True)
            self._panel.setOpaque_(False)
            self._panel.setBackgroundColor_(n.NSColor.clearColor())
            self._panel.setCollectionBehavior_(
                n.NSWindowCollectionBehaviorCanJoinAllSpaces
                | n.NSWindowCollectionBehaviorFullScreenAuxiliary
            )
            self._image_view = n.NSImageView.alloc().initWithFrame_(n.NSMakeRect(0, 0, width, height))
            self._image_view.setImageScaling_(n.NSImageScaleAxesIndependently)
            self._panel.contentView().addSubview_(self._image_view)
        self._panel.setFrame_display_(rect, False)
        self._image_view.setFrame_(n.NSMakeRect(0, 0, width, height))
        png = BytesIO()
        picture.save(png, format="PNG")
        data = png.getvalue()
        self._image_view.setImage_(n.NSImage.alloc().initWithData_(n.NSData.dataWithBytes_length_(data, len(data))))
        self._panel.orderFrontRegardless()

    def hide(self):
        if self._panel is not None:
            self._panel.orderOut_(None)
            self._image_view.setImage_(None)
