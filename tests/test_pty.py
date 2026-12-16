import os
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Thread
from time import monotonic

import pytest

from awake_voice import agy

FIXTURE = Path(__file__).with_name("fixtures") / "fake_agy.py"


@pytest.fixture
def launch(tmp_path):
    cwd = tmp_path / "isolated workspace"
    cwd.mkdir()
    children = []

    def start(mode):
        child = agy.spawn(
            [sys.executable, str(FIXTURE), mode],
            cwd=cwd,
            env={**os.environ, "ANTIGRAVITY_MIC": "127.0.0.1:54678"},
            cols=100,
            rows=24,
        )
        children.append(child)
        chunks = Queue()

        def read():
            while chunk := child.read_chunk():
                chunks.put(chunk)
            chunks.put(b"")

        reader = Thread(target=read, daemon=True)
        reader.start()
        return child, chunks, reader

    yield start
    for child in children:
        child.close()


def wait_for(chunks, screen, condition):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        try:
            chunk = chunks.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            break
        assert chunk, "fake terminal exited before reaching expected state"
        state = screen.feed(chunk)
        if condition(state):
            return state
    pytest.fail("fake terminal did not reach expected state")


def test_partial_finishing_final_and_cleanup(launch):
    child, chunks, reader = launch("dictate")
    screen = agy.Screen(100, 24)
    wait_for(chunks, screen, lambda s: s.ready and not s.draft)
    child.write(b"r")
    wait_for(chunks, screen, lambda s: s.recording and s.draft == "café")
    child.write(b"s")
    wait_for(chunks, screen, lambda s: s.finishing)
    child.write(b"f")
    wait_for(chunks, screen, lambda s: s.ready and not s.finishing and s.draft == "café au lait")
    assert child.poll() is None
    child.close()
    child.close()
    assert child.poll() is not None
    reader.join(timeout=5)
    assert not reader.is_alive()
    assert child.read_chunk() == b""


def test_setup_is_blocked(launch):
    child, chunks, _ = launch("setup")
    blocked = wait_for(chunks, agy.Screen(100, 24), lambda s: s.setup_blocked)
    assert not blocked.ready
    child.close()
    assert child.poll() is not None


def test_natural_exit_preserves_output_and_exit_code(launch):
    child, chunks, _ = launch("exit")
    output = bytearray()
    while chunk := chunks.get(timeout=10):
        output.extend(chunk)
    assert b"exit marker" in output
    assert child.poll() == 7
    child.close()
    assert child.poll() == 7


def test_missing_explicit_executable_does_not_fall_back(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable))
    assert agy.resolve_executable(sys.executable) == os.path.abspath(sys.executable)
    with pytest.raises(FileNotFoundError):
        agy.resolve_executable(tmp_path / "missing-agy")
