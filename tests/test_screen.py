import pytest

from awake_voice.agy import Screen

RULE = "─" * 80


def frame(draft="", status="? for shortcuts", header=""):
    return f"\x1b[2J\x1b[H{header}\r\n{RULE}\r\n> {draft}\r\n{RULE}\r\n{status}".encode()


def test_incremental_ansi_and_utf8():
    screen = Screen(100, 24)
    for byte in frame("café Việt", "Recording…"):
        state = screen.feed(bytes([byte]))
    assert state.draft == "café Việt"
    assert state.ready
    assert state.recording
    assert not state.finishing
    final = screen.feed(frame("café Việt Nam"))
    assert final.draft == "café Việt Nam"
    assert not final.recording


@pytest.mark.parametrize("marker", [
    "Terms of Service", "Sign-in required", "Choose your color scheme",
    "Welcome to the Antigravity CLI. You are currently not signed in.",
    "Do you trust the contents of this project?", "401 Unauthorized", "403 Forbidden",
])
def test_setup_markers_outside_prompt_latch(marker):
    screen = Screen(100, 24)
    state = screen.feed(frame("old words", header=marker))
    assert state.setup_blocked
    assert not state.ready
    assert not state.draft
    assert screen.feed(frame("new words")).setup_blocked


def test_dictated_setup_and_status_words_are_plain_text():
    draft = "Terms of Service, Recording, Finishing up, 401 Unauthorized"
    state = Screen(100, 24).feed(frame(draft))
    assert state.draft == draft
    assert state.ready
    assert not state.setup_blocked
    assert not state.recording
    assert not state.finishing


def test_partial_controls_and_title_do_not_leak():
    screen = Screen(100, 24)
    for byte in b"\x1b]2;Terms of Service\x1b\\\x1b[>1u\x1b[?25$p" + frame("actual draft"):
        state = screen.feed(bytes([byte]))
    assert state.ready
    assert not state.setup_blocked
    assert state.draft == "actual draft"


def test_mode_placeholder_and_status():
    screen = Screen(100, 24)
    assert screen.feed(frame("Auto mode: type a prompt")).draft == ""
    assert screen.feed(frame(status="Connecting…")).connecting
    assert screen.feed(frame(status="Finishing up…")).finishing
    assert screen.feed(frame(status="No speech detected")).no_speech
    assert screen.feed(frame(status="Cannot reach the mic server")).mic_failed
    assert screen.feed(frame(status="Dictation is not available")).dictation_unavailable


def test_wrapped_prompt_during_redraw_does_not_latch_setup():
    screen = Screen(100, 24)
    screen.feed(f"{RULE}\r\n> please read the\r\nTerms of Service".encode())
    assert not screen.setup_blocked
    assert not screen.ready
    screen.feed(f"\r\n{RULE}\r\n? for shortcuts".encode())
    assert screen.ready
    assert screen.draft == "please read the Terms of Service"
