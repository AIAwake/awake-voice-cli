import threading
import time
import wave

from awake_voice.typer import audio


class FakePortAudio:
    def __init__(self):
        self._initialized = 2
        self.plugged = False
        self.visible = False
        self.refreshes = 0
        self.opens = []

    def _terminate(self):
        self._initialized -= 1

    def _initialize(self):
        assert self._initialized == 0
        self.visible = self.plugged
        self.refreshes += 1
        self._initialized += 1

    def query_devices(self, device=None, kind=None):
        devices = [
            dict(name="Headset", max_input_channels=1, hostapi=0,
                 index=0, default_samplerate=48000),
            dict(name="Headset", max_input_channels=1, hostapi=1,
                 index=1, default_samplerate=48000),
        ] if self.visible else []
        if kind:
            if not devices:
                raise RuntimeError("no device")
            return devices[0 if device is None else device]
        return devices

    def query_hostapis(self):
        return [dict(name="MME"), dict(name="WASAPI", default_input_device=1)]

    def check_input_settings(self, *, samplerate, **kwargs):
        if samplerate != 48000:
            raise ValueError("native rate only")

    def RawInputStream(self, **kwargs):
        self.opens.append(kwargs)
        return FakeStream(kwargs)


class FakeStream:
    def __init__(self, options):
        self.options = options

    def start(self):
        count = self.options["blocksize"]
        self.options["callback"](b"\x01\x00" * count, count, None, False)

    def close(self):
        pass


def test_reinitializes_to_zero_and_recovers_next_take(monkeypatch):
    pa = FakePortAudio()
    monkeypatch.setattr(audio, "sounddevice", pa)
    frames, errors = [], []
    audio.MicSource(frames.append, errors.append).start()
    assert errors == ["no_device"]
    assert pa.refreshes == 2 and pa._initialized == 1

    pa.plugged = True
    mic = audio.MicSource(frames.append, errors.append, device="headset wasapi")
    mic.start()
    try:
        assert frames == [b"\x01\x00" * 480]
        assert pa.opens[-1]["device"] == 1
        assert not audio.refresh_devices()
    finally:
        mic.stop()
    assert audio.refresh_devices()


def test_open_failure_retries_and_keeps_explicit_selection(monkeypatch):
    pa = FakePortAudio()
    pa.plugged = True
    monkeypatch.setattr(audio, "sounddevice", pa)
    original = pa.RawInputStream

    def open_stream(**kwargs):
        if pa.refreshes == 1:
            raise RuntimeError("stale handle")
        return original(**kwargs)

    monkeypatch.setattr(pa, "RawInputStream", open_stream)
    errors, frames = [], []
    mic = audio.MicSource(frames.append, errors.append, device=1)
    mic.start()
    mic.stop()
    assert pa.refreshes == 2
    assert frames and not errors
    assert pa.opens[-1]["device"] == 1

    mic = audio.MicSource(frames.append, errors.append, device="missing headset")
    mic.start()
    mic.stop()
    assert errors == ["no_device"]
    assert len(pa.opens) == 1


def test_desktop_without_numpy_can_probe_and_capture(monkeypatch):
    pa = FakePortAudio()
    pa.plugged = True

    def array_stream(**kwargs):
        raise ImportError("NumPy is required for array streams")

    monkeypatch.setattr(pa, "InputStream", array_stream, raising=False)
    monkeypatch.setattr(audio, "sounddevice", pa)
    assert audio.has_input()

    frames, errors = [], []
    mic = audio.MicSource(frames.append, errors.append)
    mic.start()
    try:
        assert frames == [b"\x01\x00" * 480]
        assert not errors
    finally:
        mic.stop()


def test_paced_wav_keeps_order(tmp_path):
    path = tmp_path / "input.wav"
    frames = [bytes([i, 0]) * 480 for i in range(3)]
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"".join(frames))
    seen, errors = [], []
    ended = threading.Event()
    source = audio.WavSource(path, lambda frame: seen.append((time.monotonic(), frame)),
                             errors.append, on_end=ended.set)
    source.start()
    try:
        assert ended.wait(2)
    finally:
        source.stop()
    assert not errors
    assert [frame for _, frame in seen] == frames
    assert seen[-1][0] - seen[0][0] >= 0.05


def test_silent_handle_reopens_once(monkeypatch):
    pa = FakePortAudio()
    pa.plugged = True
    monkeypatch.setattr(audio, "sounddevice", pa)
    monkeypatch.setattr(audio.MicSource, "FIRST_FRAME_GRACE", 0.02)
    original_open = pa.RawInputStream

    def open_stream(**kwargs):
        stream = original_open(**kwargs)
        if len(pa.opens) == 1:
            stream.start = lambda: None
        return stream

    monkeypatch.setattr(pa, "RawInputStream", open_stream)
    frame_seen = threading.Event()
    errors = []
    mic = audio.MicSource(lambda pcm: frame_seen.set(), errors.append)
    mic.start()
    try:
        assert frame_seen.wait(2)
        assert len(pa.opens) == 2
    finally:
        mic.stop()
    assert not errors


def test_capture_tries_next_usable_format_and_doctor_rejects_ghost(monkeypatch):
    pa = FakePortAudio()
    pa.plugged = True
    monkeypatch.setattr(audio, "sounddevice", pa)
    original = pa.RawInputStream
    attempts = []

    def open_stream(**kwargs):
        attempts.append(kwargs["device"])
        if kwargs["device"] == 0 or unavailable[0]:
            raise OSError(1167, "input disconnected")
        return original(**kwargs)

    monkeypatch.setattr(pa, "RawInputStream", open_stream)
    unavailable = [True]
    assert not audio.has_input()
    assert set(attempts) == {0, 1}

    unavailable[0] = False
    attempts.clear()
    errors, frames = [], []
    mic = audio.MicSource(frames.append, errors.append)
    mic.start()
    mic.stop()
    assert attempts == [0, 1]
    assert frames and not errors


def test_exact_endpoint_re_resolves_when_index_changes(monkeypatch):
    pa = FakePortAudio()
    pa.plugged = True
    monkeypatch.setattr(audio, "sounddevice", pa)
    original = pa.query_devices

    def query(device=None, kind=None):
        if device is None and kind is None and pa.refreshes > 1:
            return list(reversed(original()))
        return original(device, kind)

    pa.query_devices = query
    for expected in (0, 1):
        mic = audio.MicSource(lambda _: None, lambda _: None, device=("Headset", "MME"))
        mic.start()
        mic.stop()
        assert pa.opens[-1]["device"] == expected


def test_doctor_can_read_zero_frame_receipt(monkeypatch, tmp_path):
    from awake_voice.settings import mic_capture_status

    pa = FakePortAudio()
    pa.plugged = True
    monkeypatch.setattr(audio, "sounddevice", pa)
    path = tmp_path / "mic-status.json"
    selection = ("Headset", "MME")
    mic = audio.MicSource(lambda _: None, lambda _: None, selection, path)
    mic.start()
    mic.stop()
    mic.report_capture(0)
    assert mic_capture_status(path, selection) == "no_frames"
    assert mic_capture_status(path, ("Headset", "WASAPI")) is None
