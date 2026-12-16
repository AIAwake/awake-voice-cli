"""Cross-platform renderer for the original Voice dictation pill."""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


PILL_W = 520
PILL_H = 56
LINE_H = 20
MAX_LINES = 3
M = 8
SS = 3
ACTIVE = {"opening", "listening", "live", "finishing"}

BG = (255, 255, 255, 255)
BORDER = (229, 229, 229, 255)
BORDER_WARN = (244, 163, 168, 255)
FG = (23, 23, 23, 255)
DIM = (128, 128, 128, 255)
RED = (225, 29, 42, 255)
GREEN = (22, 163, 74, 255)

LABELS = {
    "en": {"opening": "Opening microphone…", "listening": "Listening…", "live": "Listening…",
           "finishing": "Finishing…", "final": "Done", "copied": "Copied",
           "pending_copy": "Press the dictation key to copy or Esc to discard",
           "error": "Dictation unavailable"},
    "vi": {"opening": "Đang mở micro…", "listening": "Đang nghe…", "live": "Đang nghe…",
           "finishing": "Đang chốt chữ…", "final": "Đã gõ vào ô", "copied": "Đã sao chép",
           "pending_copy": "Bấm phím đọc để sao chép hoặc Esc để bỏ",
           "error": "Không thể ghi giọng nói"},
}


ERRORS = {
    "en": {
        "no_device": "No microphone available. Connect or enable an input.",
        "no_audio": "No audio from the microphone. Check the selected input.",
        "capture_failed": "Could not start microphone capture.",
        "no_speech": "No speech detected. Hold the key while speaking.",
        "setup_required": "Finish Antigravity setup in its terminal.",
        "busy": "Dictation engine is busy. Try again.",
        "clipboard_unavailable": "Could not insert or copy the result.",
    },
    "vi": {
        "no_device": "Chưa có micro. Hãy kết nối hoặc bật thiết bị đầu vào.",
        "no_audio": "Micro không có âm thanh. Hãy kiểm tra thiết bị đầu vào.",
        "capture_failed": "Không mở được micro.",
        "no_speech": "Chưa nghe thấy giọng nói. Giữ phím khi nói.",
        "setup_required": "Hãy hoàn tất thiết lập Antigravity trong terminal.",
        "busy": "Bộ nhận giọng nói đang bận. Hãy thử lại.",
        "clipboard_unavailable": "Không thể gõ hoặc sao chép kết quả.",
    },
}


def error_label(code, language):
    return ERRORS[language].get(code, LABELS[language]["error"])


@dataclass(frozen=True)
class PillFrame:
    state: str
    text: str = ""
    elapsed: float = 0
    levels: tuple = ()
    language: str = "en"


def pill_language():
    return "vi" if os.environ.get("AWAKE_VOICE_PILL_LANGUAGE", "").lower() == "vi" else "en"


@lru_cache(maxsize=16)
def _font(size: int):
    if sys.platform == "win32":
        path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "segoeui.ttf"
    else:
        path = Path("/System/Library/Fonts/Supplemental/Arial.ttf")
    try:
        return ImageFont.truetype(str(path), size)
    except OSError:
        return ImageFont.load_default(size=size)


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


@lru_cache(maxsize=24)
def _shadow(width, height):
    s = SS
    sh = Image.new("RGBA", (width * s, height * s))
    ImageDraw.Draw(sh).rounded_rectangle(
        (M * s, (M + 2) * s, (width - M) * s, (height - M + 2) * s),
        radius=20 * s, fill=(0, 0, 0, 46),
    )
    return sh.filter(ImageFilter.GaussianBlur(5 * s))


def pill_label(frame):
    if frame.state == "copied":
        shortcut = "⌘V" if sys.platform == "darwin" else "Ctrl+V"
        if frame.language == "vi":
            return f"Đã chép, bấm {shortcut}"
        return f"Copied. Press {shortcut} to paste."
    return LABELS.get(frame.language, LABELS["en"])[frame.state]


def render(frame: PillFrame, width=PILL_W):
    """Paint the pill with transparent shadow margins and up to three rows."""
    s = SS
    active = frame.state in ACTIVE
    warning = frame.state == "error"
    label = pill_label(frame)
    main = label if frame.state == "copied" else frame.text or label
    tag = label if frame.text and frame.state in {"finishing", "final"} else ""
    if frame.state in {"opening", "listening", "live"}:
        seconds = max(0, int(frame.elapsed))
        tag = f"{seconds // 60}:{seconds % 60:02d}"
    font, small = _font(15 * s), _font(13 * s)
    x = ((M + 14) + (44 if active else 0) + (64 if active else 24)) * s
    right = (width - M - 16) * s
    available = right - x - (small.getlength(tag) + 12 * s if tag else 0)
    rows = wrap_tail(main, font, max(10, available))
    height = pill_height(len(rows))
    img = _shadow(width, height).copy()
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        (M * s, M * s, (width - M) * s - 1, (height - M) * s - 1),
        radius=20 * s, fill=BG, outline=BORDER_WARN if warning else BORDER, width=s,
    )
    cy = height * s / 2
    icon = (M + 14) * s
    if active:
        draw.text((icon, cy), "× Esc", font=small, fill=DIM, anchor="lm")
        _wave(draw, icon + 44 * s, cy, frame.levels if frame.state in {"listening", "live"} else (),
              DIM if frame.state in {"opening", "finishing"} else FG, s)
    elif warning:
        draw.ellipse((icon, cy - 8*s, icon + 16*s, cy + 8*s), outline=RED, width=2*s)
        draw.text((icon + 8*s, cy), "!", fill=RED, font=small, anchor="mm")
    else:
        draw.line((icon, cy, icon + 5*s, cy + 5*s, icon + 14*s, cy - 5*s), fill=GREEN, width=2*s)
    color = FG if frame.text or warning else DIM
    for i, row in enumerate(rows):
        draw.text((x, cy + (i - (len(rows) - 1) / 2) * LINE_H * s),
                  _tail(draw, row, font, max(10, available)), fill=color, font=font, anchor="lm")
    if tag:
        draw.text((right, cy), tag, fill=DIM, font=small, anchor="rm")
    return img.resize((width, height), Image.Resampling.LANCZOS)


def premultiplied_bgra(image):
    red, green, blue, alpha = image.split()
    multiply = ImageChops.multiply
    return Image.merge("RGBA", (multiply(blue, alpha), multiply(green, alpha),
                                multiply(red, alpha), alpha)).tobytes()
