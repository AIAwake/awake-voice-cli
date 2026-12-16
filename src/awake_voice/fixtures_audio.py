"""Pace bundled fixture audio through a desktop take without opening a microphone."""

import time
import wave
from threading import Event, Thread


class FixtureSource:
    def __init__(self, wav, on_frame, on_error):
        self._wav = wav
        self._on_frame = on_frame
        self._on_error = on_error
        self._stopped = Event()
        self._thread = Thread(target=self._stream, name="fixture-audio")

    def start(self):
        self._thread.start()

    def stop(self):
        self._stopped.set()
        if self._thread.ident is not None:
            self._thread.join()

    def _stream(self):
        try:
            with wave.open(str(self._wav), "rb") as speech:
                start = time.monotonic()
                frames = 0
                while pcm := speech.readframes(800):
                    if self._stopped.wait(max(0, start + frames / 16_000 - time.monotonic())):
                        return
                    self._on_frame(pcm)
                    frames += len(pcm) // 2
        except (OSError, EOFError, wave.Error):
            self._on_error("capture_failed")
