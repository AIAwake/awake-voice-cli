"""In-memory PCM16 capture from PortAudio or a paced WAV fixture."""

from array import array
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from tempfile import NamedTemporaryFile
import wave

RATE = 16_000
BLOCK_MS = 30
PA_LOCK = threading.RLock()
_open_streams = 0
sounddevice = None
log = logging.getLogger(__name__)


def _backend():
    global sounddevice
    if sounddevice is None:
        import sounddevice as backend

        sounddevice = backend
    return sounddevice


def _device_errors():
    return (ImportError, OSError, LookupError, ValueError, RuntimeError,
            getattr(sounddevice, "PortAudioError", RuntimeError))


def refresh_devices():
    """Refresh the device snapshot only after all streams have closed."""
    with PA_LOCK:
        if _open_streams:
            return False
        try:
            sd = _backend()
            # PortAudio refreshes the snapshot only on a zero-to-one transition.
            for _ in range(8):
                if sd._initialized == 0:
                    sd._initialize()
                    return True
                sd._terminate()
            if sd._initialized == 0:
                sd._initialize()
                return True
        except _device_errors() + (AttributeError,):
            pass
        return False


def _input_formats(device):
    """Yield supported formats in preference order while the caller holds PA_LOCK."""
    sd = _backend()
    devices = sd.query_devices()
    host_apis = sd.query_hostapis()
    inputs = [i for i, info in enumerate(devices) if info["max_input_channels"]]
    try:
        default = sd.query_devices(None, "input")
    except _device_errors():
        default = {}

    if device in (None, "", "default"):
        wasapi = (api["default_input_device"] for api in host_apis
                  if "WASAPI" in api["name"] and api["default_input_device"] >= 0)
        candidates = [default.get("index"), *wasapi, *inputs]
    elif isinstance(device, int):
        candidates = [device]
    elif isinstance(device, tuple):
        name, host = (value.strip().casefold() for value in device)
        candidates = [index for index in inputs
                      if devices[index]["name"].strip().casefold() == name
                      and host_apis[devices[index]["hostapi"]]["name"].strip().casefold() == host]
    else:
        words = device.lower().split()
        candidates = []
        for index in inputs:
            info = devices[index]
            api = host_apis[info["hostapi"]]["name"].lower()
            if all(word in f"{info['name'].lower()} {api}" for word in words):
                candidates.append((info["hostapi"] != default.get("hostapi"),
                                   "mme" not in api, index))
        candidates = [index for _, _, index in sorted(candidates)]

    for index in dict.fromkeys(candidates):
        if index not in inputs:
            continue
        native = round(devices[index]["default_samplerate"])
        for rate in dict.fromkeys((RATE, native)):
            try:
                sd.check_input_settings(device=index, samplerate=rate, channels=1,
                                        dtype="int16")
            except _device_errors():
                continue
            yield index, rate


def resolve_input(device=None):
    """Return the most preferred format reported as supported."""
    with PA_LOCK:
        for index, rate in _input_formats(device):
            return index, rate
    raise LookupError("no_device")


def has_input(device=None):
    """Check whether a stream can open without starting microphone capture."""
    probe = MicSource(lambda _: None, lambda _: None, device)
    try:
        return probe._open(start=False)
    finally:
        probe.stop()


def _pcm16(native_pcm, rate):
    if rate == RATE and sys.byteorder == "little":
        return native_pcm
    samples = array("h", native_pcm)
    if rate != RATE and samples:
        last = len(samples) - 1
        output = array("h")
        for i in range(round(len(samples) * RATE / rate)):
            pos, frac = divmod(i * rate, RATE)
            left = samples[min(pos, last)]
            right = samples[min(pos + 1, last)]
            output.append(round(left + (right - left) * frac / RATE))
        samples = output
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


