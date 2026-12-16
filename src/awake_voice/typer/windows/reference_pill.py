"""Floating live-words pill (option A): dark rounded pill, never takes focus or keyboard.

The renderer paints PIL images. The Windows popup is layered and does not activate.
UI strings Vietnamese with diacritics. Never logs or stores dictated text (snapshot keeps only the char count).
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import wintypes as wt

from PIL import Image, ImageDraw, ImageFont

BASE_DPI = 96
PILL_W = 520                # default window width incl. the shadow margin; the real width follows the focused field
PILL_H = 56                 # 1 line: 40 px pill + 8 px shadow margin above and below
LINE_H = 20                 # each extra line of live words adds this (font 15 px); 3 lines = 96 px window
MAX_LINES = 3
M = 8                       # shadow margin (window px)
OFFSET_ABOVE_BOTTOM = 150   # fallback only: px between the pill bottom and the bottom edge of the target (chat) window
SS = 3                      # supersampling for anti-aliasing

STATES = ("opening", "listening", "live", "finishing", "done", "warn", "error")
ACTIVE = ("opening", "listening", "live", "finishing")
ACTION_IDS = {"cancel": "pill-cancel", "paste": "pill-paste", "drop": "pill-drop"}
ACTION_LABELS = {"cancel": "\u2715", "paste": "Dán", "drop": "Bỏ"}
PLACEHOLDER = {
    "opening": "Đang mở micro…", "listening": "Đang nghe…", "live": "Đang nghe…",
    "finishing": "Đang chốt chữ…", "done": "Đã gõ vào ô", "warn": "Chú ý", "error": "Có lỗi",
}
BG = (255, 255, 255, 255)
BORDER = (229, 229, 229, 255)
BORDER_WARN = (244, 163, 168, 255)
FG = (23, 23, 23, 255)
DIM = (128, 128, 128, 255)
RED = (225, 29, 42, 255)
GREEN = (22, 163, 74, 255)
DOT = {"opening": DIM, "listening": FG, "live": FG, "finishing": DIM}

FONT_REG = "C:/Windows/Fonts/segoeui.ttf"
FONT_BOLD = "C:/Windows/Fonts/segoeuib.ttf"
_fonts: dict = {}


def _font(bold: bool, size: int):
    key = (bold, size)
    if key not in _fonts:
        try:
            _fonts[key] = ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)
        except OSError:
            _fonts[key] = ImageFont.load_default(size=size)
    return _fonts[key]


def _tail(draw, text: str, font, max_w: float) -> str:
    """Longest tail of text that fits max_w; leading ellipsis when cut."""
    if draw.textlength(text, font=font) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi) // 2
        if draw.textlength("…" + text[mid:], font=font) <= max_w:
            hi = mid
        else:
            lo = mid + 1
    return "…" + text[lo:]


def wrap_tail(text: str, font, max_w: float, max_lines: int = MAX_LINES) -> list:
    """Pure word wrap to max_w; more than max_lines lines -> the LAST max_lines, first kept line starts with '…'.
    A word wider than max_w is split by characters. Empty text -> [""]."""
    width = font.getlength
    lines, cur = [], ""
    for word in text.split():
        while width(word) > max_w and len(word) > 1:      # char-split an over-long word
            if cur:
                lines.append(cur)
                cur = ""
            lo, hi = 1, len(word)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if width(word[:mid]) <= max_w:
                    lo = mid
                else:
                    hi = mid - 1
            lines.append(word[:lo])
            word = word[lo:]
        cand = (cur + " " + word) if cur else word
        if not cur or width(cand) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    if cur or not lines:
        lines.append(cur)
    max_lines = max(1, int(max_lines))
    if len(lines) <= max_lines:
        return lines
    kept = lines[-max_lines:]
    first = kept[0]
    cut = False
    while first and width("…" + first) > max_w:
        first, cut = first[1:], True
    if cut and " " in first:              # do not start on half a word
        first = first.split(" ", 1)[1]
    kept[0] = "…" + first.lstrip()
    return kept


def pill_height(lines: int = 1) -> int:
    """Window height for n lines of live words (shadow margin included)."""
    return PILL_H + LINE_H * (max(1, int(lines)) - 1)


def button_rects(actions=(), width=PILL_W, height=PILL_H) -> dict:
    """{action_name: (x0, y0, x1, y1)} in window pixels (1x). cancel at the left, Dán / Bỏ at the right; centred vertically."""
    rects = {}
    actions = tuple(actions)
    dy = (int(height) - PILL_H) // 2
    if "cancel" in actions:
        rects["cancel"] = (M + 4, M + 4 + dy, M + 34, PILL_H - M - 4 + dy)
    x = width - M - 6
    for name in reversed([a for a in actions if a != "cancel"]):
        w = 52 if name == "paste" else 44
        rects[name] = (x - w, M + 6 + dy, x, PILL_H - M - 6 + dy)
        x -= w + 6
    return rects


def _wave(d, x, cy, levels, col, s):
    """9 bars; heights follow the last mic levels (dBFS) like the approved wave; flat dots when silent / no level."""
    lv = list(levels)[-9:]
    lv = [-100.0] * (9 - len(lv)) + lv
    for i, db in enumerate(lv):
        a = max(0.0, min(1.0, (db + 60.0) / 45.0))
        h = (3 + 11 * a) * s
        cx = x + i * 6 * s
        d.rounded_rectangle((cx - 1.6 * s, cy - h / 2, cx + 1.6 * s, cy + h / 2), radius=1.6 * s, fill=col)
    return x + 9 * 6 * s


def _shadow(width, height, s, pixel_size):
    from PIL import ImageFilter
    sh = Image.new("RGBA", pixel_size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((M * s, (M + 2) * s, (width - M) * s, (height - M + 2) * s),
                                         radius=20 * s, fill=(0, 0, 0, 46))
    return sh.filter(ImageFilter.GaussianBlur(5 * s))


_shadows: dict = {}


def _tag(state, text, line, elapsed_s) -> str:
    """The small grey note at the right (only without Dán / Bỏ). While finishing with words on the pill it carries the
    seconds line; with no words that line is the main text instead."""
    if state == "finishing":
        return (line or "Đang chốt…") if text else ""
    if not text and line.endswith(" giây"):      # a wait line counts its own seconds and needs the room
        return ""
    if elapsed_s is not None and state in ("opening", "listening", "live"):
        return f"{int(elapsed_s) // 60}:{int(elapsed_s) % 60:02d}"
    return ""


def shown_line(state, text, line) -> tuple:
    """Pure: (main words, right tag) of a finishing pill."""
    return (text or line or PLACEHOLDER[state]), _tag(state, text, line, None)


def wait_rows(line: str, actions=(), width: int = PILL_W, max_lines: int = MAX_LINES, state: str = "listening") -> list:
    """The rows a status line takes on the pill: wrapped, never cut at its start (the reason is at the start)."""
    x0, x1 = _text_box(state, actions, width, None, line, "")
    return wrap_tail(line, _font(False, 15), max(10, x1 - x0), max_lines)


def _text_box(state, actions, W, elapsed_s, line="", text="x", *, font=_font):
    """Left x / right x (window px, 1x) of the words area; mirrors the layout in render()."""
    rects = button_rects(actions, W)
    x = M + 14
    if "cancel" in rects:
        x = rects["cancel"][2] + 6
    if state in ("warn", "error"):
        x += 26
    elif state == "done":
        x += 24
    else:
        x += 2 + 9 * 6 + 8
    others = [n for n in rects if n != "cancel"]
    right = min((rects[n][0] for n in others), default=W - M - 14) - 10
    if not others:
        tag = _tag(state, text, line, elapsed_s)
        if tag:
            right = W - M - 16 - font(False, 13).getlength(tag) - 12
    return x, right


def render(state: str, text: str = "", line: str = "", actions=(), width: int | None = None, levels=(), elapsed_s=None,
           max_lines: int = MAX_LINES, min_lines: int = 1, dpi: int = BASE_DPI, *, font=_font) -> Image.Image:
    """Pure: width is in physical pixels when supplied. Live words wrap to 1..max_lines lines (newest words kept);
    min_lines keeps a take from shrinking. Attributes: `.button_rects` (window px), `.lines` (line count)."""
    actions = tuple(actions)
    scale = dpi / BASE_DPI
    s = SS * scale
    pixel_w = round(PILL_W * scale) if width is None else int(width)
    W = pixel_w / scale
    max_lines = max(1, min(MAX_LINES, int(max_lines)))
    wrapped = None
    words = text or (line if state in ("listening", "finishing", "error") else "")   # live words, else the status / wait line
    if words and (state in ACTIVE or (state == "error" and not text)) and max_lines > 1:      # an error line is never cut
        x0, x1 = _text_box(state, actions, W, elapsed_s, line, text, font=font)
        wrapped = wrap_tail(words, font(False, 15), max(10, x1 - x0), max_lines)
    n = max(1, min(max_lines, max(len(wrapped) if wrapped else 1, int(min_lines) if state in ACTIVE else 1)))
    H = pill_height(n)
    size = (pixel_w, round(H * scale))
    shadow_key = (pixel_w, H, dpi)
    if shadow_key not in _shadows:
        _shadows[shadow_key] = _shadow(W, H, s, (size[0] * SS, size[1] * SS))
    img = _shadows[shadow_key].copy()
    d = ImageDraw.Draw(img)
    warn = state in ("warn", "error")
    d.rounded_rectangle((M * s, M * s, (W - M) * s - 1, (H - M) * s - 1), radius=20 * s, fill=BG,
                        outline=BORDER_WARN if warn else BORDER, width=max(1, round(s)))
    rects = button_rects(actions, W, H)
    cy = (H // 2) * s
    x = (M + 14) * s
    if "cancel" in rects:
        x0, y0, x1, y1 = rects["cancel"]
        cx, r = (x0 + x1) / 2 * s, 4.5 * s
        d.line((cx - r, cy - r, cx + r, cy + r), fill=FG, width=int(1.6 * s))
        d.line((cx - r, cy + r, cx + r, cy - r), fill=FG, width=int(1.6 * s))
        x = (x1 + 6) * s
    if warn:
        r = 8 * s
        d.ellipse((x, cy - r, x + 2 * r, cy + r), outline=RED, width=int(1.8 * s))
        d.line((x + r, cy - 4 * s, x + r, cy + 1.5 * s), fill=RED, width=int(1.8 * s))
        d.ellipse((x + r - 1.2 * s, cy + 3 * s, x + r + 1.2 * s, cy + 5.4 * s), fill=RED)
        x += 2 * r + 10 * s
    elif state == "done":
        d.line((x, cy, x + 5 * s, cy + 5 * s), fill=GREEN, width=int(2 * s))
        d.line((x + 5 * s, cy + 5 * s, x + 14 * s, cy - 5 * s), fill=GREEN, width=int(2 * s))
        x += 24 * s
    elif state != "pending_copy":
        x = _wave(d, x + 2 * s, cy, levels if state in ("listening", "live") else (), DOT.get(state, DIM), s) + 8 * s
    others = [n for n in rects if n != "cancel"]
    right = (min((rects[n][0] for n in others), default=W - M - 14)) * s - 10 * s
    fs = font(False, round(13 * s))
    if not others:
        tag = _tag(state, text, line, elapsed_s)
        if tag:
            tw = d.textlength(tag, font=fs)
            d.text(((W - M - 16) * s - tw, cy - 9 * s), tag, font=fs, fill=DIM)
            right = (W - M - 16) * s - tw - 12 * s
    for name in others:
        x0, y0, x1, y1 = rects[name]
        primary = name == "paste"
        d.rounded_rectangle((x0 * s, y0 * s, x1 * s, y1 * s), radius=8 * s, fill=FG if primary else BG,
                            outline=None if primary else BORDER, width=max(1, round(s)))
        bf = font(True, round(13 * s))
        label = ACTION_LABELS.get(name, name)
        tw = d.textlength(label, font=bf)
        d.text(((x0 + x1) * s / 2 - tw / 2, (y0 + y1) * s / 2 - 9.5 * s), label, font=bf, fill=BG if primary else FG)
    max_w = right - x
    f_main = font(False, round(15 * s))
    if warn and text:
        f1 = font(False, round(14 * s))
        d.text((x, cy - 17 * s), _tail(d, text, f1, max_w), font=f1, fill=FG)
        f2 = font(False, round(11 * s))
        d.text((x, cy + 1 * s), _tail(d, line, f2, max_w), font=f2, fill=RED)
    else:
        if text and state != "done":
            shown, col = text, FG
        elif state == "done":
            shown, col = line or PLACEHOLDER["done"], DIM
        elif (warn or state in ("listening", "finishing", "pending_copy")) and line:
            shown, col = line, (FG if warn else DIM)
        else:
            shown, col = PLACEHOLDER.get(state, ""), (FG if warn else DIM)
        if wrapped and shown is words:
            k = len(wrapped)
            for i, row in enumerate(wrapped):   # block centred on the pill; newest words on the last row
                d.text((x, cy - 11 * s + (i - (k - 1) / 2) * LINE_H * s), _tail(d, row, f_main, max_w),
                       font=f_main, fill=col)
        else:
            d.text((x, cy - 11 * s), _tail(d, shown, f_main, max_w), font=f_main, fill=col)
    out = img.resize(size, Image.LANCZOS)
    out.button_rects = {name: tuple(round(v * scale) for v in rect) for name, rect in rects.items()}
    out.lines = n
    return out


def compute_pos(target_rect, work, w=PILL_W, h=PILL_H, offset=OFFSET_ABOVE_BOTTOM):
    """Pure placement. target_rect/work = (l, t, r, b); target None -> work bottom centre."""
    wl, wtop, wr, wb = work
    if target_rect is None:
        x = (wl + wr) // 2 - w // 2
        y = wb - offset - h
    else:
        l, t, r, b = target_rect
        x = (l + r) // 2 - w // 2
        y = b - offset - h
    x = max(wl, min(x, wr - w))
    y = max(wtop, min(y, wb - h))
    return x, y


# ---------------------------------------------------------------- win32
WS_POPUP = 0x80000000
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = 0x8, 0x20, 0x80
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
GWL_EXSTYLE = -20
WM_DESTROY, WM_CLOSE, WM_NCHITTEST, WM_LBUTTONDOWN = 0x2, 0x10, 0x84, 0x201
WM_MOUSEACTIVATE, WM_TIMER, WM_APP = 0x21, 0x113, 0x8000
MA_NOACTIVATE, HTTRANSPARENT, HTCLIENT = 3, -1, 1
WM_SHOW, WM_HIDE = WM_APP + 1, WM_APP + 2
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
HWND_TOPMOST = wt.HWND(-1)
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40
ULW_ALPHA, AC_SRC_ALPHA = 2, 1
MONITOR_DEFAULTTONEAREST, MONITOR_DEFAULTTOPRIMARY = 2, 1
TIMER_HIDE = 7
TIMER_TICK = 8
TICK_MS = 100

LRESULT = ctypes.c_ssize_t
WNDPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HANDLE),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def _api():
    u, g = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.DefWindowProcW.restype = LRESULT
    u.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, wt.HWND, wt.HANDLE, wt.HINSTANCE, wt.LPVOID]
    u.CreateWindowExW.restype = wt.HWND
    u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    u.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    u.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    u.DestroyWindow.argtypes = [wt.HWND]
    u.PostQuitMessage.argtypes = [ctypes.c_int]
    u.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]
    u.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
    u.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
    u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
    u.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    u.GetDC.argtypes = [wt.HWND]
    u.GetDC.restype = wt.HDC
    u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    u.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
                                      ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD]
    u.MonitorFromRect.argtypes = [ctypes.POINTER(wt.RECT), wt.DWORD]
    u.MonitorFromRect.restype = wt.HANDLE
    u.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(MONITORINFO)]
    u.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    g.CreateCompatibleDC.argtypes = [wt.HDC]
    g.CreateCompatibleDC.restype = wt.HDC
    g.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
    g.CreateDIBSection.restype = wt.HANDLE
    g.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
    g.SelectObject.restype = wt.HANDLE
    g.DeleteObject.argtypes = [wt.HANDLE]
    g.DeleteDC.argtypes = [wt.HDC]
    k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    k.GetModuleHandleW.restype = wt.HINSTANCE
    return u, g, k


def work_area(rect=None):
    """Work area (l, t, r, b) of the monitor nearest `rect` (None = primary)."""
    return _monitor_layout(rect)[0]


def _monitor_layout(rect=None):
    """Read the work area and effective DPI from the same monitor handle."""
    u, _, _ = _api()
    r = wt.RECT(*(rect or (0, 0, 1, 1)))
    hm = u.MonitorFromRect(ctypes.byref(r), MONITOR_DEFAULTTONEAREST if rect else MONITOR_DEFAULTTOPRIMARY)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    u.GetMonitorInfoW(hm, ctypes.byref(mi))
    w = mi.rcWork
    return (w.left, w.top, w.right, w.bottom), _monitor_dpi(hm)


def _monitor_dpi(monitor):
    # The anchor's destination can differ from the pill HWND's current monitor.
    # The typer process is per-monitor DPI aware before creating the pill.
    try:
        read_dpi = ctypes.windll.shcore.GetDpiForMonitor
    except (AttributeError, OSError):
        return BASE_DPI
    read_dpi.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT)]
    read_dpi.restype = ctypes.c_long
    dpi_x, dpi_y = wt.UINT(), wt.UINT()
    if monitor and read_dpi(monitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
        return dpi_x.value or BASE_DPI
    return BASE_DPI


class Pill:
    _seq = 0

    def __init__(self, on_action=None, pos_override=None, pill_lines=MAX_LINES):
        self.on_action = on_action
        self.pos_override = pos_override
        self.pill_lines = pill_lines
        self._take_lines = 1
        self._lock = threading.Lock()
        self._req = None
        self._snap = {"visible": False, "state": "", "text_chars": 0, "line": "", "actions": [],
                      "hwnd": 0, "exstyle": 0, "rect": (0, 0, 0, 0), "lines": 1}
        self._layout = None
        self._levels = []
        self._t0 = None
        self._rects = {}
        self._hwnd = None
        self._ready = threading.Event()
        self._thread = None
        self._refs = None

    @property
    def pill_lines(self):
        return self._pill_lines

    @pill_lines.setter
    def pill_lines(self, n):
        """Max lines of live words (1-3); a later panel row sets it."""
        self._pill_lines = max(1, min(MAX_LINES, int(n)))

    # -- public
    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="awake-pill")
        self._thread.start()
        self._ready.wait(5)

    def close(self):
        if self._hwnd:
            self._u.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        if self._thread:
            self._thread.join(3)
        self._thread = None
        self._hwnd = None

    def show(self, state, text="", line="", actions=()):
        with self._lock:
            self._req = (state, text, line, tuple(actions))
        if self._hwnd:
            self._u.PostMessageW(self._hwnd, WM_SHOW, 0, 0)

    def hide(self, after_ms=0):
        if self._hwnd:
            self._u.PostMessageW(self._hwnd, WM_HIDE, int(after_ms), 0)

    def snapshot(self):
        with self._lock:
            s = dict(self._snap)
        s["actions"] = list(s["actions"])
        return s

    def anchor(self, target_rect=None):
        """Fallback placement: bottom centre of the foreground window (where chat composers sit), never the screen top."""
        if self.pos_override is not None:
            return
        from .anchor import place_fallback
        rect = tuple(target_rect) if target_rect else None
        work, dpi = _monitor_layout(rect)
        scale = dpi / BASE_DPI
        margin = round(M * scale)
        w = min(round((PILL_W - 2 * M) * scale), max(1, work[2] - work[0] - 2 * margin))
        x, y, w = place_fallback(rect, work, w=w, h=round((PILL_H - 2 * M) * scale),
                                 from_bottom=round(OFFSET_ABOVE_BOTTOM * scale), margin=margin)
        self._set_place(x, y, w, dpi)

    def anchor_field(self, field_rect):
        """Main placement: just above the focused text field (UI Automation rect), left-aligned, the field's width."""
        if self.pos_override is not None:
            return
        from .anchor import place_above
        rect = tuple(field_rect)
        work, dpi = _monitor_layout(rect)
        scale = dpi / BASE_DPI
        margin = round(M * scale)
        width_max = min(round(760 * scale), max(1, work[2] - work[0] - 2 * margin))
        x, y, w = place_above(rect, work, width_min=min(round(360 * scale), width_max), width_max=width_max,
                              h=round((PILL_H - 2 * M) * scale), gap=round(14 * scale), margin=margin)
        self._set_place(x, y, w, dpi)

    def _set_place(self, x, y, w, dpi):
        # Publish the physical origin, size and DPI together for the paint thread.
        margin = round(M * dpi / BASE_DPI)
        self._layout = (x - margin, y - margin, w + 2 * margin, dpi)
        if self._hwnd and self._snap["visible"]:
            self._u.PostMessageW(self._hwnd, WM_SHOW, 0, 0)

    def set_level(self, level_db: float):
        """Mic level (dBFS) for the wave; painted by the 100 ms tick while a take is active."""
        self._levels.append(float(level_db))
        if len(self._levels) > 9:
            del self._levels[:-9]

    # -- thread
    def _placement(self):
        layout = self._layout
        if layout is not None:
            return layout
        if self.pos_override is not None:
            # Explicit diagnostic position in physical pixels, with the reference layout.
            return (*self.pos_override, PILL_W, BASE_DPI)
        work, dpi = _monitor_layout()
        scale = dpi / BASE_DPI
        w = min(round(PILL_W * scale), max(1, work[2] - work[0]))
        x, y = compute_pos(None, work, w=w, h=round(PILL_H * scale), offset=round(OFFSET_ABOVE_BOTTOM * scale))
        return x, y, w, dpi

    def _run(self):
        u, g, k = _api()
        self._u, self._g = u, g
        import numpy  # noqa: F401  (warm up so the first show() paints fast)
        render("live", "ấm", "", ("cancel",))
        Pill._seq += 1
        cls = f"AwakeVoicePill{os.getpid()}_{Pill._seq}"
        proc = WNDPROC(self._wndproc)
        wc = WNDCLASSW()
        wc.lpfnWndProc, wc.lpszClassName = proc, cls
        wc.hInstance = k.GetModuleHandleW(None)
        u.RegisterClassW(ctypes.byref(wc))
        ex = WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT
        x, y, w, dpi = self._placement()
        h = round(PILL_H * dpi / BASE_DPI)
        hwnd = u.CreateWindowExW(ex, cls, "awake-pill", WS_POPUP, x, y, w, h, None, None, wc.hInstance, None)
        self._hwnd = hwnd
        self._refs = (proc, wc)
        with self._lock:
            self._snap["hwnd"] = hwnd or 0
            self._snap["exstyle"] = u.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        self._ready.set()
        msg = wt.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, msg, wp, lp):
        u = self._u
        try:
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_SHOW:
                u.KillTimer(hwnd, TIMER_HIDE)   # a new show cancels a delayed hide left by the previous take
                self._do_show(hwnd)
                return 0
            if msg == WM_TIMER and wp == TIMER_TICK:
                if self._snap["visible"] and self._snap["state"] in ACTIVE:
                    self._do_show(hwnd)
                else:
                    u.KillTimer(hwnd, TIMER_TICK)
                return 0
            if msg == WM_HIDE:
                if wp:
                    u.SetTimer(hwnd, TIMER_HIDE, int(wp), None)
                else:
                    self._do_hide(hwnd)
                return 0
            if msg == WM_TIMER and wp == TIMER_HIDE:
                u.KillTimer(hwnd, TIMER_HIDE)
                self._do_hide(hwnd)
                return 0
            if msg == WM_NCHITTEST:
                if self._rects:
                    px, py = ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short((lp >> 16) & 0xFFFF).value
                    r = wt.RECT()
                    u.GetWindowRect(hwnd, ctypes.byref(r))
                    if self._hit(px - r.left, py - r.top):
                        return HTCLIENT
                return HTTRANSPARENT
            if msg == WM_LBUTTONDOWN:
                name = self._hit(ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short((lp >> 16) & 0xFFFF).value)
                if name and self.on_action:
                    self.on_action(name)
                return 0
            if msg == WM_CLOSE:
                u.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                u.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return u.DefWindowProcW(hwnd, msg, wp, lp)

    def _hit(self, x, y):
        for name, (x0, y0, x1, y1) in self._rects.items():
            if x0 <= x < x1 and y0 <= y < y1:
                return name
        return None

    def _do_hide(self, hwnd):
        self._u.ShowWindow(hwnd, SW_HIDE)
        self._take_lines = 1
        with self._lock:
            self._snap["visible"] = False

    def _do_show(self, hwnd):
        u, g = self._u, self._g
        with self._lock:
            req = self._req
        if not req:
            return
        state, text, line, actions = req
        if state == "opening" or self._t0 is None or not self._snap["visible"]:
            if state in ACTIVE and (state == "opening" or self._t0 is None):
                self._t0 = time.monotonic()
                self._levels = []
                self._take_lines = 1          # a new take starts at one line
        if state not in ACTIVE:
            self._take_lines = 1              # done / warn / error: back to one line
        elapsed = time.monotonic() - self._t0 if self._t0 is not None else None
        x, y, width, dpi = self._placement()
        img = render(state, text, line, actions, width=width, levels=tuple(self._levels), elapsed_s=elapsed,
                     max_lines=self._pill_lines, min_lines=self._take_lines, dpi=dpi)
        if state in ACTIVE:
            self._take_lines = img.lines      # grow-only inside a take
            u.SetTimer(hwnd, TIMER_TICK, TICK_MS, None)
        else:
            self._t0 = None
        self._rects = dict(img.button_rects)
        # click-through unless buttons are shown
        ex = u.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        ex = (ex & ~WS_EX_TRANSPARENT) if actions else (ex | WS_EX_TRANSPARENT)
        u.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex)
        self._last_img = img
        y -= img.size[1] - round(PILL_H * dpi / BASE_DPI)             # grow upward: the bottom edge stays just above the composer
        self._paint(hwnd, img, (x, y))
        u.SetWindowPos(hwnd, HWND_TOPMOST, x, y, img.size[0], img.size[1], SWP_NOACTIVATE | SWP_SHOWWINDOW)
        u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        r = wt.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        with self._lock:
            self._snap.update(visible=True, state=state, text_chars=len(text), line=line,
                              actions=[ACTION_IDS.get(a, a) for a in actions],
                              exstyle=u.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF,
                              rect=(r.left, r.top, r.right, r.bottom), lines=img.lines)

    def _paint(self, hwnd, img, pos):
        import numpy as np
        u, g = self._u, self._g
        a = np.asarray(img.convert("RGBA"), dtype=np.float32)
        al = a[..., 3:4] / 255.0
        bgra = np.empty(a.shape, dtype=np.uint8)
        bgra[..., 0] = (a[..., 2] * al[..., 0]).astype(np.uint8)
        bgra[..., 1] = (a[..., 1] * al[..., 0]).astype(np.uint8)
        bgra[..., 2] = (a[..., 0] * al[..., 0]).astype(np.uint8)
        bgra[..., 3] = a[..., 3].astype(np.uint8)
        data = bgra.tobytes()
        sdc = u.GetDC(None)
        mdc = g.CreateCompatibleDC(sdc)
        bi = BITMAPINFOHEADER()
        iw, ih = img.size
        bi.biSize, bi.biWidth, bi.biHeight = ctypes.sizeof(bi), iw, -ih
        bi.biPlanes, bi.biBitCount = 1, 32
        bits = ctypes.c_void_p()
        hbm = g.CreateDIBSection(mdc, ctypes.byref(bi), 0, ctypes.byref(bits), None, 0)
        old = g.SelectObject(mdc, hbm)
        ctypes.memmove(bits, data, len(data))
        x, y = pos
        dst, size, src = wt.POINT(x, y), wt.SIZE(iw, ih), wt.POINT(0, 0)
        bf = BLENDFUNCTION(0, 0, 255, AC_SRC_ALPHA)
        u.UpdateLayeredWindow(hwnd, sdc, ctypes.byref(dst), ctypes.byref(size), mdc, ctypes.byref(src), 0,
                              ctypes.byref(bf), ULW_ALPHA)
        g.SelectObject(mdc, old)
        g.DeleteObject(hbm)
        g.DeleteDC(mdc)
        u.ReleaseDC(None, sdc)


