"""Parse the Antigravity prompt and status without exposing raw terminal output."""
from dataclasses import dataclass
import re
from threading import Lock

import pyte

_RULE = re.compile(r"─{16,}")
_SETUP = re.compile(
    r"terms of service|privacy policy|\bconsent\b|\bsign[ -]in\b|"
    r"\blog in\b|login required|data sharing|share your data|"
    r"choose your color scheme|welcome to (?:the )?antigravity cli|"
    r"do you trust the contents of this project|trust this workspace|"
    r"\b401\s+unauthori[sz]ed\b|\b403\s+forbidden\b",
    re.IGNORECASE,
)
_PLACEHOLDERS = ("auto mode:", "planning mode:", "fast mode:")
# pyte can interpret standard CSI directly. AGY also emits keyboard protocol
# and mode queries that pyte does not model.
_CSI = re.compile(rb"\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]")
_INCOMPLETE_CSI = re.compile(rb"(\x1b(?:\[[\x20-\x3f]*)?)\Z")
_PRIVATE_QUERY = re.compile(rb"\x1b\[(?:[><=][0-9;]*[a-zA-Z]|\?[0-9;]*\$p)")


@dataclass(frozen=True)
class ScreenState:
    draft: str = ""
    ready: bool = False
    recording: bool = False
    finishing: bool = False
    setup_blocked: bool = False
    connecting: bool = False
    mic_failed: bool = False
    no_speech: bool = False
    dictation_unavailable: bool = False


class Screen:
    """Incrementally parse PTY bytes and return the current screen snapshot."""

    def __init__(self, cols: int = 120, rows: int = 40):
        self._screen = pyte.Screen(cols, rows)
        self._stream = pyte.ByteStream(self._screen)
        self._lock = Lock()
        self._pending = b""
        self._state = ScreenState()

    @property
    def state(self) -> ScreenState:
        with self._lock:
            return self._state

    @property
    def setup_blocked(self) -> bool:
        return self.state.setup_blocked

    @property
    def ready(self) -> bool:
        return self.state.ready

    @property
    def draft(self) -> str:
        return self.state.draft

    @property
    def recording(self) -> bool:
        return self.state.recording

    @property
    def finishing(self) -> bool:
        return self.state.finishing

    @property
    def no_speech(self) -> bool:
        return self.state.no_speech

    def feed(self, data: bytes) -> ScreenState:
        with self._lock:
            if self._state.setup_blocked:
                return self._state
            data = self._pending + data
            pending = _INCOMPLETE_CSI.search(data)
            self._pending = pending[0] if pending and len(pending[0]) <= 128 else b""
            if pending:
                data = data[:pending.start()]
            data = _CSI.sub(lambda m: b"" if _PRIVATE_QUERY.fullmatch(m[0]) else m[0], data)
            self._stream.feed(data)
            self._state = self._snapshot()
            return self._state

    def _snapshot(self) -> ScreenState:
        lines = [line.strip() for line in self._screen.display]
        rules = [i for i, line in enumerate(lines) if _RULE.fullmatch(line)]
        draft = ""
        status = ""
        if len(rules) >= 2:
            top, bottom = rules[-2:]
            parts = lines[top + 1:bottom]
            if parts:
                parts[0] = parts[0].removeprefix(">").strip()
            draft = " ".join(filter(None, parts))
            if draft.lower().startswith(_PLACEHOLDERS):
                draft = ""
            guard = lines[:top] + lines[bottom + 1:]
            status = " ".join(filter(None, lines[bottom + 1:])).lower()
        elif rules and any(line.startswith(">") for line in lines[rules[0] + 1:]):
            # A redraw can expose the top border and wrapped draft first.
            guard = lines[:rules[0]]
        else:
            # Ignore prompt-like text while the box is being redrawn.
            guard = [line for line in lines if not line.startswith(">")]
        outside = " ".join(guard).lower()
        if _SETUP.search(outside):
            return ScreenState(setup_blocked=True)
        return ScreenState(
            draft=draft,
            ready=len(rules) >= 2 or "? for shortcuts" in outside,
            recording="recording" in status,
            finishing="finishing up" in status,
            connecting="connecting" in status,
            mic_failed="cannot reach the mic server" in outside or "no microphone" in outside,
            no_speech="no speech detected" in outside,
            dictation_unavailable=(
                "dictation" in outside and ("not available" in outside or "unavailable" in outside)
            ),
        )
