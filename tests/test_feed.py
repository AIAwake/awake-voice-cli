import os
import queue
import socket
import subprocess
import sys

import pytest

from awake_voice.gateway.feed import MAX_BLOCK, QUEUE_BLOCKS, TAIL, MicFeed


def read_exact(peer, count):
    with peer.makefile("rb") as data:
        return data.read(count)


def test_loopback_stream_preserves_order_and_survives_write_half_close():
    feed = MicFeed()
    try:
        feed.set_owner(os.getpid())
        stream = feed.arm()
        blocks = [b"\x01\x02" * 5, b"\x03\x04" * 10]
        for block in blocks:
            stream.blocks.put_nowait(block)
        stream.ended.set()
        expected = b"".join(blocks) + TAIL
        with socket.create_connection(("127.0.0.1", feed.port), timeout=2) as peer:
            peer.shutdown(socket.SHUT_WR)
            assert read_exact(peer, len(expected)) == expected
        assert stream.drained.wait(1)
    finally:
        feed.close()


def test_bounded_queue_and_cancel_release():
    feed = MicFeed()
    try:
        feed.set_owner(os.getpid())
        first = feed.arm()
        for _ in range(QUEUE_BLOCKS):
            first.blocks.put_nowait(bytes(MAX_BLOCK))
        with pytest.raises(queue.Full):
            first.blocks.put_nowait(b"12")
        feed.disarm()
        assert first.blocks.empty()
        assert not first.drained.is_set()
        second = feed.arm()
        second.blocks.put_nowait(b"34")
        second.ended.set()
        with socket.create_connection(("127.0.0.1", feed.port), timeout=2) as peer:
            assert read_exact(peer, 2 + len(TAIL)) == b"34" + TAIL
        assert second.drained.wait(1)
    finally:
        feed.close()


def test_unrelated_peer_gets_no_audio_and_does_not_claim_take(caplog):
    feed = MicFeed()
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"]) as child:
        try:
            feed.set_owner(child.pid)
            stream = feed.arm()
            stream.blocks.put_nowait(b"\x01\x02")
            stream.ended.set()
            with socket.create_connection(("127.0.0.1", feed.port), timeout=2) as peer:
                assert peer.recv(1) == b""
            assert stream.socket is None
            assert "Rejected microphone feed connection" in caplog.text
        finally:
            feed.close()
            child.terminate()


@pytest.mark.parametrize("descendant", [False, True])
def test_spawned_process_tree_owns_audio_socket(descendant):
    feed = MicFeed()
    capture = """
import socket, sys
with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=3) as peer:
    with peer.makefile("rb") as incoming:
        sys.stdout.buffer.write(incoming.read(int(sys.argv[2])))
"""
    launch = """
import subprocess, sys
raise SystemExit(subprocess.call([sys.executable, "-c", *sys.argv[1:]]))
"""
    expected = b"\x01\x02" + TAIL
    argv = [sys.executable, "-c", capture, str(feed.port), str(len(expected))]
    if descendant:
        argv = [sys.executable, "-c", launch, *argv[2:]]
    # Hold the child until its identity and the take have been registered.
    gate = "import sys; sys.stdin.buffer.read(1);\n"
    argv[2] = gate + argv[2]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            feed.set_owner(child.pid)
            stream = feed.arm()
            stream.blocks.put_nowait(expected[:2])
            stream.ended.set()
            output, _ = child.communicate(b"x", timeout=5)
            assert child.returncode == 0
            assert output == expected
            assert stream.drained.is_set()
        finally:
            feed.close()
            if child.poll() is None:
                child.kill()


def test_second_connection_from_owner_is_rejected_during_take():
    feed = MicFeed()
    try:
        feed.set_owner(os.getpid())
        stream = feed.arm()
        stream.blocks.put_nowait(b"\x01\x02")
        with socket.create_connection(("127.0.0.1", feed.port), timeout=2) as first:
            assert read_exact(first, 2) == b"\x01\x02"
            with socket.create_connection(("127.0.0.1", feed.port), timeout=2) as second:
                assert second.recv(1) == b""
            stream.ended.set()
            assert read_exact(first, len(TAIL)) == TAIL
    finally:
        feed.close()



def test_repeated_feed_rejections_are_logged_once(caplog):
    feed = MicFeed()
    try:
        for _ in range(5):
            with socket.create_connection(("127.0.0.1", feed.port), timeout=1) as peer:
                assert peer.recv(1) == b""
    finally:
        feed.close()
    assert caplog.text.count("Rejected microphone feed connection") == 1