DEMO = [("opening", "", "", ()), ("listening", "", "", ()), ("live", "một hai", "", ()),
        ("live", "Khu vườn có một lối đi nhỏ dẫn đến hàng cây cạnh hồ nước.", "", ()),
        ("live", "Khi trời sáng, những chú chim bay qua mặt hồ. Ánh nắng chiếu qua "
                 "từng tán cây và rọi xuống lối đi quanh khu vườn.", "", ("cancel",)),
        ("finishing", "", "", ()),
        ("error", "Văn bản mẫu", "Mất mạng giữa chừng: giữ chữ", ("paste", "drop",))]


def demo_frames(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, (st, tx, ln, ac) in enumerate(DEMO):
        p = os.path.join(out_dir, f"frame{i}_{st}.png")
        img = render(st, tx, ln, ac, elapsed_s=12 if st == "live" else None)
        bg = Image.new("RGBA", (img.size[0] + 40, img.size[1] + 40), (236, 238, 242, 255))
        bg.alpha_composite(img, (20, 20))
        bg.convert("RGB").save(p)
        paths.append(p)
    return paths


if __name__ == "__main__":
    if "--demo-frames" in sys.argv:
        for p in demo_frames(sys.argv[sys.argv.index("--demo-frames") + 1]):
            print(p)
