"""Where the pill goes: the rectangle of the text field that has keyboard focus (UI Automation, read-only), re-read on every press.

Chromium-based composers expose their focused editor and its screen rectangle through UI Automation.
Fallback (no UIA answer in time, no field, rect not inside the foreground window): bottom centre of the foreground window
(where a chat composer sits), never the top of the screen. Read-only: no focus change, no input, nothing stored but numbers.
"""
from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes as W

from .reference_pill import M, PILL_H, PILL_W

UIA_EDIT, UIA_DOCUMENT, UIA_CUSTOM, UIA_GROUP = 50004, 50030, 50025, 50026
_local = threading.local()


def _uia():
    u = getattr(_local, 'uia', None)
    if u is None:
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        comtypes.client.GetModule('UIAutomationCore.dll')
        from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation
        u = comtypes.client.CreateObject(CUIAutomation._reg_clsid_, interface=IUIAutomation)
        _local.uia = u
    return u


def _is_text(el) -> bool:
    try:
        return bool(el.GetCurrentPropertyValue(30040))   # IsValuePatternAvailable / editable text
    except Exception:
        return False


def _focused_desc(el, u):
    from comtypes.gen.UIAutomationClient import TreeScope_Descendants
    try:
        f = el.FindFirst(TreeScope_Descendants, u.CreatePropertyCondition(30008, True))   # HasKeyboardFocus
        return f
    except Exception:
        return None


def focused_element(uia):
    """Select the focused edit, descending through Chromium document and pane hosts."""
    el = uia.GetFocusedElement()
    if el and int(el.CurrentControlType) in (UIA_DOCUMENT, 50033) and not _is_text(el):
        return _focused_desc(el, uia) or el
    return el


def warm_up() -> None:
    """First UIA query turns Chromium/Electron accessibility on; do it at app start so the first press finds the field."""
    try:
        focused_field(timeout_s=1.0)
    except Exception:
        pass


def field_rect_in_window(hwnd: int, timeout_s: float = 1.0):
    """Test/bench: rect of the keyboard-focused element inside a given (possibly hidden) window, via ElementFromHandle."""
    box = {}

    def read():
        try:
            root = _uia().ElementFromHandle(hwnd)
            el = _focused_desc(root, _uia())
            if el is not None:
                r = el.CurrentBoundingRectangle
                box['rect'] = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                box['ct'] = int(el.CurrentControlType)
        except Exception as e:
            box['err'] = type(e).__name__
    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout_s)
    return box


def foreground_rect():
    u32 = ctypes.windll.user32
    hwnd = u32.GetForegroundWindow()
    r = W.RECT()
    if hwnd and u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return hwnd, (r.left, r.top, r.right, r.bottom)
    return hwnd, None


def focused_field(timeout_s: float = 0.4) -> dict:
    """{'rect': (l,t,r,b) | None, 'source': 'uia' | 'fallback', 'control_type', 'why'} for the focused text field."""
    hwnd, win = foreground_rect()
    out = {'rect': None, 'source': 'fallback', 'window': win, 'control_type': None, 'why': ''}
    box = {}

    def read():
        try:
            el = focused_element(_uia())
            r = el.CurrentBoundingRectangle
            box.update(rect=(int(r.left), int(r.top), int(r.right), int(r.bottom)), ct=int(el.CurrentControlType),
                       pid=int(el.CurrentProcessId))
        except Exception as e:
            box['err'] = type(e).__name__
    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        out['why'] = 'uia_timeout'
        return out
    if 'rect' not in box:
        out['why'] = 'uia_error:' + box.get('err', '?')
        return out
    out['control_type'] = box['ct']
    ok, why = field_ok(box['rect'], win, box['ct'])
    if ok:
        out.update(rect=box['rect'], source='uia')
    out['why'] = why
    return out


def field_ok(rect, win, control_type):
    """Pure check: a usable text-field rectangle inside the foreground window, not the whole window."""
    l, t, r, b = rect
    if r - l < 40 or b - t < 10:
        return False, 'empty_rect'
    if win is None:
        return True, ''
    wl, wt_, wr, wb = win
    if l < wl - 4 or r > wr + 4 or t < wt_ - 4 or b > wb + 4:
        return False, 'outside_window'
    if (r - l) * (b - t) > 0.6 * max(1, (wr - wl) * (wb - wt_)):
        return False, 'whole_window'
    return True, ''


def place_above(field, work, width_min=360, width_max=760, h=40, gap=14, margin=8):
    """Pure: pill (x, y, w) for a field rect: just above its top edge, left-aligned, the field's width (clamped), inside work."""
    l, t, r, b = field
    w = max(width_min, min(width_max, r - l))
    x = l
    y = t - gap - h
    wl, wtop, wr, wb = work
    x = max(wl + margin, min(x, wr - margin - w))
    if y < wtop + margin:          # no room above (field at the top): go just below the field
        y = b + gap
    return x, y, w


def place_fallback(win, work, w=520, h=40, from_bottom=150, margin=8):
    """Pure: bottom centre of the foreground window (chat composers sit there); never the screen top."""
    wl, wtop, wr, wb = work
    if win is None:
        return (wl + wr) // 2 - w // 2, wb - from_bottom - h, w
    l, t, r, b = win
    x = (l + r) // 2 - w // 2
    y = min(b, wb) - from_bottom - h
    x = max(wl + margin, min(x, wr - margin - w))
    y = max(wtop + margin, min(y, wb - margin - h))
    return x, y, w


def pill_width(work, line, dpi):
    scale = dpi / 96
    margin = round(M * scale)
    available = max(1, work[2] - work[0] - 2 * margin)
    if line is None:
        return min(round((PILL_W - 2 * M) * scale), available)
    minimum = min(round(360 * scale), available)
    maximum = min(round(760 * scale), available)
    return max(minimum, min(maximum, line[2] - line[0]))


def pill_box(work, line, *, foreground=None, dpi=96, logical_height=PILL_H):
    scale = dpi / 96
    margin = round(M * scale)
    body_height = round((logical_height - 2 * M) * scale)
    body_width = pill_width(work, line, dpi)
    if line is None:
        x, y, _ = place_fallback(foreground, work, w=body_width, h=body_height,
                                 from_bottom=round(150 * scale), margin=margin)
    else:
        x, y, _ = place_above(line, work, width_min=body_width, width_max=body_width,
                              h=body_height, gap=round(14 * scale), margin=margin)
    y = min(y, work[3] - margin - body_height)
    top = max(work[1], y - margin)
    height = body_height + 2 * margin
    if line and top < line[3] and top + height > line[1]:
        return None
    return x - margin, top, body_width + 2 * margin, height


def overlaps(box, bounds):
    if bounds is None:
        return False
    x, y, width, height = box
    left, top, right, bottom = bounds
    return x < right and x + width > left and y < bottom and y + height > top


def field_line(field, caret):
    if caret is None:
        return field
    if field is None:
        return caret
    return field[0], caret[1], field[2], caret[3]