class MicSource:
    """Open a fresh stream and recover once if the handle never produces audio."""

    FIRST_FRAME_GRACE = 1.5
    FRAME_TIMEOUT = 1.0

    def __init__(self, on_frame, on_error, device=None, status_path=None):
        self.on_frame = on_frame
        self.on_error = on_error
        self.device = device
        self.status_path = status_path
        self._opened = False
        self._first_frame_ms = None
        self._stream = None
        self._stopped = threading.Event()
        self._watchdog = None
        self._last_frame = None

    def start(self):
        self._stopped.clear()
        if not self._open():
            self.on_error("no_device")
            return
        self._opened = True
        self._watchdog = threading.Thread(target=self._watch, name="mic-watchdog")
        self._watchdog.start()

    def _open(self, *, start=True):
        global _open_streams
        with PA_LOCK:
            for _ in range(2):
                if self._stopped.is_set():
                    return False
                refresh_devices()
                try:
                    for device, rate in _input_formats(self.device):
                        if self._stopped.is_set():
                            return False
                        try:
                            self._open_format(device, rate, start)
                            _open_streams += 1
                            if start:
                                try:
                                    self._stream.start()
                                except _device_errors():
                                    self._close()
                                    raise
                                log.info("capture_open device=%d rate=%d", device, rate)
                            return True
                        except _device_errors() as exc:
                            code = exc.args[1] if len(exc.args) > 1 else None
                            if not isinstance(code, int):
                                code = getattr(exc, "errno", None)
                            log.info("capture_open_failed device=%d rate=%d code=%s", device, rate, code)
                except _device_errors():
                    continue
        return False

    def _open_format(self, device, rate, start):
        self._last_frame = None
        opened_at = time.monotonic()
        backend = _backend()

        def callback(indata, frames, timing, status):
            if not self._stopped.is_set():
                self._last_frame = time.monotonic()
                if self._first_frame_ms is None:
                    self._first_frame_ms = round((self._last_frame - opened_at) * 1000)
                self.on_frame(_pcm16(bytes(indata), rate))

        # The callback consumes PCM bytes directly. Raw streams require no NumPy.
        self._stream = backend.RawInputStream(
            device=device, samplerate=rate, channels=1, dtype="int16",
            blocksize=round(rate * BLOCK_MS / 1000), callback=callback if start else None,
        )

    def report_capture(self, byte_count):
        if not self._opened:
            return
        log.info("capture_first_frame_ms=%s", self._first_frame_ms)
        if self.status_path is None:
            return
        payload = {"device": self.device, "status": "frames" if byte_count else "no_frames"}
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.status_path.parent,
                                    delete=False) as out:
                temporary = Path(out.name)
                json.dump(payload, out)
            os.replace(temporary, self.status_path)
        except OSError:
            log.debug("Could not save the microphone delivery status.")
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def _watch(self):
        opened_at = time.monotonic()
        reopened = False
        while not self._stopped.wait(0.05):
            last = self._last_frame
            now = time.monotonic()
            if last is not None and now - last <= self.FRAME_TIMEOUT:
                continue
            if last is None and now - opened_at <= self.FIRST_FRAME_GRACE:
                continue
            self._close()
            if last is None and not reopened and self._open():
                opened_at = time.monotonic()
                reopened = True
                continue
            if not self._stopped.is_set():
                self.on_error("no_audio")
            return

    def _close(self):
        global _open_streams
        with PA_LOCK:
            stream, self._stream = self._stream, None
            if stream is not None:
                with suppress(*_device_errors()):
                    stream.close()
                _open_streams -= 1

    def stop(self):
        self._stopped.set()
        if self._watchdog is not None:
            self._watchdog.join()
            self._watchdog = None
        self._close()


class WavSource:
    """Emit a 16 kHz mono PCM16 file in real time without using a microphone."""

    def __init__(self, path, on_frame, on_error, *, on_end=None):
        self.path = Path(path)
        self.on_frame = on_frame
        self.on_error = on_error
        self.on_end = on_end
        self._stopped = threading.Event()
        self._thread = None

    def start(self):
        self._stopped.clear()
        self._thread = threading.Thread(target=self._play, name="wav-source")
        self._thread.start()

    def _play(self):
        block = RATE * BLOCK_MS // 1000
        try:
            with wave.open(str(self.path), "rb") as wav:
                if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
                    raise ValueError("expected 16 kHz mono PCM16 WAV")
                due = time.monotonic()
                while not self._stopped.is_set():
                    pcm = wav.readframes(block)
                    if not pcm:
                        break
                    if self._stopped.wait(max(0, due - time.monotonic())):
                        return
                    self.on_frame(pcm)
                    due += len(pcm) / (2 * RATE)
        except (OSError, EOFError, ValueError, wave.Error):
            self.on_error("invalid_wav")
            return
        if self.on_end is not None and not self._stopped.is_set():
            self.on_end()

    def stop(self):
        self._stopped.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
